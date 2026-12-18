"""
migrate_authentik.py — Migrate Authentik module for infra-TAK

Registers /authentik/migrate and /api/authentik/migrate/* routes directly on
the Flask app, following the same convention as esri.py (register_routes
called once from app.py at startup).

What it does:
  - Wraps the scripts/authentik-migrate/*.sh toolkit (backup / restore /
    repoint-caddy) behind a wizard page reachable from a "Migrate" button on
    the Authentik page.
  - Backs up Authentik wherever it currently lives — the "Old Authentik
    Machine", detected automatically from infra-TAK's existing Authentik
    deployment config (local or remote) — copies the tarball to a "New
    Authentik Machine" you enter SSH details for in the wizard, restores it
    there, and repoints Caddy + console settings at the New Authentik Machine.
  - Ships a self-update action that git-pulls this module's own source repo
    and re-syncs it into the running console (see install.sh), so the module
    can be updated from a button instead of SSHing in by hand.

Call register_routes(app, login_required, load_settings, save_settings,
                      ssh_probe, get_deploy_cfg) from app.py.
"""

import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time

# Bump on every change that ships to installed consoles (semver: breaking.feature.fix).
# This is the single source of truth — install.sh reads it back out of this file with
# grep, no separate VERSION file to keep in sync.
MODULE_VERSION = '1.11.0'

MIGRATE_KEY = 'authentik_migration'
MODULE_REPO_URL = 'https://github.com/jpat-12/InfraTAK-Module-MigrateAuthentik.git'
MODULE_CHECKOUT_DIR = os.path.expanduser('~/.infra-tak-modules/migrate-authentik')
CONSOLE_SERVICE = 'takwerx-console'

CONFIG_DIR = os.environ.get('CONFIG_DIR') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '.config'
)
WORK_DIR = os.path.join(CONFIG_DIR, 'authentik-migrate')
SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scripts', 'authentik-migrate')

_IP_RE = re.compile(r'^\d{1,3}(\.\d{1,3}){3}$')
# The only backup file name authentik-backup.sh ever produces. Anything else in
# a backup step's output is refused, since that name is later used in commands.
_BACKUP_NAME_RE = re.compile(r'^authentik-backup-\d{8}-\d{6}\.tar\.gz$')
REMOTE_BACKUP_DIR = '/root'
# SSH targets: a hostname or IPv4 address, and a plain user name. Neither may
# start with '-', so they can't be read as ssh/scp options.
_HOST_RE = re.compile(r'^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$')
_USER_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_.-]{0,31}$')
_AUTH_METHODS = ('ssh_key', 'password')

# Saved SSH passwords seen this run, masked out of anything written to a log.
_SECRETS = set()

# In-memory state for the wizard's live log panel — mirrors the pattern used
# by authentik_deploy_log/authentik_deploy_status elsewhere in the console.
MIGRATE_LOG = []
MIGRATE_STATE = {'running': False, 'stage': None, 'complete': False, 'error': False, 'needs_force': False}

SELF_UPDATE_LOG = []
SELF_UPDATE_STATE = {'running': False, 'complete': False, 'error': False, 'restarted': False}

UNINSTALL_LOG = []
UNINSTALL_STATE = {'running': False, 'complete': False, 'error': False, 'restarted': False}


def _remember_secret(value):
    if value and len(value) >= 4:
        _SECRETS.add(value)


def _redact(text):
    """Mask any saved SSH password that shows up in command output."""
    text = '' if text is None else str(text)
    for secret in _SECRETS:
        text = text.replace(secret, '********')
    return text


def _mlog(msg):
    MIGRATE_LOG.append(f'[{time.strftime("%H:%M:%S")}] {_redact(msg)}')


def _sulog(msg):
    SELF_UPDATE_LOG.append(f'[{time.strftime("%H:%M:%S")}] {_redact(msg)}')


def _uilog(msg):
    UNINSTALL_LOG.append(f'[{time.strftime("%H:%M:%S")}] {_redact(msg)}')


def _backup_path_from_output(out, expected_dir):
    """The tarball path from authentik-backup.sh's 'Backup complete:' line, or
    None. The file must sit directly in expected_dir and carry the exact name
    the script generates, so the name is safe to use in a command later."""
    m = re.search(r'Backup complete: (\S+)', out or '')
    if not m:
        return None
    path = m.group(1)
    name = os.path.basename(path)
    if not _BACKUP_NAME_RE.match(name):
        return None
    if os.path.normpath(os.path.dirname(path)) != os.path.normpath(expected_dir):
        return None
    return os.path.join(expected_dir, name)


def _ssh_target_error(cfg, label):
    """A reason the host/user can't be used as an SSH target, or None."""
    host = (cfg.get('host') or '').strip()
    user = (cfg.get('ssh_user') or 'root').strip() or 'root'
    if host and not _HOST_RE.match(host):
        return f"{label}: '{host}' isn't a valid hostname or IPv4 address."
    if not _USER_RE.match(user):
        return f"{label}: '{user}' isn't a valid SSH user name."
    try:
        port = int(cfg.get('ssh_port') or 22)
    except (TypeError, ValueError):
        port = 0
    if not 0 < port < 65536:
        return f"{label}: SSH port must be a number from 1 to 65535."
    return None


def _clean_ssh_fields(data, previous):
    """Common parsing for the two SSH credential forms. A password is kept only
    for password auth; switching to key auth drops any saved password."""
    auth = (data.get('auth_method') or 'ssh_key').strip()
    if auth not in _AUTH_METHODS:
        auth = 'ssh_key'
    try:
        port = int(data.get('ssh_port') or 22)
    except (TypeError, ValueError):
        port = 0
    submitted_password = data.get('ssh_password') or ''
    password = (submitted_password or previous.get('ssh_password', '')) if auth == 'password' else ''
    return {
        'ssh_user': (data.get('ssh_user') or 'root').strip() or 'root',
        'ssh_port': port,
        'auth_method': auth,
        'ssh_key_path': (data.get('ssh_key_path') or '~/.ssh/id_ed25519').strip(),
        'ssh_password': password,
    }, bool(auth == 'password' and not submitted_password and password)


def _load_state(load_settings):
    s = load_settings()
    return s.get(MIGRATE_KEY) or {}


def _save_state(load_settings, save_settings, **updates):
    s = load_settings()
    cur = s.get(MIGRATE_KEY) or {}
    cur.update(updates)
    s[MIGRATE_KEY] = cur
    save_settings(s)
    return cur


def _run_local(cmd, timeout=120):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    return r.returncode == 0, ((r.stdout or '') + (r.stderr or ''))


def _ssh_preflight(cfg, label):
    """Catch known-broken SSH configs before ever touching the network, so
    failures read as a clear cause instead of a generic 'Permission denied'.
    Returns an error string, or None if the config looks usable."""
    target_error = _ssh_target_error(cfg, label)
    if target_error:
        return target_error
    if (cfg.get('auth_method') or 'ssh_key') == 'password':
        _remember_secret(cfg.get('ssh_password') or '')
        if not (cfg.get('ssh_password') or '').strip():
            return (f"{label} is set to password auth but no password is saved (page reloads clear the "
                    f"password field — it never re-fills). Re-enter it and save, then try again.")
        if shutil.which('sshpass') is None:
            return (f"{label} uses password auth, but 'sshpass' isn't installed on this console — "
                    f"password auth can't work without it. Install it (e.g. `apt install sshpass` or "
                    f"`dnf install sshpass`) or switch {label} to SSH key auth.")
    else:
        key_path = (cfg.get('ssh_key_path') or '').strip()
        if key_path and not os.path.exists(os.path.expanduser(key_path)):
            return f"{label} is set to use SSH key '{key_path}', but that file doesn't exist on this console."
    return None


def _diagnose_ssh_failure(out):
    """Turn a raw failed SSH/SCP transcript into an actionable one-line hint."""
    out = out or ''
    if 'Permission denied' in out and ('publickey' in out or 'password' in out):
        return ("SSH authentication was rejected by the target (tried key and/or password). Likely causes: "
                "the saved password is wrong or was blanked by a page reload (re-enter it in step 1), the "
                "SSH key isn't authorized on that machine (check ~/.ssh/authorized_keys there), or the "
                "account/user is wrong.")
    if 'Could not resolve hostname' in out:
        return "Could not resolve that hostname — check the host/IP in step 1."
    if 'No route to host' in out or 'Connection timed out' in out or 'Connection refused' in out:
        return "Could not reach the host on that port — check the IP, port, and that a firewall isn't blocking it."
    if 'Host key verification failed' in out:
        return "Host key verification failed — the target's SSH host key changed (e.g. it was reinstalled). Remove the stale entry from this console's ~/.ssh/known_hosts for that IP and retry."
    return None


def _plain_http_problem(new_ip, allow_plain_http):
    """Why the console must not proxy Authentik over plain HTTP to new_ip, or
    None. Caddy reaches Authentik's HTTP port (9090), so for another machine
    that's only acceptable across a private network, and only when the operator
    says so explicitly."""
    try:
        addr = ipaddress.ip_address(new_ip)
    except ValueError:
        return f'invalid IP: {new_ip}'
    if addr.is_loopback:
        return None
    if addr.is_global:
        return (f'{new_ip} is a public address. Caddy would send Authentik traffic (logins, session '
                'cookies) to it unencrypted over port 9090. Reach the New Authentik Machine over a private '
                'network instead (same LAN/VLAN, or a VPN such as WireGuard, ZeroTier or Tailscale) and '
                'use that address.')
    if not allow_plain_http:
        return (f'Caddy will reach Authentik at http://{new_ip}:9090 without encryption. Confirm that the '
                'path between this console and that machine is a private network you trust (tick the box '
                'in step 4), or use 127.0.0.1 if Authentik runs on this console.')
    return None


# ----------------------------------------------------------------------
# Dry run: read-only checks on both machines before anything is changed.
# ----------------------------------------------------------------------
# Free space wanted in the folder the backup tarball lands in (old machine)
# and is copied to (new machine), and under Docker's data root on the new
# machine (Authentik images + the restored database volume).
DRY_RUN_MIN_BACKUP_FREE_KB = 1024 * 1024
DRY_RUN_MIN_DOCKER_FREE_KB = 4 * 1024 * 1024

