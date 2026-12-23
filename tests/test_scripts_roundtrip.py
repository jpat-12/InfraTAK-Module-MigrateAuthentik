"""Runs the real backup, restore and repoint scripts against two throwaway PostgreSQL servers.

The "old machine" and the "new machine" are two folders with one PostgreSQL cluster each. Small
stand-ins for docker, curl, caddy and systemctl sit first on PATH; pg_dump, psql, tar and the
scripts are real. The Authentik containers never run, so this does not replace VERIFY.md.

Skipped unless run as root (the scripts require it) with PostgreSQL server programs installed.
All data is synthetic.
"""

import glob
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, 'scripts')
PG_BINS = sorted(glob.glob('/usr/lib/postgresql/*/bin'))

DOCKER = r'''#!/bin/bash
# docker stand-in: "docker compose exec -T postgresql CMD" runs CMD against this machine's cluster.
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
  "network inspect") exit 0 ;;
  "compose version") echo "Docker Compose version test"; exit 0 ;;
  "compose ps") echo postgresql; exit 0 ;;
  "compose up"|"compose down") exit 0 ;;
  "compose exec") shift 4; PGHOST="$FAKE_PG" PGPORT=5432 exec "$@" ;;
esac
echo "Docker version test"
'''
CURL = '#!/bin/bash\ncase "$*" in *ifconfig.me*) exit 0;; esac\nprintf 200\n'
COMPOSE = 'services:\n  postgresql:\n    image: docker.io/library/postgres:16-alpine\n' \
          '  server:\n    image: ghcr.io/goauthentik/server:${AUTHENTIK_TAG:-2026.8.7}\n'


@unittest.skipUnless(os.geteuid() == 0 and PG_BINS and shutil.which('runuser'),
                     'needs root and PostgreSQL server programs')
