# InfraTAK-Module-MigrateAuthentik

**Current version: 1.10.1** — shown in the wizard page header (`v1.10.1` next
to the title) and printed by `install.sh` after every sync. Bumped on every
change that ships to installed consoles; no separate CHANGELOG, the commit
log is the changelog. `MODULE_VERSION` in `migrate_authentik.py` is the
single source of truth — `install.sh` and the self-update log both read it
back out with `grep` rather than tracking it separately.

Adds a **"🔁 Migrate"** button to the Authentik page of an
[infra-TAK](https://github.com/jpat-12/infra-TAK) console. It moves an
Authentik deployment to a different machine — backup, copy, restore,
cutover — from the console UI instead of SSHing in and running scripts by
hand, and can pull its own updates into a running console with one click.

Under the hood this wraps the same toolkit as infra-TAK's
`scripts/authentik-migrate/` (backup / restore / repoint-caddy) — nothing
here reinvents the migration itself, it just gives it a face and wires it
into the console process.

## What it does

| Wizard step | Runs on | Script |
|---|---|---|
| Back up Old Authentik Machine | wherever Authentik lives today — detected automatically (local console box, or the console's configured remote) | `authentik-backup.sh` |
| Copy + restore on New Authentik Machine | the new machine, over SSH with credentials you enter in the wizard | `authentik-restore.sh` |
| Point console + Caddy at New Authentik Machine | this console host | `authentik-repoint-caddy.sh` |

**Old Authentik Machine** = wherever Authentik runs today (nothing to
configure — the module reads it from infra-TAK's existing deployment
settings). **New Authentik Machine** = the destination you're migrating
Authentik to; you enter its SSH details in step 1 of the wizard.

Live output from each step streams into a log panel in the browser, the same
way infra-TAK streams deploy logs elsewhere in the console.

**Not automated (do these manually, same as the plain-script workflow):**
stopping the old machine before cutover, DNS/firewall changes, "Update
Config & Reconnect" on the Authentik page after repointing, and
decommissioning the old box. See infra-TAK's
`scripts/authentik-migrate/README.md` for the full manual walkthrough this
module is built on.

## Install

On the infra-TAK console host, as root:

```bash
git clone https://github.com/jpat-12/InfraTAK-Module-MigrateAuthentik.git
cd InfraTAK-Module-MigrateAuthentik
sudo bash install.sh
```

This:
1. Copies itself to a canonical checkout at `~/.infra-tak-modules/migrate-authentik`
   (so the in-console update button always knows where to `git pull` from).
2. Copies `migrate_authentik.py` and `scripts/authentik-migrate/*.sh` into the
   detected infra-TAK install directory.
3. Patches `app.py` (idempotently — safe to re-run) to register the module's
   routes at startup and add the "🔁 Migrate" button next to "Update config"
   on the Authentik page, following the same `register_routes(app,
   login_required, load_settings, save_settings)` convention infra-TAK
   already uses for `esri.py`.
4. Restarts `takwerx-console` so the button shows up immediately.

## Updating

From the Authentik page, click **🔁 Migrate → Download changes & apply** at
the bottom of the wizard. That does exactly what running `install.sh --sync`
by hand would do: `git pull` the module's checkout, re-sync the files into
the console, re-patch `app.py` if needed, and restart the console service.
The page will go blank for a few seconds while the console restarts, then
reload itself.

To update from the command line instead:

```bash
sudo bash ~/.infra-tak-modules/migrate-authentik/install.sh
```

## Uninstall

From the wizard page (`/authentik/migrate`), scroll to **Remove module** and
click **Uninstall module**. It removes the button and this module's routes
from `app.py`, deletes `migrate_authentik.py` from the console, and restarts
`takwerx-console` — same as running `uninstall.sh` by hand:

```bash
sudo bash ~/.infra-tak-modules/migrate-authentik/uninstall.sh
```

Uninstalling does **not** touch `scripts/authentik-migrate/*.sh` (that's
infra-TAK's own migration toolkit, not owned by this module) and does not
undo anything a migration you already ran did — it only removes the
console integration. Safe to run even if the module isn't installed.

## Using the wizard

1. **New Authentik Machine** — enter the destination box's host/IP and SSH
   credentials (key or password), then **Test SSH**. This is the machine
   you're moving Authentik *to*.
2. **Back Up Old Authentik Machine** — click **Run backup**. Nothing to fill
   in; it auto-detects wherever Authentik runs today. No downtime; it's a
   live `pg_dump`. Avoid making admin changes in Authentik between this step
   and cutover.
3. **Restore on New Authentik Machine** — copies the tarball + installs
   Docker if needed, restores the database before Authentik ever starts
   against it, brings the stack up. Uses the New Authentik Machine from
   step 1. The log panel reports the candidate IPs it detected for itself.
4. **Point Console + Caddy at New Authentik Machine** — enter the IP from
   step 3 (or `127.0.0.1` if the New Authentik Machine IS this console) and
   click **Point console + Caddy now**. This updates `.config/settings.json`'s
   `authentik_deployment` and rewrites the Caddy upstream. For another
   machine, see *Caddy → Authentik transport* below: tick the private-network
   box, or the step refuses to run.
5. Finish the cutover manually: stop the Old Authentik Machine, verify
   DNS/firewall, run **Update Config & Reconnect** on the Authentik page,
   verify logins, then decommission the old box.

## Security notes

**Caddy → Authentik transport.** infra-TAK's Caddyfile proxies Authentik on
its plain-HTTP port (9090). When Authentik moves to another machine, logins
and session cookies cross the network between the console and that machine
unencrypted. So the repoint step (and `authentik-repoint-caddy.sh`):

- refuses a **public** address outright;
- for a **private** address (RFC 1918, CGNAT/VPN ranges such as Tailscale's
  100.64.0.0/10) runs only with an explicit opt-in: the *private network*
  box in step 4, or `--allow-plain-http` on the command line. Give it only
  when the path between the two machines is a network you trust (same
  LAN/VLAN, or a VPN such as WireGuard, ZeroTier or Tailscale);
- needs nothing for local mode (`127.0.0.1`).

An HTTPS upstream (Authentik's 9443 with certificate verification) would
have to come from infra-TAK's own Caddyfile generator, since the console
rewrites the Caddyfile from its settings; this module doesn't change that.

**SSH.** Prefer SSH keys. *Generate SSH key* → *Install SSH key* uses the
password once; when the key then works, the wizard switches that machine to
key auth and stops keeping the password. Choosing key auth always discards
a saved password. Passwords go to `sshpass` through the environment, never
the command line, and saved passwords are masked in the wizard's logs.
Hosts and user names are validated before they're used in `ssh`/`scp`.

**Backup file names.** The backup step only accepts the file name
`authentik-backup.sh` generates (`authentik-backup-YYYYMMDD-HHMMSS.tar.gz`)
in the expected folder; anything else stops the migration. Names are also
shell-quoted in every command.

**Restore script.** Docker is installed from Docker's package repository:
on Debian/Ubuntu its signing key is checked against Docker's published
fingerprint before it's trusted; on the RHEL family `dnf` checks package
signatures. Nothing is piped from `curl` into a shell. The Authentik API
token reaches `curl` through a 0600 config file, not the command line.

## Tests

```bash
python3 -m unittest discover -s tests
```

Standard library only; covers the input checks above (Flask isn't needed).

## Files

- `migrate_authentik.py` — Flask routes + wizard page, registered into
  infra-TAK's `app.py` at startup.
- `scripts/authentik-backup.sh`, `authentik-restore.sh`,
  `authentik-repoint-caddy.sh` — the migration toolkit these routes wrap
  (also runnable standalone, same as in infra-TAK proper).
- `install.sh` — install/update entry point (see above).
- `uninstall.sh` — removes the module's console integration (see above).
