# CLAUDE.md: InfraTAK-Module-MigrateAuthentik

Facts the code can't show. Features, install, changelog: README.md. Real-machine test: VERIFY.md.

## Framework
Work follows the TAK-Template-AgentWorkspace framework: its root CLAUDE.md plus
`templates/claude/CLAUDE.infra.md`. Run the template's secret-scan preflight and stage files by
name before every commit.

## Shape
- `migrate_authentik.py` is loaded into infra-TAK's console process; `scripts/*.sh` do the work
  and must keep running on their own, without the console.
- `install.sh` deploys whatever is on **`master`** (`reset --hard origin/master`), so a fix on
  `dev` reaches nobody until it is merged there.
- infra-TAK v10.2.12 and later has no place for the button (README, "Which infra-TAK versions").
  Its custom modules run without root, and this module needs root, so it can't become one.

## Tests
- `python3 -m unittest discover -s tests`. As root with PostgreSQL server programs, the script
  round-trip tests run too; otherwise they are skipped, so read the skip count.

## Versioning
- `MODULE_VERSION` in `migrate_authentik.py`, repeated at the top of README.md. Every change that
  ships bumps PATCH and adds a changelog entry. Tags are `v<MODULE_VERSION>`, on `master`.

## Never run without Jon asking
- `install.sh`, `uninstall.sh` or any script against a real server; anything that tags.
- Never commit a backup file (it holds every Authentik secret), real hostnames or addresses.