# Read-only probe. Prints KEY=VALUE lines; changes nothing on the machine.
_DRY_RUN_PROBE = r'''
B=__BACKUP_DIR__
echo "IS_ROOT=$([ "$(id -u)" = 0 ] && echo yes || echo no)"
if command -v docker >/dev/null 2>&1; then
  echo DOCKER=yes
  if docker compose version >/dev/null 2>&1; then echo COMPOSE=yes; else echo COMPOSE=no; fi
else
  echo DOCKER=no
fi
AK=""
for d in "$HOME/authentik" /root/authentik /opt/authentik; do
  if [ -f "$d/docker-compose.yml" ]; then AK="$d"; break; fi
done
echo "AK_DIR=$AK"
if [ -n "$AK" ]; then
  echo "AK_TAG_ENV=$(grep -m1 '^AUTHENTIK_TAG=' "$AK/.env" 2>/dev/null | cut -d= -f2-)"
  echo "AK_IMAGE_LINE=$(grep -m1 -E 'image:.*authentik.*server' "$AK/docker-compose.yml" 2>/dev/null)"
  if command -v docker >/dev/null 2>&1; then
    echo "AK_RUNNING=$(cd "$AK" && docker compose ps --status running --services 2>/dev/null | tr '\n' ' ')"
  fi
fi
if [ -d "$B" ]; then
  echo BACKUP_DIR=exists
  if [ -w "$B" ]; then echo BACKUP_DIR_WRITABLE=yes; else echo BACKUP_DIR_WRITABLE=no; fi
  echo "BACKUP_FREE_KB=$(df -Pk "$B" 2>/dev/null | awk 'NR==2{print $4}')"
else
  echo BACKUP_DIR=missing
fi
D=/var/lib/docker; [ -d "$D" ] || D=/
echo "DOCKER_FREE_KB=$(df -Pk "$D" 2>/dev/null | awk 'NR==2{print $4}')"
'''

_PROBE_LINE_RE = re.compile(r'^([A-Z_]+)=(.*)$')


def _dry_run_probe_command(backup_dir):
    """The shell command that runs the read-only probe, for ssh_probe (remote)
    or _run_local (this console). backup_dir is shell-quoted."""
    script = _DRY_RUN_PROBE.replace('__BACKUP_DIR__', shlex.quote(backup_dir))
    # One line, so it survives however ssh_probe passes it to the remote shell.
    parts = []
    for line in script.strip().splitlines():
        line = line.strip()
        parts.append(line + (' ' if line.endswith(('then', 'else', 'do')) else '; '))
    return 'sh -c ' + shlex.quote(''.join(parts).strip())


def _parse_probe_output(out):
    """KEY=VALUE lines from the probe as a dict (other lines are ignored)."""
    info = {}
    for line in (out or '').splitlines():
        m = _PROBE_LINE_RE.match(line.strip())
        if m and m.group(1) not in info:
            info[m.group(1)] = m.group(2).strip()
    return info


def _authentik_version(info):
    """The Authentik version a machine's compose files pin, or ''."""
    tag = (info.get('AK_TAG_ENV') or '').strip().strip('"\'')
    if tag:
        return tag
    line = (info.get('AK_IMAGE_LINE') or '').strip()
    m = re.search(r'AUTHENTIK_TAG:-([^}]+)\}', line)
    if m:
        return m.group(1).strip()
    m = re.search(r'authentik[\w./-]*server:([\w.-]+)', line)
    return m.group(1) if m else ''


def _free_kb(info, key):
    try:
        return int(info.get(key) or '')
    except ValueError:
        return None


def _fmt_gib(kb):
    return f'{kb / (1024 * 1024):.1f} GiB'


def _evaluate_dry_run(old, new):
    """Turn the probe results for both machines into a report.

    old/new: {'label', 'reachable' (bool), 'error' (str), 'info' (parsed
    probe output), 'backup_dir'}. Returns a list of (level, message), level
    being 'ok', 'warn' or 'fail'. Any 'fail' means the migration would not
    get through as things stand."""
    report = []

    def add(level, msg):
        report.append((level, msg))

    old_version = ''
    for m in (old, new):
        if not m.get('reachable'):
            add('fail', f"{m['label']}: not reachable — {m.get('error') or 'no answer'}")
        else:
            add('ok', f"{m['label']}: reachable")
            if m['info'].get('IS_ROOT') == 'no':
                add('fail', f"{m['label']}: not running as root (the migration scripts need root)")

    oi = old.get('info') or {}
    if old.get('reachable'):
        if not oi.get('AK_DIR'):
            add('fail', f"{old['label']}: no Authentik install found (~/authentik, /root/authentik, /opt/authentik)")
        else:
            add('ok', f"{old['label']}: Authentik install at {oi['AK_DIR']}")
            if 'postgresql' not in (oi.get('AK_RUNNING') or '').split():
                add('fail', f"{old['label']}: Authentik's postgresql container isn't running (the backup needs it)")
            old_version = _authentik_version(oi)
            if old_version:
                add('ok', f"{old['label']}: Authentik version {old_version}")
            else:
                add('warn', f"{old['label']}: couldn't read the Authentik version from its compose files")
        if oi.get('DOCKER') != 'yes':
            add('fail', f"{old['label']}: docker not found")

    ni = new.get('info') or {}
    if new.get('reachable'):
        if ni.get('DOCKER') != 'yes':
            add('warn', f"{new['label']}: docker not installed yet — the restore step installs it")
        elif ni.get('COMPOSE') != 'yes':
            add('fail', f"{new['label']}: docker is installed but the docker compose plugin is missing")
        else:
            add('ok', f"{new['label']}: docker and docker compose present")
        if ni.get('AK_DIR'):
            new_version = _authentik_version(ni)
            add('warn', f"{new['label']}: Authentik is already installed at {ni['AK_DIR']}"
                        + (f' (version {new_version})' if new_version else '')
                        + ' — the restore step will ask before replacing it')
            if new_version and old_version and new_version != old_version:
                add('warn', f"Versions differ: {old['label']} has {old_version}, {new['label']} has "
                            f"{new_version}. The restore uses the backup's pinned version ({old_version}).")
        dkb = _free_kb(ni, 'DOCKER_FREE_KB')
        if dkb is None:
            add('warn', f"{new['label']}: couldn't read free space for Docker data")
        elif dkb < DRY_RUN_MIN_DOCKER_FREE_KB:
            add('fail', f"{new['label']}: only {_fmt_gib(dkb)} free for Docker data "
                        f"(want {_fmt_gib(DRY_RUN_MIN_DOCKER_FREE_KB)})")
        else:
            add('ok', f"{new['label']}: {_fmt_gib(dkb)} free for Docker data")

    for m in (old, new):
        if not m.get('reachable'):
            continue
        info = m.get('info') or {}
        bdir = m.get('backup_dir') or ''
        if info.get('BACKUP_DIR') != 'exists':
            add('fail', f"{m['label']}: backup folder {bdir} doesn't exist")
            continue
        if info.get('BACKUP_DIR_WRITABLE') != 'yes':
            add('fail', f"{m['label']}: backup folder {bdir} isn't writable")
        kb = _free_kb(info, 'BACKUP_FREE_KB')
        if kb is None:
            add('warn', f"{m['label']}: couldn't read free space in {bdir}")
        elif kb < DRY_RUN_MIN_BACKUP_FREE_KB:
            add('fail', f"{m['label']}: only {_fmt_gib(kb)} free in {bdir} "
                        f"(want {_fmt_gib(DRY_RUN_MIN_BACKUP_FREE_KB)})")
        else:
            add('ok', f"{m['label']}: {_fmt_gib(kb)} free in {bdir}")
    return report


# ----------------------------------------------------------------------
# Rollback: point console + Caddy back at the Old Authentik Machine.
# ----------------------------------------------------------------------
_SNAPSHOT_REMOTE_KEYS = ('host', 'ssh_user', 'ssh_port', 'auth_method', 'ssh_key_path')


def _deployment_snapshot(ak_cfg):
    """What authentik_deployment pointed at before a repoint, kept so the
    repoint can be undone. Passwords are never copied into the snapshot."""
    ak_cfg = ak_cfg or {}
    if ak_cfg.get('target_mode') == 'remote' and ((ak_cfg.get('remote') or {}).get('host') or '').strip():
        remote = ak_cfg.get('remote') or {}
        return {'target_mode': 'remote',
                'remote': {k: remote[k] for k in _SNAPSHOT_REMOTE_KEYS if k in remote}}
    return {'target_mode': 'local'}


def _rollback_target(state):
    """(ip, snapshot) to roll back to: the Old Authentik Machine recorded
    before the last repoint. With no record, Authentik on this console
    (127.0.0.1), the usual starting point. ip is None when the recorded
    host isn't an IPv4 address (the repoint script only takes IPv4)."""
    snap = (state or {}).get('previous_deployment') or {'target_mode': 'local'}
    if snap.get('target_mode') != 'remote':
        return '127.0.0.1', {'target_mode': 'local'}
    host = ((snap.get('remote') or {}).get('host') or '').strip()
    return (host if _IP_RE.match(host) else None), snap


def _repoint_command(script, ip, allow_plain_http=False):
    """The authentik-repoint-caddy.sh call used by both repoint and rollback."""
    cmd = f'bash {shlex.quote(script)} {shlex.quote(ip)}'
    if allow_plain_http:
        cmd += ' --allow-plain-http'
    return cmd


def _install_ssh_key_via_password(cfg, host, one_time_password):
    """ssh-copy-id equivalent: append this console's public key to the target's
    authorized_keys, authenticating with a password supplied just for this call
    (not necessarily the same as any password saved for ongoing use)."""
    kp = os.path.expanduser((cfg.get('ssh_key_path') or '').strip() or '/root/.ssh/infra-tak-authentik-new')
    pub = kp + '.pub'
    if not os.path.exists(pub):
        return False, 'Generate the SSH key first'
    with open(pub) as f:
        pubkey = f.read().strip()
    if shutil.which('sshpass') is None:
        return False, "sshpass isn't installed on this console — needed to install the key over password auth. Install it (e.g. `apt install sshpass`)."
    target_error = _ssh_target_error(dict(cfg, host=host), 'New Authentik Machine')
    if target_error:
        return False, target_error
    if not re.match(r'^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp\d+) [A-Za-z0-9+/=]+( [^\'\n]*)?$', pubkey):
        return False, 'The public key file does not look like an OpenSSH public key'
    _remember_secret(one_time_password)
    user = (cfg.get('ssh_user') or 'root').strip() or 'root'
    port = str(int(cfg.get('ssh_port') or 22))
    remote_cmd = (
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
        f"grep -qxF '{pubkey}' ~/.ssh/authorized_keys 2>/dev/null || echo '{pubkey}' >> ~/.ssh/authorized_keys && "
        "chmod 600 ~/.ssh/authorized_keys"
    )
    ssh_cmd = ['sshpass', '-e', 'ssh', '-o', 'StrictHostKeyChecking=accept-new', '-o', 'BatchMode=no',
               '-p', port, f'{user}@{host}', remote_cmd]
    env = os.environ.copy()
    env['SSHPASS'] = one_time_password
    try:
        r = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=30, env=env)
    except Exception as e:
        return False, str(e)
    if r.returncode != 0:
        out = _redact(((r.stderr or '') + (r.stdout or '')).strip())
        hint = _diagnose_ssh_failure(out)
        return False, (hint or out or 'install failed')
    return True, None


def _takportal_installed():
    try:
        r = subprocess.run('docker ps -a --filter name=tak-portal --format "{{.Names}}"',
                            shell=True, capture_output=True, text=True, timeout=10)
        return bool((r.stdout or '').strip())
    except Exception:
        return False