class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.top = tempfile.mkdtemp(prefix='akrt-', dir='/tmp')
        os.chmod(self.top, 0o755)
        self.addCleanup(shutil.rmtree, self.top, ignore_errors=True)
        self.bin = os.path.join(self.top, 'bin')
        os.mkdir(self.bin)
        self.tool('docker', DOCKER)
        self.tool('curl', CURL)
        self.tool('systemctl', '#!/bin/bash\necho "systemctl $*" >> "$FAKE_LOG"\n')
        self.log = os.path.join(self.top, 'log')
        open(self.log, 'w').close()

    def tool(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, 'w') as f:
            f.write(body)
        os.chmod(path, 0o755)

    def machine(self, name):
        """A home folder and an empty PostgreSQL cluster, reachable only over its unix socket."""
        home, pg = os.path.join(self.top, name), os.path.join(self.top, name + '-pg')
        os.mkdir(home)
        os.mkdir(pg)
        shutil.chown(pg, 'nobody')
        run = ['runuser', '-u', 'nobody', '--']
        subprocess.run(run + [PG_BINS[-1] + '/initdb', '-A', 'trust', '-U', 'authentik', '-D', pg + '/d'],
                       check=True, capture_output=True, cwd=pg)
        ctl = run + [PG_BINS[-1] + '/pg_ctl', '-D', pg + '/d', '-w', '-l', pg + '/log']
        subprocess.run(ctl + ['-o', f"-k {pg} -c listen_addresses=''", 'start'],
                       check=True, stdout=subprocess.DEVNULL, cwd=pg)
        self.addCleanup(subprocess.run, ctl + ['-m', 'immediate', 'stop'], capture_output=True, cwd='/')
        subprocess.run(['createdb', '-h', pg, '-U', 'authentik', 'authentik'], capture_output=True)
        return home, pg

    def env(self, home, pg):
        path = os.pathsep.join([self.bin, PG_BINS[-1], os.environ['PATH']])
        return dict(os.environ, HOME=home, FAKE_PG=pg, FAKE_LOG=self.log, PATH=path)

    def sql(self, pg, text):
        r = subprocess.run(['psql', '-h', pg, '-U', 'authentik', '-d', 'authentik', '-tA',
                            '-v', 'ON_ERROR_STOP=1'], input=text, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def script(self, name, args, home, pg):
        return subprocess.run(['bash', os.path.join(SCRIPTS, name)] + args, env=self.env(home, pg),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)

    def old_machine(self):
        home, pg = self.machine('old')
        ak = os.path.join(home, 'authentik')
        os.makedirs(ak + '/blueprints')
        for rel, text in (('.env', 'PG_USER=authentik\nPG_DB=authentik\nPG_PASS=synthetic\n'),
                          ('docker-compose.yml', COMPOSE), ('blueprints/tak.yaml', 'version: 1\n')):
            with open(os.path.join(ak, rel), 'w') as f:
                f.write(text)
        self.sql(pg, ''.join(f'create table t{i} (id serial primary key, v text);' for i in range(60))
                 + "insert into t0(v) select 'user-' || g || E' \\u00e9\\n' from generate_series(1,500) g;"
                 'create table child (id int references t0(id)); insert into child values (7);')
        return home, pg

    def digest(self, pg):
        return self.sql(pg, "select count(*), md5(string_agg(id || v, '' order by id)) from t0;"
                        'select count(*) from child;'
                        "select count(*) from information_schema.tables where table_schema='public';")

    def backup(self, home, pg, out):
        r = self.script('authentik-backup.sh', [out], home, pg)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        files = glob.glob(out + '/*.tar.gz')
        self.assertEqual(len(files), 1)
        return files[0]

    def test_backup_then_restore_keeps_every_row(self):
        old, old_pg = self.old_machine()
        new, new_pg = self.machine('new')
        tarball = self.backup(old, old_pg, os.path.join(self.top, 'out'))
        self.assertEqual(stat.S_IMODE(os.stat(tarball).st_mode), 0o600)
        r = self.script('authentik-restore.sh', [tarball], new, new_pg)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('checksum verified', r.stdout)
        self.assertEqual(self.digest(old_pg), self.digest(new_pg))
        for rel in ('.env', 'docker-compose.yml', 'blueprints/tak.yaml'):
            with open(os.path.join(old, 'authentik', rel)) as a, open(os.path.join(new, 'authentik', rel)) as b:
                self.assertEqual(a.read(), b.read())
        self.assertEqual(stat.S_IMODE(os.stat(new + '/authentik/.env').st_mode), 0o600)
        with open(self.log) as f:
            ups = [line.strip() for line in f if line.startswith('compose up')]
        self.assertEqual(ups, ['compose up -d postgresql redis', 'compose up -d'],
                         'the database must be restored before the server starts')
        again = self.script('authentik-restore.sh', [tarball], new, new_pg)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn('already exists', again.stderr)

    def test_changed_dump_is_refused(self):
        old, old_pg = self.old_machine()
        new, new_pg = self.machine('new')
        tarball = self.backup(old, old_pg, os.path.join(self.top, 'out'))
        work = os.path.join(self.top, 'edit')
        with tarfile.open(tarball) as t:
            t.extractall(work)
        name = os.listdir(work)[0]
        with open(os.path.join(work, name, 'database.sql'), 'a') as f:
            f.write('-- changed\n')
        with tarfile.open(tarball, 'w:gz') as t:
            t.add(os.path.join(work, name), name)
        r = self.script('authentik-restore.sh', [tarball], new, new_pg)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('checksum mismatch', r.stderr)
        self.assertFalse(os.path.exists(new + '/authentik'))


@unittest.skipUnless(os.geteuid() == 0, 'the script requires root')
class Repoint(unittest.TestCase):
    OLD = {'fqdn': 'example.org', 'authentik_deployment': {'target_mode': 'local'}}
    CADDY = 'auth.example.org {\n    reverse_proxy 127.0.0.1:9090\n}\n'

    def run_repoint(self, args, caddy_exit):
        if any(os.path.exists(d + '/.config/settings.json') for d in
               ('/opt/infra-TAK', '/opt/infra-tak', '/opt/infratak', '/root/infra-TAK', '/root/infra-tak')):
            self.skipTest('a real infra-TAK console is installed here')
        top = tempfile.mkdtemp(prefix='akrp-')
        self.addCleanup(shutil.rmtree, top, ignore_errors=True)
        self.settings = top + '/infra-TAK/.config/settings.json'
        self.caddyfile = top + '/Caddyfile'
        os.makedirs(os.path.dirname(self.settings))
        open(top + '/infra-TAK/app.py', 'w').close()
        with open(self.settings, 'w') as f:
            json.dump(self.OLD, f)
        with open(self.caddyfile, 'w') as f:
            f.write(self.CADDY)
        for name, body in (('curl', CURL), ('systemctl', '#!/bin/bash\nexit 0\n'),
                           ('caddy', f'#!/bin/bash\nexit {caddy_exit}\n')):
            with open(os.path.join(top, name), 'w') as f:
                f.write(body)
            os.chmod(os.path.join(top, name), 0o755)
        with open(SCRIPTS + '/authentik-repoint-caddy.sh') as f:
            text = f.read()
        self.assertIn('CADDYFILE=/etc/caddy/Caddyfile\n', text)
        copy = top + '/repoint.sh'
        with open(copy, 'w') as f:
            f.write(text.replace('CADDYFILE=/etc/caddy/Caddyfile\n', f'CADDYFILE={self.caddyfile}\n'))
        return subprocess.run(['bash', copy] + args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=dict(os.environ, HOME=top, PATH=top + os.pathsep + os.environ['PATH']))

    def state(self):
        with open(self.settings) as a, open(self.caddyfile) as b:
            return json.load(a), b.read()

    def test_moves_console_and_caddy_together(self):
        r = self.run_repoint(['10.99.0.5', '--allow-plain-http'], 0)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        settings, caddy = self.state()
        self.assertEqual(settings['authentik_deployment']['remote']['host'], '10.99.0.5')
        self.assertIn('reverse_proxy 10.99.0.5:9090', caddy)

    def test_rejected_caddyfile_puts_both_files_back(self):
        r = self.run_repoint(['10.99.0.5', '--allow-plain-http'], 1)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.state(), (self.OLD, self.CADDY))


