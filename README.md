# InfraTAK-Module-MigrateAuthentik

Move the login system of your TAK server to another machine from a web page, without typing the migration commands
yourself.

## What it looks like

![Steps 1 and 2 of the wizard: a form for the new machine's address and SSH login, and buttons to check first, run the backup and download it](docs/images/migrate-wizard.png)

*The first two steps of the wizard. Made-up data; the addresses are examples.*

![The live log after a dry run: a list of checks marked OK, one marked WARN, and the line "Dry run passed with 1 warning(s). Nothing was changed."](docs/images/dry-run-log.png)

*What **Check first (dry run)** reports in the live log. Made-up data.*

**The words used here**

- **[infra-TAK](https://github.com/takwerx/infra-TAK)** is a toolkit that installs and manages a TAK server (the
  server behind the TAK family of team map apps) from a web page called the **console**.
- **Authentik** is the part of it that handles user accounts and logins.

**Is this for you?** Only if you run infra-TAK and want Authentik on a different machine, for example because the
current one is too small. If your logins work and stay where they are, you don't need it.

**Before you start, have ready:**

- `root` access to the infra-TAK console server, and a console version the button works on (see
  [Which infra-TAK versions](#which-infra-tak-versions))
- A second machine, reachable over SSH, for Authentik to move to, with at least 5 GiB free
- A private network or VPN between the two machines (see [Security notes](#security-notes))
- A time when it's fine for logins to stop for a while, and a tested way back: keep the old machine running until
  everyone can sign in

**In short:** [install the module](#install), open **Authentik → 🔁 Migrate** in the console, then follow
[the wizard](#using-the-wizard). Start with **Check first (dry run)**, which changes nothing.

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
| Check first (dry run, optional) | both machines, read-only | — |
| Back up Old Authentik Machine | wherever Authentik lives today — detected automatically (local console box, or the console's configured remote) | `authentik-backup.sh` |
| Copy + restore on New Authentik Machine | the new machine, over SSH with credentials you enter in the wizard | `authentik-restore.sh` |
| Point console + Caddy at New Authentik Machine | this console host | `authentik-repoint-caddy.sh` |
| Roll back (if needed) | this console host | `authentik-repoint-caddy.sh` (pointed back at the Old Authentik Machine) |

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

### Which infra-TAK versions

The Migrate button plugs into two places in the console's `app.py`. Newer infra-TAK versions
moved their pages into `templates/` and their modules into a registry, so those places are gone:
v10.2.12-alpha and later (checked up to v10.5.1-alpha) don't have them. On such a console
`install.sh` stops before it changes anything and says so. Updating the console past that point
also removes a button that was already installed.

The three scripts in `scripts/` don't depend on the console's pages. To migrate by hand on a
newer console, follow [VERIFY.md](VERIFY.md) on test machines first.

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
2. **Back Up Old Authentik Machine** — optionally click **Check first (dry
   run)**: it checks, without changing anything, that both machines answer
   (SSH for remote ones), that Docker and the compose plugin are there (on
   the New Authentik Machine a missing Docker is only a warning, since the
   restore installs it), which Authentik version the Old Authentik Machine
   pins and whether the New one already has Authentik, and that the backup
   folders exist, are writable and have room (at least 1 GiB, plus 4 GiB for
   Docker data on the New Authentik Machine). Results go to the live log as
   OK / WARN / FAIL. Then click **Run backup**. Nothing to fill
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
5. **Roll back** (only if something is wrong after step 4) — click **Roll
   back to Old Authentik Machine** in step 4. It runs the same
   `authentik-repoint-caddy.sh` against the address Authentik had before the
   repoint (`127.0.0.1` when it ran on this console, the usual case), puts
   the old machine's SSH settings back on the console's Authentik target
   (passwords aren't kept for this: re-enter one if the old machine uses
   password auth) and refreshes TAK Portal. The Old Authentik Machine must
   still be running, so roll back before you stop or decommission it. For
   an old machine on another host the private-network box applies, as for
   the repoint.
6. Finish the cutover manually: stop the Old Authentik Machine, verify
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

## Version

**Current version: 1.11.1** — shown in the wizard page header (`v1.11.1` next
to the title) and printed by `install.sh` after every sync. Bumped on every
change that ships to installed consoles; see [Changelog](#changelog).
`MODULE_VERSION` in `migrate_authentik.py` is the single source of truth —
`install.sh` and the self-update log both read it back out with `grep`
rather than tracking it separately.

## Tests

```bash
python3 -m unittest discover -s tests
```

Standard library only; covers the input checks above, the dry-run report
and the rollback command (Flask isn't needed). Run as root with PostgreSQL's
server programs installed, it also runs the real backup and restore scripts
between two throwaway databases, the repoint script, and the installer's
version check. [VERIFY.md](VERIFY.md) is the full test on two real machines.

## Files

- `migrate_authentik.py` — Flask routes + wizard page, registered into
  infra-TAK's `app.py` at startup.
- `scripts/authentik-backup.sh`, `authentik-restore.sh`,
  `authentik-repoint-caddy.sh` — the migration toolkit these routes wrap
  (also runnable standalone, same as in infra-TAK proper).
- `install.sh` — install/update entry point (see above).
- `uninstall.sh` — removes the module's console integration (see above).

## Changelog

Reconstructed from the git history for versions before 1.11.0. The module
was unversioned (1.0.0) until 1.1.0.

### 1.11.1
- `install.sh` checks that the console has the places the button plugs into
  before it copies anything, and stops with a clear message if not.
- If Caddy rejects the new Caddyfile, the repoint step now puts back
  `settings.json` too. Before, the console kept the new address and would
  have used it the next time it rebuilt the Caddyfile.
- Backups and their folder are readable only by the console's own user.
- The console is also found in `/opt/infratak`.
- Tests that run the real scripts; VERIFY.md.

### 1.11.0
- Dry run: **Check first (dry run)** in step 2 checks both machines (SSH,
  Docker and compose, Authentik version, existing install, backup folders and
  free space) and reports in the live log without changing anything.
- Rollback: **Roll back to Old Authentik Machine** in step 4 points the
  console + Caddy back at where Authentik ran before the repoint, through the
  same `authentik-repoint-caddy.sh`. The repoint step now records that
  address (without any password) so it can be undone.
- Changelog added to this README.

### 1.10.1
- Backup file names must match what `authentik-backup.sh` generates, in the
  expected folder; paths are shell-quoted in every command.
- SSH hosts, user names and ports are validated before `ssh`/`scp`.
- Repointing Caddy at another machine over Authentik's plain-HTTP port needs
  an explicit private-network opt-in; public addresses are refused.
- `authentik-restore.sh` installs Docker from Docker's package repository
  after checking the signing key; the API token is passed to `curl` through
  a 0600 config file.
- SSH keys are preferred over saved passwords; saved passwords are masked in
  logs.
- Unit tests for the input checks.

### 1.10.0
- After a repoint, TAK Portal's settings (AUTHENTIK_URL) are refreshed and
  the container restarted.

### 1.9.3
- Fix a JavaScript syntax error that broke every button on the wizard page.

### 1.9.2
- The New Authentik Machine's default SSH key is now
  `/root/.ssh/infra-tak-authentik-new`.

### 1.9.1
- Fix *Generate SSH key* for the Old Authentik Machine not saving the auth
  method.

### 1.9.0
- *Generate SSH key* / *Install SSH key* for both machines.

### 1.8.1
- Show/hide toggle and `autocomplete=new-password` on SSH password fields.

### 1.8.0
- Edit the Old Authentik Machine's SSH credentials directly in the wizard.

### 1.7.0
- SSH failures are diagnosed into a plain-language hint instead of raw
  error text.

### 1.6.1
- A blank password field no longer erases the saved SSH password.

### 1.6.0
- On repoint, the New Authentik Machine's SSH credentials are copied onto
  the console's Authentik deployment target.

### 1.5.0
- Full-width layout; module update and removal moved behind a settings
  gear; the step highlight stays until clicked.

### 1.4.0
- Ask before overwriting an existing `~/authentik` on the New Authentik
  Machine; make sure the `infratak` Docker network exists on restore.

### 1.3.0
- Fix self-update and uninstall being cut off by their own console restart.

### 1.2.0
- Scroll to the next wizard step when a step succeeds.

### 1.1.0
- Module versioning: `MODULE_VERSION` shown in the wizard header, by
  `install.sh` and in the self-update log.