def _trigger_takportal_reconfigure(load_settings, cookie_header):
    """Ask the console's own TAK Portal control API to rebuild settings.json
    (AUTHENTIK_URL included, recomputed from whatever authentik_deployment
    now says) and restart the container. Deliberately calls infra-TAK's
    existing POST /api/takportal/control {action: reconfigure} instead of
    reimplementing that settings-building logic here -- that endpoint
    already handles TAK Server certs, email settings, CloudTAK URL, the
    Authentik proxy-chain heal, etc., and reimplementing it would drift out
    of sync with infra-TAK's own behavior over time. Runs as the same
    console process on localhost, so it authenticates by forwarding the
    caller's own session cookie rather than needing separate credentials."""
    import urllib.request as _ur
    import ssl
    port = load_settings().get('console_port', 5001)
    req = _ur.Request(
        f'https://127.0.0.1:{port}/api/takportal/control',
        data=json.dumps({'action': 'reconfigure'}).encode(),
        headers={'Content-Type': 'application/json', 'Cookie': cookie_header},
        method='POST',
    )
    ctx = ssl._create_unverified_context()
    try:
        with _ur.urlopen(req, timeout=90, context=ctx) as resp:
            body = json.loads(resp.read().decode())
            return bool(body.get('success')), body.get('message') or body.get('error') or ''
    except Exception as e:
        return False, str(e)