@unittest.skipUnless(os.geteuid() == 0, 'install.sh requires root')
class InstallerVersionCheck(unittest.TestCase):
    ESRI = "print(f'[esri] Failed to register Esri CoT Bridge module: {_e}', flush=True)\n"
    BUTTON = '<button class="control-btn" onclick="reconfigureAk()">\U0001f504 Update config</button>\n'

    def install(self, app_text):
        top = tempfile.mkdtemp(prefix='akin-')
        self.addCleanup(shutil.rmtree, top, ignore_errors=True)
        repo, console = top + '/repo', top + '/infra-TAK'
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns('.git', '__pycache__'))
        git = ['git', '-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@example.org',
               '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false']
        subprocess.run(['git', 'init', '-q', '-b', 'master', repo], check=True)
        subprocess.run(git + ['add', '.'], check=True)
        subprocess.run(git + ['commit', '-qm', 'test'], check=True)
        os.mkdir(console)
        with open(console + '/app.py', 'w') as f:
            f.write(app_text)
        # Only the throwaway console may be found, never one installed on this machine.
        with open(repo + '/install.sh') as f:
            text = f.read()
        head, tail = text.split('for d in /opt/infra-TAK', 1)
        with open(top + '/install.sh', 'w') as f:
            f.write(head + f'for d in "{console}"; do\n' + tail.split('; do\n', 1)[1])
        os.mkdir(top + '/bin')
        for name in ('systemd-run', 'systemctl'):
            with open(f'{top}/bin/{name}', 'w') as f:
                f.write('#!/bin/bash\nexit 0\n')
            os.chmod(f'{top}/bin/{name}', 0o755)
        r = subprocess.run(['bash', top + '/install.sh'], capture_output=True, text=True,
                           env=dict(os.environ, HOME=top, MODULE_REPO_URL=repo,
                                    PATH=top + '/bin' + os.pathsep + os.environ['PATH']))
        with open(console + '/app.py') as f:
            return r, sorted(os.listdir(console)), f.read()

    def test_new_console_is_left_alone(self):
        app = 'VERSION = "10.5.1-alpha"\n'
        r, files, text = self.install(app)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('10.5.1-alpha is too new', r.stderr)
        self.assertEqual((files, text), (['app.py'], app))

    def test_supported_console_gets_the_button(self):
        r, files, text = self.install(self.ESRI + self.BUTTON)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('migrate_authentik.py', files)
        self.assertIn('register_routes', text)
        self.assertIn('/authentik/migrate', text)


if __name__ == '__main__':
    unittest.main()