def register_routes(app, login_required, load_settings, save_settings, ssh_probe, get_deploy_cfg):
    from flask import request, jsonify, render_template_string, send_file

    # Backups in here hold every Authentik secret, so only the console's own user may read them.
    os.makedirs(WORK_DIR, mode=0o700, exist_ok=True)
    os.chmod(WORK_DIR, 0o700)

    def _new_machine_cfg():
        return _load_state(load_settings).get('new_machine', {}) or {}

    def _old_machine_cfg():
        """SSH config for wherever Authentik currently lives -- this is the console's
        own authentik_deployment.remote, NOT anything this wizard's own forms save.
        The backup step (and the console's Update Config & Reconnect, logs, etc.)
        all authenticate through this, so it needs to be fixable from here too."""
        ak_cfg = get_deploy_cfg(load_settings(), 'authentik_deployment')
        if ak_cfg.get('target_mode') != 'remote':
            return {}
        return ak_cfg.get('remote', {}) or {}

    def _ssh_new_machine_ok(cfg):
        host = (cfg.get('host') or '').strip()
        return bool(host)

    def _scp_to_new_machine(cfg, local_path, remote_path):
        target_error = _ssh_target_error(cfg, 'SSH target')
        if target_error:
            return False, target_error
        host = cfg['host']
        user = (cfg.get('ssh_user') or 'root').strip() or 'root'
        port = str(int(cfg.get('ssh_port') or 22))
        key_path = (cfg.get('ssh_key_path') or '').strip()
        scp_cmd = ['scp', '-P', port, '-o', 'StrictHostKeyChecking=accept-new']
        if key_path:
            scp_cmd.extend(['-i', os.path.expanduser(key_path)])
        scp_cmd.extend(['--', local_path, f'{user}@{host}:{shlex.quote(remote_path)}'])
        env = os.environ.copy()
        if (cfg.get('auth_method') or 'ssh_key') == 'password' and cfg.get('ssh_password'):
            _remember_secret(cfg['ssh_password'])
            scp_cmd = ['sshpass', '-e'] + scp_cmd
            env['SSHPASS'] = cfg['ssh_password']
        r = subprocess.run(scp_cmd, capture_output=True, text=True, timeout=600, env=env)
        return r.returncode == 0, _redact((r.stdout or '') + (r.stderr or ''))

    # ------------------------------------------------------------------
    # Page
    # ------------------------------------------------------------------
    @app.route('/authentik/migrate')
    @login_required
    def authentik_migrate_page():
        state = _load_state(load_settings)
        return render_template_string(
            MIGRATE_TEMPLATE,
            new_machine=state.get('new_machine', {}),
            old_machine=_old_machine_cfg(),
            last_backup=state.get('last_backup'),
            chosen_ip=state.get('chosen_ip'),
            rollback_ip=_rollback_target(state)[0],
            module_version=MODULE_VERSION,
        )

    @app.route('/api/authentik/migrate/version')
    @login_required
    def authentik_migrate_version():
        return jsonify({'version': MODULE_VERSION})

    # ------------------------------------------------------------------
    # New Authentik Machine SSH setup (the destination you're migrating Authentik to)
    # ------------------------------------------------------------------
    @app.route('/api/authentik/migrate/new-machine', methods=['POST'])
    @login_required
    def authentik_migrate_save_new_machine():
        data = request.get_json() or {}
        # Browsers never refill a password input after a page reload, so a
        # blank submission here almost always means "unchanged", not "clear
        # it" -- keep whatever was previously saved unless a new value was
        # actually typed in.
        fields, password_kept = _clean_ssh_fields(data, _new_machine_cfg())
        new_machine = dict(fields, host=(data.get('host') or '').strip())
        target_error = _ssh_target_error(new_machine, 'New Authentik Machine')
        if target_error:
            return jsonify({'success': False, 'error': target_error}), 400
        _save_state(load_settings, save_settings, new_machine=new_machine)
        return jsonify({'success': True, 'password_kept': password_kept})

    @app.route('/api/authentik/migrate/new-machine/test-ssh', methods=['POST'])
    @login_required
    def authentik_migrate_test_new_machine_ssh():
        cfg = _new_machine_cfg()
        if not _ssh_new_machine_ok(cfg):
            return jsonify({'error': 'New Authentik Machine host not configured'}), 400
        preflight_error = _ssh_preflight(cfg, 'New Authentik Machine')
        if preflight_error:
            return jsonify({'success': False, 'output': preflight_error})
        ok, out = ssh_probe(cfg, 'echo ok && uname -a', timeout=15)
        out = _redact(out)
        if not ok:
            hint = _diagnose_ssh_failure(out)
            if hint:
                out = f'{hint}\n\n(raw: {out})'
        return jsonify({'success': ok, 'output': out})

    @app.route('/api/authentik/migrate/new-machine/ensure-ssh-key', methods=['POST'])
    @login_required
    def authentik_migrate_new_machine_ensure_ssh_key():
        cfg = _new_machine_cfg()
        kp = os.path.expanduser((cfg.get('ssh_key_path') or '').strip() or '/root/.ssh/infra-tak-authentik-new')
        pub = kp + '.pub'
        if not os.path.exists(kp):
            kdir = os.path.dirname(kp)
            if kdir and not os.path.isdir(kdir):
                os.makedirs(kdir, mode=0o700, exist_ok=True)
            try:
                subprocess.run(['ssh-keygen', '-t', 'ed25519', '-N', '', '-f', kp, '-C', 'infra-tak-authentik-new'],
                               capture_output=True, text=True, timeout=30, check=True)
            except Exception as e:
                return jsonify({'success': False, 'error': f'ssh-keygen failed: {e}'}), 500
        fp = ''
        try:
            r = subprocess.run(['ssh-keygen', '-l', '-f', pub], capture_output=True, text=True, timeout=5)
            fp = (r.stdout or '').strip() if r.returncode == 0 else ''
        except Exception:
            pass
        pk = ''
        try:
            with open(pub) as f:
                pk = f.read().strip()
        except Exception:
            pass
        new_machine = dict(cfg)
        new_machine['ssh_key_path'] = kp
        new_machine['auth_method'] = 'ssh_key'
        _save_state(load_settings, save_settings, new_machine=new_machine)
        return jsonify({'success': True, 'key_path': kp, 'public_key': pk, 'fingerprint': fp})

    @app.route('/api/authentik/migrate/new-machine/install-ssh-key', methods=['POST'])
    @login_required
    def authentik_migrate_new_machine_install_ssh_key():
        data = request.get_json() or {}
        pwd = (data.get('password') or '').strip()
        if not pwd:
            return jsonify({'success': False, 'error': 'Password is required to install the key'}), 400
        cfg = _new_machine_cfg()
        host = (cfg.get('host') or '').strip()
        if not host:
            return jsonify({'success': False, 'error': 'New Authentik Machine host not configured'}), 400
        ok, err = _install_ssh_key_via_password(cfg, host, pwd)
        if not ok:
            return jsonify({'success': False, 'error': err})
        # Prefer the key from now on: if it works, switch to key auth and stop
        # keeping a password for this machine.
        kp = (cfg.get('ssh_key_path') or '').strip() or '/root/.ssh/infra-tak-authentik-new'
        key_cfg = dict(cfg, auth_method='ssh_key', ssh_key_path=kp, ssh_password='')
        key_ok, _out = ssh_probe(key_cfg, 'true', timeout=15)
        if key_ok:
            _save_state(load_settings, save_settings, new_machine=key_cfg)
        return jsonify({'success': True, 'error': None, 'switched_to_key': bool(key_ok)})

    # ------------------------------------------------------------------
    # Old Authentik Machine SSH credentials -- fixes authentik_deployment.remote
    # directly (host/target_mode stay untouched; those are owned by deploy/repoint).
    # ------------------------------------------------------------------
    @app.route('/api/authentik/migrate/old-machine/creds', methods=['POST'])
    @login_required
    def authentik_migrate_save_old_machine_creds():
        data = request.get_json() or {}
        settings2 = load_settings()
        ak_cfg = settings2.get('authentik_deployment') or {}
        if ak_cfg.get('target_mode') != 'remote':
            return jsonify({'error': 'Old Authentik Machine is not configured as remote'}), 400
        remote = ak_cfg.get('remote') or {}
        fields, _kept = _clean_ssh_fields(data, remote)
        target_error = _ssh_target_error(dict(remote, **fields), 'Old Authentik Machine')
        if target_error:
            return jsonify({'success': False, 'error': target_error}), 400
        remote.update(fields)
        ak_cfg['remote'] = remote
        settings2['authentik_deployment'] = ak_cfg
        save_settings(settings2)
        return jsonify({'success': True})

    @app.route('/api/authentik/migrate/old-machine/test-ssh', methods=['POST'])
    @login_required
    def authentik_migrate_test_old_machine_ssh():
        cfg = _old_machine_cfg()
        if not (cfg.get('host') or '').strip():
            return jsonify({'error': 'Old Authentik Machine is not configured as remote'}), 400
        preflight_error = _ssh_preflight(cfg, 'Old Authentik Machine')
        if preflight_error:
            return jsonify({'success': False, 'output': preflight_error})
        ok, out = ssh_probe(cfg, 'echo ok && uname -a', timeout=15)
        out = _redact(out)
        if not ok:
            hint = _diagnose_ssh_failure(out)
            if hint:
                out = f'{hint}\n\n(raw: {out})'
        return jsonify({'success': ok, 'output': out})

    # ------------------------------------------------------------------
    # Step 1 — back up the Old Authentik Machine (wherever Authentik lives today)
    # ------------------------------------------------------------------
    def _run_backup():
        MIGRATE_STATE.update({'running': True, 'stage': 'backup', 'complete': False, 'error': False})
        MIGRATE_LOG.clear()
        try:
            settings = load_settings()
            current_cfg = get_deploy_cfg(settings, 'authentik_deployment')
            backup_script = os.path.join(SCRIPTS_DIR, 'authentik-backup.sh')
            if current_cfg.get('target_mode') == 'remote' and (current_cfg.get('remote', {}).get('host') or '').strip():
                current = current_cfg['remote']
                preflight_error = _ssh_preflight(current, 'Old Authentik Machine')
                if preflight_error:
                    _mlog(f'ERROR: {preflight_error}')
                    MIGRATE_STATE.update({'running': False, 'error': True})
                    return
                _mlog(f"Old Authentik Machine is remote ({current.get('host')}) — copying backup script over...")
                ok, out = _scp_to_new_machine(current, backup_script, '/root/authentik-backup.sh')
                if not ok:
                    hint = _diagnose_ssh_failure(out)
                    _mlog(f'ERROR: could not copy backup script to Old Authentik Machine: {out}')
                    if hint:
                        _mlog(f'HINT: {hint}')
                    MIGRATE_STATE.update({'running': False, 'error': True})
                    return
                _mlog('Running backup on the Old Authentik Machine (pg_dump, no downtime)...')
                ok, out = ssh_probe(current, f'bash /root/authentik-backup.sh {shlex.quote(REMOTE_BACKUP_DIR)}', timeout=600)
                _mlog(out)
                if not ok:
                    hint = _diagnose_ssh_failure(out)
                    if hint:
                        _mlog(f'HINT: {hint}')
                    MIGRATE_STATE.update({'running': False, 'error': True})
                    return
                remote_tarball = _backup_path_from_output(out, REMOTE_BACKUP_DIR)
                if not remote_tarball:
                    _mlog('ERROR: the backup step did not report a backup file with the expected name '
                          f'({REMOTE_BACKUP_DIR}/authentik-backup-YYYYMMDD-HHMMSS.tar.gz) — refusing to continue')
                    MIGRATE_STATE.update({'running': False, 'error': True})
                    return
                local_tarball = os.path.join(WORK_DIR, os.path.basename(remote_tarball))
                _mlog(f'Pulling {remote_tarball} back to console...')
                user = (current.get('ssh_user') or 'root').strip() or 'root'
                port = str(int(current.get('ssh_port') or 22))
                key_path = (current.get('ssh_key_path') or '').strip()
                scp_cmd = ['scp', '-P', port, '-o', 'StrictHostKeyChecking=accept-new']
                if key_path:
                    scp_cmd.extend(['-i', os.path.expanduser(key_path)])
                scp_cmd.extend(['--', f'{user}@{current["host"]}:{shlex.quote(remote_tarball)}', local_tarball])
                env = os.environ.copy()
                if (current.get('auth_method') or 'ssh_key') == 'password' and current.get('ssh_password'):
                    scp_cmd = ['sshpass', '-e'] + scp_cmd
                    env['SSHPASS'] = current['ssh_password']
                r = subprocess.run(scp_cmd, capture_output=True, text=True, timeout=600, env=env)
                if r.returncode != 0:
                    _mlog(f'ERROR: failed to pull tarball back: {_redact(r.stderr)}')
                    MIGRATE_STATE.update({'running': False, 'error': True})
                    return
            else:
                _mlog('Old Authentik Machine is this console — running backup locally (pg_dump, no downtime)...')
                ok, out = _run_local(f'bash {shlex.quote(backup_script)} {shlex.quote(WORK_DIR)}', timeout=600)
                _mlog(out)
                if not ok:
                    MIGRATE_STATE.update({'running': False, 'error': True})
                    return
                local_tarball = _backup_path_from_output(out, WORK_DIR)
                if not local_tarball or not os.path.exists(local_tarball):
                    _mlog('ERROR: could not determine backup tarball path from script output')
                    MIGRATE_STATE.update({'running': False, 'error': True})
                    return
            _mlog(f'Backup ready: {local_tarball}')
            _save_state(load_settings, save_settings, last_backup={
                'path': local_tarball, 'created': time.strftime('%Y-%m-%d %H:%M:%S'),
            })
            MIGRATE_STATE.update({'running': False, 'complete': True, 'stage': 'backup'})
        except Exception as e:
            _mlog(f'ERROR: {e}')
            MIGRATE_STATE.update({'running': False, 'error': True})

    @app.route('/api/authentik/migrate/backup', methods=['POST'])
    @login_required
    def authentik_migrate_backup():
        if MIGRATE_STATE.get('running'):
            return jsonify({'error': 'Migration step already in progress'}), 409
        threading.Thread(target=_run_backup, daemon=True).start()
        return jsonify({'success': True})

    @app.route('/api/authentik/migrate/backup/download')
    @login_required
    def authentik_migrate_backup_download():
        state = _load_state(load_settings)
        path = (state.get('last_backup') or {}).get('path')
        if not path or not os.path.exists(path):
            return jsonify({'error': 'No backup available'}), 404
        return send_file(path, as_attachment=True)

    # ------------------------------------------------------------------
    # Step 2 — copy + restore on the New Authentik Machine
    # ------------------------------------------------------------------
    def _run_restore(force=False):
        MIGRATE_STATE.update({'running': True, 'stage': 'restore', 'complete': False, 'error': False, 'needs_force': False})
        MIGRATE_LOG.clear()
        try:
            cfg = _new_machine_cfg()
            if not _ssh_new_machine_ok(cfg):
                _mlog('ERROR: New Authentik Machine not configured — fill in step 1 first')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            preflight_error = _ssh_preflight(cfg, 'New Authentik Machine')
            if preflight_error:
                _mlog(f'ERROR: {preflight_error}')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            state = _load_state(load_settings)
            tarball = (state.get('last_backup') or {}).get('path')
            if not tarball or not os.path.exists(tarball):
                _mlog('ERROR: no backup on hand — run the backup step first')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            restore_script = os.path.join(SCRIPTS_DIR, 'authentik-restore.sh')
            tarball_name = os.path.basename(tarball)
            if not _BACKUP_NAME_RE.match(tarball_name):
                _mlog(f'ERROR: the saved backup has an unexpected file name ({tarball_name!r}) — run the backup step again')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            remote_tarball = f'{REMOTE_BACKUP_DIR}/{tarball_name}'
            _mlog(f'Copying backup + restore script to {cfg["host"]}...')
            ok, out = _scp_to_new_machine(cfg, tarball, remote_tarball)
            if not ok:
                hint = _diagnose_ssh_failure(out)
                _mlog(f'ERROR copying tarball: {out}')
                if hint:
                    _mlog(f'HINT: {hint}')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            ok, out = _scp_to_new_machine(cfg, restore_script, '/root/authentik-restore.sh')
            if not ok:
                hint = _diagnose_ssh_failure(out)
                _mlog(f'ERROR copying restore script: {out}')
                if hint:
                    _mlog(f'HINT: {hint}')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            force_flag = ' --force' if force else ''
            if force:
                _mlog('Running restore with --force: this WIPES the New Authentik Machine\'s current ~/authentik (containers stopped, database volumes deleted) before restoring from the backup.')
            _mlog('Running restore on the New Authentik Machine (Docker install if needed, DB restore, stack up)...')
            ok, out = ssh_probe(cfg, f'bash /root/authentik-restore.sh {shlex.quote(remote_tarball)}{force_flag}', timeout=900)
            _mlog(out)
            if not ok:
                if not force and 'already exists' in out and '--force' in out:
                    _mlog('Authentik is already installed on the New Authentik Machine. Re-run with --force to overwrite it (this deletes its current database volumes — not your backup).')
                    MIGRATE_STATE.update({'running': False, 'error': True, 'needs_force': True})
                else:
                    hint = _diagnose_ssh_failure(out)
                    if hint:
                        _mlog(f'HINT: {hint}')
                    MIGRATE_STATE.update({'running': False, 'error': True})
                return
            ips = re.findall(r'^\s*\d+\)\s+([0-9.]+)', out, re.MULTILINE)
            if not ips:
                m = re.search(r"This machine's IPs:\s*(.+)", out)
                if m:
                    ips = [t.split()[0] for t in m.group(1).split() if _IP_RE.match(t.split()[0])]
            _mlog(f'Candidate IPs for the next step (point console + Caddy): {ips or "none detected — enter manually"}')
            _save_state(load_settings, save_settings, candidate_ips=ips)
            MIGRATE_STATE.update({'running': False, 'complete': True, 'stage': 'restore'})
        except Exception as e:
            _mlog(f'ERROR: {e}')
            MIGRATE_STATE.update({'running': False, 'error': True})

    @app.route('/api/authentik/migrate/restore', methods=['POST'])
    @login_required
    def authentik_migrate_restore():
        if MIGRATE_STATE.get('running'):
            return jsonify({'error': 'Migration step already in progress'}), 409
        data = request.get_json() or {}
        force = bool(data.get('force'))
        threading.Thread(target=_run_restore, args=(force,), daemon=True).start()
        return jsonify({'success': True})

    # ------------------------------------------------------------------
    # Step 3 — point Caddy + console settings at the New Authentik Machine
    # ------------------------------------------------------------------
    def _run_repoint(new_ip, cookie_header='', allow_plain_http=False):
        MIGRATE_STATE.update({'running': True, 'stage': 'repoint', 'complete': False, 'error': False})
        MIGRATE_LOG.clear()
        try:
            if not _IP_RE.match(new_ip or ''):
                _mlog(f'ERROR: invalid IP: {new_ip}')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            repoint_script = os.path.join(SCRIPTS_DIR, 'authentik-repoint-caddy.sh')
            problem = _plain_http_problem(new_ip, allow_plain_http)
            if problem:
                _mlog(f'ERROR: {problem}')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            # Remember where Authentik was before this repoint, so the rollback
            # step can point back at it. A second repoint to the same machine
            # (a retry) keeps the earlier record instead of overwriting it.
            before = get_deploy_cfg(load_settings(), 'authentik_deployment')
            snapshot = _deployment_snapshot(before)
            before_host = (snapshot.get('remote') or {}).get('host')
            already_there = (before_host == new_ip) or (snapshot['target_mode'] == 'local' and new_ip == '127.0.0.1')
            _mlog(f'Pointing console + Caddy at {new_ip}:9090...')
            ok, out = _run_local(_repoint_command(repoint_script, new_ip, allow_plain_http), timeout=60)
            _mlog(out)
            if ok:
                if already_there:
                    _save_state(load_settings, save_settings, chosen_ip=new_ip)
                else:
                    _save_state(load_settings, save_settings, chosen_ip=new_ip, previous_deployment=snapshot)
                # authentik-repoint-caddy.sh only ever sets host/target_mode — it
                # deliberately doesn't touch SSH credentials. Without them, every
                # other console feature that needs remote SSH access (Update
                # Config & Reconnect, logs, control, container stats, ...) fails
                # silently. Carry over the credentials this wizard already knows
                # work, onto the console's own authentik_deployment.remote.
                new_cfg = _new_machine_cfg()
                if new_cfg.get('host'):
                    settings2 = load_settings()
                    ak_cfg = settings2.get('authentik_deployment') or {}
                    if ak_cfg.get('target_mode') == 'remote':
                        remote = ak_cfg.get('remote') or {}
                        remote['ssh_user'] = new_cfg.get('ssh_user', 'root')
                        remote['ssh_port'] = new_cfg.get('ssh_port', 22)
                        remote['auth_method'] = new_cfg.get('auth_method', 'ssh_key')
                        remote['ssh_key_path'] = new_cfg.get('ssh_key_path', '')
                        # Only carry a password over for password auth; with a key, none is kept.
                        remote['ssh_password'] = (new_cfg.get('ssh_password', '')
                                                  if remote['auth_method'] == 'password' else '')
                        ak_cfg['remote'] = remote
                        settings2['authentik_deployment'] = ak_cfg
                        save_settings(settings2)
                        if remote['auth_method'] == 'password' and not remote['ssh_password']:
                            _mlog("WARNING: New Authentik Machine uses password auth but no password is "
                                  "currently saved (likely lost on a page reload — the password field "
                                  "never re-fills). Re-enter it in step 1 and Save New Authentik Machine "
                                  "again, or Update Config & Reconnect will fail with a misleading "
                                  "'no token' error.")
                        else:
                            _mlog("Copied the New Authentik Machine's SSH credentials into the console's "
                                  "Authentik deployment target, so Update Config & Reconnect / logs / "
                                  "control work without re-entering them.")
                # TAK Portal's AUTHENTIK_URL is computed from authentik_deployment at
                # settings-build time -- it doesn't auto-update just because Authentik
                # moved. Push a refresh through infra-TAK's own reconfigure endpoint
                # (which also restarts the container) so TAK Portal actually points at
                # the New Authentik Machine instead of silently keeping the old address.
                if _takportal_installed():
                    _mlog('Refreshing TAK Portal settings (AUTHENTIK_URL) and restarting it...')
                    tp_ok, tp_msg = _trigger_takportal_reconfigure(load_settings, cookie_header)
                    _mlog(('TAK Portal: ' if tp_ok else 'WARNING: TAK Portal reconfigure failed: ') + (tp_msg or ('ok' if tp_ok else 'unknown error')))
                else:
                    _mlog('TAK Portal not installed — skipping its settings refresh.')
            MIGRATE_STATE.update({'running': False, 'complete': ok, 'error': not ok, 'stage': 'repoint'})
        except Exception as e:
            _mlog(f'ERROR: {e}')
            MIGRATE_STATE.update({'running': False, 'error': True})

    @app.route('/api/authentik/migrate/repoint', methods=['POST'])
    @login_required
    def authentik_migrate_repoint():
        if MIGRATE_STATE.get('running'):
            return jsonify({'error': 'Migration step already in progress'}), 409
        data = request.get_json() or {}
        new_ip = (data.get('ip') or '').strip()
        allow_plain_http = data.get('allow_plain_http') is True
        problem = _plain_http_problem(new_ip, allow_plain_http) if _IP_RE.match(new_ip) else f'invalid IP: {new_ip}'
        if problem:
            return jsonify({'error': problem}), 400
        # request.cookies only exists inside this request's context -- _run_repoint
        # runs in a background thread, where Flask's request proxy is unavailable,
        # so the cookie needed to call the TAK Portal API as this same logged-in
        # user has to be captured here and passed in explicitly.
        cookie_header = '; '.join(f'{k}={v}' for k, v in request.cookies.items())
        threading.Thread(target=_run_repoint, args=(new_ip, cookie_header, allow_plain_http), daemon=True).start()
        return jsonify({'success': True})

    # ------------------------------------------------------------------
    # Dry run — read-only checks on both machines; changes nothing
    # ------------------------------------------------------------------
    def _probe_machine(label, cfg, backup_dir):
        """Run the read-only probe on one machine. cfg None = this console."""
        result = {'label': label, 'reachable': False, 'error': '', 'info': {}, 'backup_dir': backup_dir}
        cmd = _dry_run_probe_command(backup_dir)
        if cfg is None:
            ok, out = _run_local(cmd, timeout=60)
        else:
            preflight_error = _ssh_preflight(cfg, label)
            if preflight_error:
                result['error'] = preflight_error
                return result
            ok, out = ssh_probe(cfg, cmd, timeout=60)
            out = _redact(out)
            if not ok:
                result['error'] = _diagnose_ssh_failure(out) or (out.strip()[-300:] or 'SSH failed')
                return result
        result['info'] = _parse_probe_output(out)
        # A probe that ran prints at least DOCKER=...; anything else means it didn't.
        result['reachable'] = bool(ok or result['info']) and 'DOCKER' in result['info']
        if not result['reachable'] and not result['error']:
            result['error'] = out.strip()[-300:] or 'probe produced no output'
        return result

    def _run_dry_run():
        MIGRATE_STATE.update({'running': True, 'stage': 'dry-run', 'complete': False, 'error': False, 'needs_force': False})
        MIGRATE_LOG.clear()
        try:
            _mlog('Dry run: read-only checks on both machines. Nothing is changed.')
            current_cfg = get_deploy_cfg(load_settings(), 'authentik_deployment')
            old_remote = current_cfg.get('remote', {}) or {}
            if current_cfg.get('target_mode') == 'remote' and (old_remote.get('host') or '').strip():
                _mlog(f"Old Authentik Machine is remote ({old_remote.get('host')}) — checking over SSH...")
                old = _probe_machine('Old Authentik Machine', old_remote, REMOTE_BACKUP_DIR)
            else:
                _mlog('Old Authentik Machine is this console — checking locally...')
                old = _probe_machine('Old Authentik Machine', None, WORK_DIR)
            new_cfg = _new_machine_cfg()
            if not _ssh_new_machine_ok(new_cfg):
                new = {'label': 'New Authentik Machine', 'reachable': False,
                       'error': 'not configured — fill in step 1 first', 'info': {}, 'backup_dir': REMOTE_BACKUP_DIR}
            else:
                _mlog(f"Checking New Authentik Machine ({new_cfg.get('host')}) over SSH...")
                new = _probe_machine('New Authentik Machine', new_cfg, REMOTE_BACKUP_DIR)
            report = _evaluate_dry_run(old, new)
            marks = {'ok': 'OK  ', 'warn': 'WARN', 'fail': 'FAIL'}
            for level, msg in report:
                _mlog(f'{marks[level]} {msg}')
            fails = sum(1 for level, _ in report if level == 'fail')
            warns = sum(1 for level, _ in report if level == 'warn')
            if fails:
                _mlog(f'Dry run: {fails} problem(s) to fix before migrating, {warns} warning(s). Nothing was changed.')
            else:
                _mlog(f'Dry run passed with {warns} warning(s). Nothing was changed.')
            _save_state(load_settings, save_settings, last_dry_run={
                'created': time.strftime('%Y-%m-%d %H:%M:%S'), 'passed': not fails,
                'report': [list(r) for r in report],
            })
            MIGRATE_STATE.update({'running': False, 'complete': not fails, 'error': bool(fails), 'stage': 'dry-run'})
        except Exception as e:
            _mlog(f'ERROR: {e}')
            MIGRATE_STATE.update({'running': False, 'error': True})

    @app.route('/api/authentik/migrate/dry-run', methods=['POST'])
    @login_required
    def authentik_migrate_dry_run():
        if MIGRATE_STATE.get('running'):
            return jsonify({'error': 'Migration step already in progress'}), 409
        threading.Thread(target=_run_dry_run, daemon=True).start()
        return jsonify({'success': True})

    # ------------------------------------------------------------------
    # Rollback — point console + Caddy back at the Old Authentik Machine,
    # through the same authentik-repoint-caddy.sh the repoint step uses.
    # ------------------------------------------------------------------
    def _run_rollback(cookie_header='', allow_plain_http=False):
        MIGRATE_STATE.update({'running': True, 'stage': 'rollback', 'complete': False, 'error': False, 'needs_force': False})
        MIGRATE_LOG.clear()
        try:
            ip, snapshot = _rollback_target(_load_state(load_settings))
            if not ip:
                host = (snapshot.get('remote') or {}).get('host')
                _mlog(f"ERROR: the Old Authentik Machine was recorded as '{host}', not an IPv4 address. "
                      'Run authentik-repoint-caddy.sh by hand with its IP.')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            problem = _plain_http_problem(ip, allow_plain_http)
            if problem:
                _mlog(f'ERROR: {problem}')
                MIGRATE_STATE.update({'running': False, 'error': True})
                return
            where = 'this console (127.0.0.1)' if ip == '127.0.0.1' else ip
            _mlog(f'Rolling back: pointing console + Caddy at the Old Authentik Machine on {where}...')
            _mlog('The Old Authentik Machine must still be running. If you stopped it, start it first '
                  '(cd ~/authentik && docker compose up -d) and run this again.')
            repoint_script = os.path.join(SCRIPTS_DIR, 'authentik-repoint-caddy.sh')
            ok, out = _run_local(_repoint_command(repoint_script, ip, allow_plain_http), timeout=60)
            _mlog(out)
            if ok:
                if snapshot.get('target_mode') == 'remote':
                    # The repoint copied the New Authentik Machine's SSH settings onto
                    # authentik_deployment.remote; put the old machine's back.
                    settings2 = load_settings()
                    ak_cfg = settings2.get('authentik_deployment') or {}
                    if ak_cfg.get('target_mode') == 'remote':
                        remote = ak_cfg.get('remote') or {}
                        remote.update(snapshot.get('remote') or {})
                        remote['ssh_password'] = ''
                        ak_cfg['remote'] = remote
                        settings2['authentik_deployment'] = ak_cfg
                        save_settings(settings2)
                        _mlog("Restored the Old Authentik Machine's SSH settings on the console's Authentik target.")
                        if remote.get('auth_method') == 'password':
                            _mlog('WARNING: it uses password auth and passwords are not kept for rollback. '
                                  "Re-enter it under step 2's SSH credentials.")
                _save_state(load_settings, save_settings, chosen_ip='', previous_deployment=None)
                if _takportal_installed():
                    _mlog('Refreshing TAK Portal settings (AUTHENTIK_URL) and restarting it...')
                    tp_ok, tp_msg = _trigger_takportal_reconfigure(load_settings, cookie_header)
                    _mlog(('TAK Portal: ' if tp_ok else 'WARNING: TAK Portal reconfigure failed: ') + (tp_msg or ('ok' if tp_ok else 'unknown error')))
                _mlog('Rollback done. Run Update Config & Reconnect on the Authentik page, then check a login.')
            MIGRATE_STATE.update({'running': False, 'complete': ok, 'error': not ok, 'stage': 'rollback'})
        except Exception as e:
            _mlog(f'ERROR: {e}')
            MIGRATE_STATE.update({'running': False, 'error': True})

    @app.route('/api/authentik/migrate/rollback', methods=['POST'])
    @login_required
    def authentik_migrate_rollback():
        if MIGRATE_STATE.get('running'):
            return jsonify({'error': 'Migration step already in progress'}), 409
        data = request.get_json() or {}
        allow_plain_http = data.get('allow_plain_http') is True
        cookie_header = '; '.join(f'{k}={v}' for k, v in request.cookies.items())
        threading.Thread(target=_run_rollback, args=(cookie_header, allow_plain_http), daemon=True).start()
        return jsonify({'success': True})

    @app.route('/api/authentik/migrate/log')
    @login_required
    def authentik_migrate_log():
        idx = request.args.get('index', 0, type=int)
        return jsonify({
            'entries': MIGRATE_LOG[idx:], 'total': len(MIGRATE_LOG),
            'running': MIGRATE_STATE['running'], 'stage': MIGRATE_STATE['stage'],
            'complete': MIGRATE_STATE['complete'], 'error': MIGRATE_STATE['error'],
            'needs_force': MIGRATE_STATE['needs_force'],
        })

    # ------------------------------------------------------------------
    # Self-update — pulls this module's own repo and re-syncs it into the
    # running console. This is the "download changes" button.
    # ------------------------------------------------------------------
    def _run_self_update():
        SELF_UPDATE_STATE.update({'running': True, 'complete': False, 'error': False, 'restarted': False})
        SELF_UPDATE_LOG.clear()
        try:
            install_sh = os.path.join(MODULE_CHECKOUT_DIR, 'install.sh')
            if not os.path.exists(install_sh):
                _sulog(f'ERROR: module checkout not found at {MODULE_CHECKOUT_DIR}. Run install.sh once by hand first.')
                SELF_UPDATE_STATE.update({'running': False, 'error': True})
                return
            _sulog(f'Currently installed: v{MODULE_VERSION}. git pull on module repo + re-sync into console...')
            ok, out = _run_local(f'bash "{install_sh}" --sync', timeout=180)
            _sulog(out)
            if not ok:
                SELF_UPDATE_STATE.update({'running': False, 'error': True})
                return
            new_console_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'migrate_authentik.py')
            ok_v, new_version_out = _run_local(
                f"grep -m1 \"^MODULE_VERSION\" \"{new_console_file}\" | sed -E \"s/.*= *'([^']+)'.*/\\1/\"",
                timeout=10,
            )
            new_version = new_version_out.strip() if ok_v else '?'
            _sulog(f'Synced version: v{new_version}' + (' (unchanged)' if new_version == MODULE_VERSION else ' (updated)'))
            # install.sh already scheduled the console restart itself (detached via
            # systemd-run, see install.sh) — don't restart again here. A second,
            # direct `systemctl restart` from this process would kill this very
            # thread before it could report back, the same bug install.sh's own
            # restart used to have.
            _sulog(f'{CONSOLE_SERVICE} restart was scheduled by install.sh — applies within a few seconds.')
            SELF_UPDATE_STATE.update({'running': False, 'complete': True, 'restarted': True})
        except Exception as e:
            _sulog(f'ERROR: {e}')
            SELF_UPDATE_STATE.update({'running': False, 'error': True})

    @app.route('/api/authentik/migrate/self-update', methods=['POST'])
    @login_required
    def authentik_migrate_self_update():
        if SELF_UPDATE_STATE.get('running'):
            return jsonify({'error': 'Update already in progress'}), 409
        # The console process restarts mid-update — respond immediately and
        # let the UI poll the log until the connection drops, then reload.
        threading.Thread(target=_run_self_update, daemon=True).start()
        return jsonify({'success': True})

    @app.route('/api/authentik/migrate/self-update/log')
    @login_required
    def authentik_migrate_self_update_log():
        idx = request.args.get('index', 0, type=int)
        return jsonify({
            'entries': SELF_UPDATE_LOG[idx:], 'total': len(SELF_UPDATE_LOG),
            'running': SELF_UPDATE_STATE['running'], 'complete': SELF_UPDATE_STATE['complete'],
            'error': SELF_UPDATE_STATE['error'], 'restarted': SELF_UPDATE_STATE['restarted'],
        })

    # ------------------------------------------------------------------
    # Uninstall — removes this module's registration + button from app.py,
    # deletes migrate_authentik.py, restarts the console. Leaves
    # scripts/authentik-migrate/*.sh alone (infra-TAK's own toolkit).
    # ------------------------------------------------------------------
    def _run_uninstall():
        UNINSTALL_STATE.update({'running': True, 'complete': False, 'error': False, 'restarted': False})
        UNINSTALL_LOG.clear()
        try:
            uninstall_sh = os.path.join(MODULE_CHECKOUT_DIR, 'uninstall.sh')
            if not os.path.exists(uninstall_sh):
                _uilog(f'ERROR: module checkout not found at {MODULE_CHECKOUT_DIR}.')
                UNINSTALL_STATE.update({'running': False, 'error': True})
                return
            _uilog('Removing module registration + button from app.py...')
            ok, out = _run_local(f'bash "{uninstall_sh}"', timeout=60)
            _uilog(out)
            UNINSTALL_STATE.update({'running': False, 'complete': ok, 'error': not ok, 'restarted': ok})
        except Exception as e:
            _uilog(f'ERROR: {e}')
            UNINSTALL_STATE.update({'running': False, 'error': True})

    @app.route('/api/authentik/migrate/uninstall', methods=['POST'])
    @login_required
    def authentik_migrate_uninstall():
        if UNINSTALL_STATE.get('running'):
            return jsonify({'error': 'Uninstall already in progress'}), 409
        # Console restarts mid-uninstall (this route's own module gets
        # unregistered) — respond immediately, UI polls the log until the
        # connection drops.
        threading.Thread(target=_run_uninstall, daemon=True).start()
        return jsonify({'success': True})

    @app.route('/api/authentik/migrate/uninstall/log')
    @login_required
    def authentik_migrate_uninstall_log():
        idx = request.args.get('index', 0, type=int)
        return jsonify({
            'entries': UNINSTALL_LOG[idx:], 'total': len(UNINSTALL_LOG),
            'running': UNINSTALL_STATE['running'], 'complete': UNINSTALL_STATE['complete'],
            'error': UNINSTALL_STATE['error'], 'restarted': UNINSTALL_STATE['restarted'],
        })


MIGRATE_TEMPLATE = '''<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Migrate Authentik — infra-TAK</title>
<style>
:root{--bg-deep:#080b14;--bg-surface:#0f1219;--bg-card:#161b26;--border:#1e2736;--text-primary:#f1f5f9;--text-secondary:#cbd5e1;--text-dim:#94a3b8;--accent:#3b82f6;--cyan:#06b6d4;--green:#10b981;--red:#ef4444;--yellow:#eab308}
*{box-sizing:border-box}
body{background:var(--bg-deep);color:var(--text-primary);font-family:'DM Sans',sans-serif;margin:0;padding:32px;width:100%}
h1{font-size:20px;margin:0 0 4px}
.sub{color:var(--text-dim);font-size:13px;margin-bottom:24px}
.card{background:var(--bg-card);border:1px solid var(--border);border-radius:12px;padding:22px;margin-bottom:18px}
.card-title{font-size:13px;font-weight:600;color:var(--text-dim);text-transform:uppercase;letter-spacing:.08em;margin-bottom:14px}
.form-label{display:block;font-size:12px;color:var(--text-secondary);margin-bottom:6px}
.form-input{width:100%;background:#0a0e1a;border:1px solid var(--border);border-radius:8px;padding:9px 12px;color:var(--text-primary);font-size:13px;font-family:'DM Sans',sans-serif;margin-bottom:12px}
.row{display:flex;gap:12px}
.row .form-input{flex:1}
.btn{padding:9px 18px;border-radius:8px;font-size:13px;font-weight:600;cursor:pointer;border:1px solid var(--border);background:rgba(255,255,255,.05);color:var(--text-secondary)}
.btn-primary{background:var(--accent);color:#fff;border-color:var(--accent)}
.btn-primary:disabled,.btn:disabled{opacity:.5;cursor:not-allowed}
.btn-ghost{background:transparent}
pre#log{background:#05070c;border:1px solid var(--border);border-radius:8px;padding:12px;font-family:'JetBrains Mono',monospace;font-size:11.5px;color:var(--text-secondary);max-height:280px;overflow-y:auto;white-space:pre-wrap}
.hint{font-size:11px;color:var(--text-dim);margin-top:-6px;margin-bottom:12px}
.status{font-size:12px;font-weight:600;margin-left:10px}
.status.ok{color:var(--green)}.status.err{color:var(--red)}
a.back{color:var(--cyan);text-decoration:none;font-size:12px}
.btn-danger{background:rgba(239,68,68,.12);color:var(--red);border-color:rgba(239,68,68,.3)}
.card{transition:box-shadow .4s,border-color .4s}
.card.flash{box-shadow:0 0 0 2px var(--accent);border-color:var(--accent)}
.page-header{display:flex;justify-content:space-between;align-items:flex-start;gap:20px;margin-bottom:24px}
.settings-wrap{position:relative;flex-shrink:0}
.settings-btn{width:38px;height:38px;border-radius:8px;background:rgba(255,255,255,.05);border:1px solid var(--border);color:var(--text-secondary);font-size:17px;cursor:pointer;line-height:1}
.settings-btn:hover{color:var(--text-primary);border-color:var(--text-dim)}
.settings-panel{display:none;position:absolute;right:0;top:46px;width:380px;max-width:90vw;z-index:30;background:var(--bg-card);border:1px solid var(--border);border-radius:12px;padding:18px;box-shadow:0 12px 32px rgba(0,0,0,.5)}
.settings-panel.open{display:block}
.settings-section + .settings-section{margin-top:18px;padding-top:18px;border-top:1px solid var(--border)}
.settings-section .card-title{margin-bottom:10px}
</style></head>
<body>
<div class="page-header">
  <div>
    <a class="back" href="/authentik">&larr; Back to Authentik</a>
    <h1>Migrate Authentik to a New Authentik Machine <span style="font-size:11px;font-weight:400;color:var(--text-dim);font-family:'JetBrains Mono',monospace">v{{ module_version }}</span></h1>
    <div class="sub" style="margin-bottom:0">Backs up Authentik from the Old Authentik Machine (detected automatically — no input needed), restores it on the New Authentik Machine you specify below, then points Caddy + this console at it. Mirrors scripts/authentik-migrate — nothing here touches the old machine destructively.</div>
  </div>
  <div class="settings-wrap">
    <button type="button" class="settings-btn" id="settings-btn" onclick="toggleSettings(event)" title="Module updates &amp; removal">&#9881;</button>
    <div class="settings-panel" id="settings-panel">
      <div class="settings-section">
        <div class="card-title">Module updates</div>
        <div class="hint">Pulls the latest InfraTAK-Module-MigrateAuthentik changes and re-syncs them into this console (restarts the console service to load them).</div>
        <button class="btn btn-ghost" id="btn-selfupdate" onclick="selfUpdate()">Download changes &amp; apply</button>
        <span id="su-status" class="status"></span>
        <pre id="su-log" style="margin-top:10px;display:none"></pre>
      </div>
      <div class="settings-section">
        <div class="card-title">Remove module</div>
        <div class="hint">Removes the Migrate button and this wizard from the console (restarts the console service). Does not touch scripts/authentik-migrate — that's infra-TAK's own toolkit — and does not undo any migration you already ran.</div>
        <button class="btn btn-danger" id="btn-uninstall" onclick="uninstallModule()">Uninstall module</button>
        <span id="ui-status" class="status"></span>
        <pre id="ui-log" style="margin-top:10px;display:none"></pre>
      </div>
    </div>
  </div>
</div>

<div class="card" id="step-new-machine">
  <div class="card-title">1 &middot; New Authentik Machine <span style="text-transform:none;font-weight:400;color:var(--text-dim)">(the machine you're moving Authentik TO)</span></div>
  <div class="row">
    <div style="flex:2">
      <label class="form-label">Host / IP</label>
      <input class="form-input" id="new-host" placeholder="192.0.2.10" value="{{ new_machine.host or '' }}">
    </div>
    <div>
      <label class="form-label">SSH user</label>
      <input class="form-input" id="new-user" value="{{ new_machine.ssh_user or 'root' }}">
    </div>
    <div>
      <label class="form-label">SSH port</label>
      <input class="form-input" id="new-port" value="{{ new_machine.ssh_port or 22 }}">
    </div>
  </div>
  <label class="form-label">Auth</label>
  <select class="form-input" id="new-auth">
    <option value="ssh_key" {% if new_machine.auth_method != 'password' %}selected{% endif %}>SSH key</option>
    <option value="password" {% if new_machine.auth_method == 'password' %}selected{% endif %}>Password</option>
  </select>
  <input class="form-input" id="new-key" placeholder="~/.ssh/id_ed25519" value="{{ new_machine.ssh_key_path or '~/.ssh/id_ed25519' }}">
  <div style="display:flex;gap:8px;align-items:center">
    <input class="form-input" id="new-pass" type="password" autocomplete="new-password" style="margin-bottom:0" placeholder="{% if new_machine.ssh_password %}(saved — leave blank to keep it){% else %}SSH password (if using password auth){% endif %}">
    <button type="button" class="btn btn-ghost" style="flex-shrink:0;padding:9px 12px" onclick="toggleShowPassword('new-pass', this)">show</button>
  </div>
  <div style="margin-bottom:12px"></div>
  <button class="btn btn-ghost" onclick="saveNewMachine()">Save New Authentik Machine</button>
  <button class="btn btn-ghost" onclick="testNewMachineSsh()">Test SSH</button>
  <span id="ssh-status" class="status"></span>
  <div class="hint" style="margin-top:12px;margin-bottom:6px">Password auth flaky, or don't have one yet? Generate a key here, then install it using the password once — after that you never need the password again.</div>
  <button class="btn btn-ghost" type="button" onclick="generateNewMachineSshKey()">Generate SSH key</button>
  <button class="btn btn-ghost" type="button" onclick="installNewMachineSshKey()">Install SSH key (uses password above, once)</button>
  <textarea class="form-input" id="new-pubkey" readonly rows="2" style="font-family:'JetBrains Mono',monospace;font-size:11px;margin-top:10px;resize:vertical" placeholder="Public key appears here after Generate"></textarea>
</div>

<div class="card" id="step-backup">
  <div class="card-title">2 &middot; Back Up Old Authentik Machine <span style="text-transform:none;font-weight:400;color:var(--text-dim)">(wherever Authentik runs today)</span></div>
  <div class="hint">Auto-detected from infra-TAK's existing Authentik deployment config (local or remote) — nothing to fill in here. Live pg_dump, no downtime.</div>
  {% if last_backup %}<div class="hint">Last backup: {{ last_backup.path }} ({{ last_backup.created }})</div>{% endif %}
  <div class="hint">Not sure both machines are ready? <b>Check first (dry run)</b> tests SSH to both, Docker, the Authentik version and free space in the backup folders, and reports in the live log. It changes nothing.</div>
  <button class="btn btn-ghost" id="btn-dry-run" onclick="runStep('dry-run')">Check first (dry run)</button>
  <button class="btn btn-primary" id="btn-backup" onclick="runStep('backup')">Run backup</button>
  <a href="/api/authentik/migrate/backup/download"><button class="btn btn-ghost" {% if not last_backup %}disabled{% endif %}>Download tarball</button></a>
  {% if old_machine.host %}
  <details style="margin-top:14px">
    <summary style="cursor:pointer;font-size:12px;color:var(--text-dim)">SSH credentials for {{ old_machine.host }} — fix these if the backup step (or Update Config &amp; Reconnect / logs / control on the Authentik page) can't connect</summary>
    <div style="margin-top:12px">
      <div class="row">
        <div>
          <label class="form-label">SSH user</label>
          <input class="form-input" id="old-user" value="{{ old_machine.ssh_user or 'root' }}">
        </div>
        <div>
          <label class="form-label">SSH port</label>
          <input class="form-input" id="old-port" value="{{ old_machine.ssh_port or 22 }}">
        </div>
      </div>
      <label class="form-label">Auth</label>
      <select class="form-input" id="old-auth">
        <option value="ssh_key" {% if old_machine.auth_method != 'password' %}selected{% endif %}>SSH key</option>
        <option value="password" {% if old_machine.auth_method == 'password' %}selected{% endif %}>Password</option>
      </select>
      <input class="form-input" id="old-key" placeholder="~/.ssh/id_ed25519" value="{{ old_machine.ssh_key_path or '~/.ssh/id_ed25519' }}">
      <div style="display:flex;gap:8px;align-items:center">
        <input class="form-input" id="old-pass" type="password" autocomplete="new-password" style="margin-bottom:0" placeholder="{% if old_machine.ssh_password %}(saved — leave blank to keep it){% else %}SSH password (if using password auth){% endif %}">
        <button type="button" class="btn btn-ghost" style="flex-shrink:0;padding:9px 12px" onclick="toggleShowPassword('old-pass', this)">show</button>
      </div>
      <div style="margin-bottom:12px"></div>
      <button class="btn btn-ghost" type="button" onclick="saveOldMachineCreds()">Save</button>
      <button class="btn btn-ghost" type="button" onclick="testOldMachineSsh()">Test SSH</button>
      <span id="old-ssh-status" class="status"></span>
      <div class="hint" style="margin-top:12px;margin-bottom:6px">Password auth flaky, or don't have one yet? Generate a key here, then install it using the password once — after that you never need the password again.</div>
      <button class="btn btn-ghost" type="button" onclick="generateOldMachineSshKey()">Generate SSH key</button>
      <button class="btn btn-ghost" type="button" onclick="installOldMachineSshKey()">Install SSH key (uses password above, once)</button>
      <textarea class="form-input" id="old-pubkey" readonly rows="2" style="font-family:'JetBrains Mono',monospace;font-size:11px;margin-top:10px;resize:vertical" placeholder="Public key appears here after Generate"></textarea>
    </div>
  </details>
  {% endif %}
</div>

<div class="card" id="step-restore">
  <div class="card-title">3 &middot; Restore on New Authentik Machine</div>
  <div class="hint">Copies the backup + installs Docker if needed, restores the DB before Authentik ever boots against it, brings the stack up. Uses the New Authentik Machine from step 1.</div>
  <button class="btn btn-primary" id="btn-restore" onclick="runStep('restore')">Copy + Restore on New Authentik Machine</button>
</div>

<div class="card" id="step-repoint">
  <div class="card-title">4 &middot; Point Console + Caddy at New Authentik Machine</div>
  <div class="hint">Runs locally on this console. Enter the IP the restore step reported (or 127.0.0.1 if the New Authentik Machine IS this console).</div>
  <input class="form-input" id="caddy-ip" placeholder="New Authentik IP" value="{{ chosen_ip or '' }}">
  <label class="hint" style="display:flex;gap:8px;align-items:flex-start;margin-bottom:12px"><input type="checkbox" id="caddy-plain-http" style="margin-top:2px"> <span>For another machine: Caddy reaches Authentik on port 9090 <b>without encryption</b>. Tick this only if that machine is on a private network you trust (same LAN/VLAN, or a VPN such as WireGuard, ZeroTier or Tailscale). Public addresses are refused.</span></label>
  <button class="btn btn-primary" id="btn-repoint" onclick="runRepoint()">Point console + Caddy now</button>
  <div class="hint" style="margin-top:16px">Something wrong after the switch? <b>Roll back</b> points the console + Caddy back at the Old Authentik Machine{% if rollback_ip %} ({{ rollback_ip }}){% endif %}, using the same script. The Old Authentik Machine must still be running. For an old machine on another host, the private-network box above applies too.</div>
  <button class="btn btn-danger" id="btn-rollback" onclick="runRollback()">Roll back to Old Authentik Machine</button>
</div>

<div class="card" id="step-log">
  <div class="card-title">Live log</div>
  <pre id="log">(idle)</pre>
</div>

<div class="card" id="step-done" style="display:none">
  <div class="card-title">Done</div>
  <div class="hint" style="margin-bottom:0">Console + Caddy now point at the New Authentik Machine (its SSH credentials were also copied onto the console's Authentik deployment target, so remote features keep working). If TAK Portal is installed, its settings (AUTHENTIK_URL) were refreshed and it was restarted automatically. Finish the cutover by hand: stop the Old Authentik Machine, verify DNS/firewall (including locking down LDAP 389/636 to the console's IP on the new box), run <strong>Update Config &amp; Reconnect</strong> on the Authentik page, verify logins, then decommission the old box.</div>
</div>

<script>
function toggleShowPassword(id, btn){
  var el=document.getElementById(id);
  var showing = el.type==='text';
  el.type = showing ? 'password' : 'text';
  btn.textContent = showing ? 'show' : 'hide';
}
function toggleSettings(evt){
  if(evt) evt.stopPropagation();
  document.getElementById('settings-panel').classList.toggle('open');
}
document.addEventListener('click', function(evt){
  var panel=document.getElementById('settings-panel');
  var btn=document.getElementById('settings-btn');
  if(panel.classList.contains('open') && !panel.contains(evt.target) && evt.target!==btn){
    panel.classList.remove('open');
  }
});
function collectNewMachine(){
  return {
    host: document.getElementById('new-host').value.trim(),
    ssh_user: document.getElementById('new-user').value.trim() || 'root',
    ssh_port: parseInt(document.getElementById('new-port').value) || 22,
    auth_method: document.getElementById('new-auth').value,
    ssh_key_path: document.getElementById('new-key').value.trim(),
    ssh_password: document.getElementById('new-pass').value,
  };
}
function goToStep(id){
  var el=document.getElementById(id);
  if(!el) return;
  el.scrollIntoView({behavior:'smooth', block:'start'});
  el.classList.add('flash');
  var clear=function(){ el.classList.remove('flash'); el.removeEventListener('click', clear); };
  el.addEventListener('click', clear);
}
function saveNewMachine(){
  fetch('/api/authentik/migrate/new-machine',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(collectNewMachine()),credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{document.getElementById('ssh-status').textContent=d.success?'saved':(d.error||'error');});
}
function testNewMachineSsh(){
  var st=document.getElementById('ssh-status'); st.textContent='testing...'; st.className='status';
  saveNewMachine();
  fetch('/api/authentik/migrate/new-machine/test-ssh',{method:'POST',credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{
      st.textContent=d.success?'reachable':('failed: '+(d.output||d.error||''));
      st.className='status '+(d.success?'ok':'err');
      if(d.success){ setTimeout(function(){ goToStep('step-backup'); }, 500); }
    });
}
function generateNewMachineSshKey(){
  var st=document.getElementById('ssh-status'); st.textContent='generating key...'; st.className='status';
  fetch('/api/authentik/migrate/new-machine/ensure-ssh-key',{method:'POST',credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{
      if(!d.success){ st.textContent=d.error||'key generation failed'; st.className='status err'; return; }
      if(d.key_path) document.getElementById('new-key').value=d.key_path;
      document.getElementById('new-auth').value='ssh_key';
      document.getElementById('new-pubkey').value=d.public_key||'';
      st.textContent='key ready'+(d.fingerprint?(' | '+d.fingerprint):''); st.className='status ok';
    });
}
function installNewMachineSshKey(){
  var pw=document.getElementById('new-pass').value;
  if(!pw){ alert('Type the password in the field above first — used once to install the key, then you can switch auth to SSH key and never need it again.'); return; }
  var st=document.getElementById('ssh-status'); st.textContent='installing key...'; st.className='status';
  saveNewMachine();
  fetch('/api/authentik/migrate/new-machine/install-ssh-key',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw}),credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{
      if(d.success && d.switched_to_key){
        document.getElementById('new-auth').value='ssh_key';
        document.getElementById('new-pass').value='';
        st.textContent='key installed and working — switched to SSH key auth; the password is no longer kept';
      } else {
        st.textContent=d.success?'key installed — switch auth to SSH key and Save':(d.error||'install failed');
      }
      st.className='status '+(d.success?'ok':'err');
    });
}
function collectOldMachineCreds(){
  return {
    ssh_user: document.getElementById('old-user').value.trim() || 'root',
    ssh_port: parseInt(document.getElementById('old-port').value) || 22,
    auth_method: document.getElementById('old-auth').value,
    ssh_key_path: document.getElementById('old-key').value.trim(),
    ssh_password: document.getElementById('old-pass').value,
  };
}
function saveOldMachineCreds(cb){
  fetch('/api/authentik/migrate/old-machine/creds',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(collectOldMachineCreds()),credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{ if(cb) cb(d); });
}
function testOldMachineSsh(){
  var st=document.getElementById('old-ssh-status'); st.textContent='testing...'; st.className='status';
  saveOldMachineCreds(function(){
    fetch('/api/authentik/migrate/old-machine/test-ssh',{method:'POST',credentials:'same-origin'})
      .then(r=>r.json()).then(d=>{
        st.textContent=d.success?'reachable':('failed: '+(d.output||d.error||''));
        st.className='status '+(d.success?'ok':'err');
      });
  });
}
function generateOldMachineSshKey(){
  // Reuses infra-TAK's own Authentik-remote key endpoint -- "Old Authentik
  // Machine" IS authentik_deployment.remote, so no need for a separate key.
  // Passing config.remote.auth_method here matters: that endpoint only ever
  // persists ssh_key_path on its own, never auth_method, so without this
  // override generating a key would leave auth_method saved as "password"
  // even though the UI dropdown flips to "SSH key" -- the backup step
  // reads the saved value, not the dropdown, and would keep trying (and
  // failing) password auth regardless of a freshly generated, uninstalled-
  // looking-installed key.
  var st=document.getElementById('old-ssh-status'); st.textContent='generating key...'; st.className='status';
  fetch('/api/authentik/remote/ensure-ssh-key',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({config:{remote:{auth_method:'ssh_key'}}}),credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{
      if(!d||!d.success){ st.textContent=(d&&d.error)||'key generation failed'; st.className='status err'; return; }
      if(d.key_path) document.getElementById('old-key').value=d.key_path;
      document.getElementById('old-auth').value='ssh_key';
      document.getElementById('old-pubkey').value=d.public_key||'';
      st.textContent='key ready, saved as this target auth method'+(d.fingerprint?(' | '+d.fingerprint):''); st.className='status ok';
    });
}
function installOldMachineSshKey(){
  var pw=document.getElementById('old-pass').value;
  if(!pw){ alert('Type the password in the field above first — used once to install the key, then you can switch auth to SSH key and never need it again.'); return; }
  var st=document.getElementById('old-ssh-status'); st.textContent='installing key...'; st.className='status';
  fetch('/api/authentik/remote/install-ssh-key',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw}),credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{
      st.textContent=(d&&d.success)?'key installed — you can switch auth to SSH key now':((d&&d.error)||'install failed');
      st.className='status '+((d&&d.success)?'ok':'err');
    });
}
var pollTimer=null;
var pollStage=null;
function pollLog(){
  fetch('/api/authentik/migrate/log?index=0',{credentials:'same-origin'}).then(r=>r.json()).then(d=>{
    document.getElementById('log').textContent = d.entries.length ? d.entries.join('\\n') : '(idle)';
    document.getElementById('log').scrollTop = document.getElementById('log').scrollHeight;
    if(!d.running){
      clearInterval(pollTimer); setButtons(false);
      if(!d.error && d.complete){
        var next = {backup:'step-restore', restore:'step-repoint', repoint:'step-done'}[d.stage || pollStage];
        if(next === 'step-done') document.getElementById('step-done').style.display='';
        if(next) setTimeout(function(){ goToStep(next); }, 400);
      } else if(d.error && d.needs_force){
        setTimeout(function(){
          goToStep('step-log');
          if(confirm('Authentik is already installed on the New Authentik Machine. Overwrite it with this backup?\\n\\nThis stops its containers and DELETES its current database volumes on the NEW machine — the backup you\\'re restoring is not affected.')){
            runStep('restore', {force:true});
          }
        }, 300);
      } else if(d.error){
        setTimeout(function(){ goToStep('step-log'); }, 300);
      }
    }
  });
}
function setButtons(disabled){
  ['btn-dry-run','btn-backup','btn-restore','btn-repoint','btn-rollback'].forEach(id=>document.getElementById(id).disabled=disabled);
}
function runStep(step, extraBody){
  setButtons(true);
  pollStage=step;
  fetch('/api/authentik/migrate/'+step,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(extraBody||{}),credentials:'same-origin'}).then(r=>r.json()).then(d=>{
    if(d.error){ alert(d.error); setButtons(false); return; }
    goToStep('step-log');
    pollTimer=setInterval(pollLog,1500); pollLog();
  });
}
function runRepoint(){
  setButtons(true);
  pollStage='repoint';
  var ip=document.getElementById('caddy-ip').value.trim();
  var allowPlain=document.getElementById('caddy-plain-http').checked;
  fetch('/api/authentik/migrate/repoint',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ip:ip,allow_plain_http:allowPlain}),credentials:'same-origin'})
    .then(r=>r.json()).then(d=>{
      if(d.error){ alert(d.error); setButtons(false); return; }
      goToStep('step-log');
      pollTimer=setInterval(pollLog,1500); pollLog();
    });
}
function runRollback(){
  if(!confirm('Point the console + Caddy back at the Old Authentik Machine?\\n\\nIt must still be running. Users who logged in on the New Authentik Machine will need to log in again.')) return;
  runStep('rollback', {allow_plain_http: document.getElementById('caddy-plain-http').checked});
}
function selfUpdate(){
  var st=document.getElementById('su-status'); st.textContent='updating...'; st.className='status';
  var log=document.getElementById('su-log'); log.style.display='block';
  document.getElementById('btn-selfupdate').disabled=true;
  fetch('/api/authentik/migrate/self-update',{method:'POST',credentials:'same-origin'}).then(r=>r.json()).then(d=>{
    if(d.error){ st.textContent=d.error; st.className='status err'; document.getElementById('btn-selfupdate').disabled=false; return; }
    var t=setInterval(function(){
      fetch('/api/authentik/migrate/self-update/log?index=0',{credentials:'same-origin'}).then(r=>r.json()).then(function(dd){
        log.textContent = dd.entries.join('\\n');
        if(!dd.running){
          clearInterval(t);
          st.textContent = dd.error ? 'failed' : (dd.restarted ? 'applied — console restarted, reloading...' : 'applied');
          st.className='status '+(dd.error?'err':'ok');
          if(!dd.error && dd.restarted){ setTimeout(function(){ window.location.reload(); }, 4000); }
          else { document.getElementById('btn-selfupdate').disabled=false; }
        }
      }).catch(function(){
        // console process restarting — expected mid-update
        st.textContent='console restarting...';
      });
    }, 1500);
  });
}
function uninstallModule(){
  if(!confirm('Remove the Migrate Authentik module from this console? This restarts the console service. Your migration scripts and any backups already taken are left in place.')) return;
  var st=document.getElementById('ui-status'); st.textContent='uninstalling...'; st.className='status';
  var log=document.getElementById('ui-log'); log.style.display='block';
  document.getElementById('btn-uninstall').disabled=true;
  fetch('/api/authentik/migrate/uninstall',{method:'POST',credentials:'same-origin'}).then(r=>r.json()).then(d=>{
    if(d.error){ st.textContent=d.error; st.className='status err'; document.getElementById('btn-uninstall').disabled=false; return; }
    var t=setInterval(function(){
      fetch('/api/authentik/migrate/uninstall/log?index=0',{credentials:'same-origin'}).then(r=>r.json()).then(function(dd){
        log.textContent = dd.entries.join('\\n');
        if(!dd.running){
          clearInterval(t);
          st.textContent = dd.error ? 'failed' : 'removed — console restarted, redirecting...';
          st.className='status '+(dd.error?'err':'ok');
          if(!dd.error){ setTimeout(function(){ window.location.href='/authentik'; }, 4000); }
          else { document.getElementById('btn-uninstall').disabled=false; }
        }
      }).catch(function(){
        st.textContent='console restarting...';
      });
    }, 1500);
  });
}
</script>
</body></html>'''
