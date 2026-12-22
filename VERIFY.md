# Verify a full migration on two test machines

Do this before trusting the module with a real server. It takes about two hours, most of it
waiting. **Status: not run yet on real machines.** Fill in the results table at the end.

What the automated tests already cover (`python3 -m unittest discover -s tests`, as root): the
real backup and restore scripts move a made-up PostgreSQL 16 database without losing a row, refuse
a changed backup, and the repoint script moves the console and Caddy together or not at all. They
don't start Authentik, use SSH, or open the wizard. That is what this page is for.

## 1. Two machines

| | OLD | NEW |
|---|---|---|
| Runs | infra-TAK console, Caddy, Authentik | nothing (fresh system) |
| System | Ubuntu 22.04 or Rocky 9 | the same |
| Size | 4 CPU, 8 GB memory, 50 GB disk | 2 CPU, 4 GB memory, 40 GB disk |

- Put both on one private network. The repoint step refuses public addresses on purpose.
- Use a test domain, never the real one. Use made-up users, never real people.
- Take a snapshot of both machines before you start, so you can repeat the test.

## 2. Fill OLD with something to check

- [ ] Deploy Caddy, then Authentik, from the infra-TAK console.
- [ ] In Authentik make the group `verify-group`, and the users `verify-1` and `verify-2` in it.
- [ ] Set a password for `verify-1` and sign in once with it.
- [ ] Upload any picture as the brand logo (this checks that media files move).
- [ ] Write down the counts:

```bash
cd ~/authentik && docker compose exec -T postgresql psql -U authentik -d authentik -tAc \
 "select (select count(*) from authentik_core_user), (select count(*) from authentik_core_group), (select count(*) from authentik_core_application)"
```

## 3. Migrate

**If the console has the 🔁 Migrate button**, use the wizard in the order it shows, with
**Check first (dry run)** before the backup.

**If `install.sh` said the console is too new**, run the scripts by hand from a clone of this repo:

```bash
# on OLD
sudo bash scripts/authentik-backup.sh /root
sudo scp /root/authentik-backup-*.tar.gz root@NEW_PRIVATE_IP:/root/
# on NEW
sudo bash scripts/authentik-restore.sh /root/authentik-backup-*.tar.gz
# on OLD (the console machine)
sudo bash scripts/authentik-repoint-caddy.sh NEW_PRIVATE_IP --allow-plain-http
```

- [ ] The backup ends with "Backup complete", and `ls -l` shows the file as `-rw-------`.
- [ ] The restore says "checksum verified", "Database restored" and "API is up".
- [ ] The repoint says "Caddyfile validates" and "Caddy reloaded".

## 4. Check NEW

- [ ] The count command from step 2, run on NEW, gives the same three numbers.
- [ ] Stop Authentik on OLD: `cd ~/authentik && docker compose stop`.
- [ ] Sign in to Authentik through the normal web address as `verify-1`, with the old password.
- [ ] The logo is there.
- [ ] In the console, open Authentik and press **Update config**. It finishes without errors.
- [ ] Press **Update config** again, then check the address survived:
      `grep 9090 /etc/caddy/Caddyfile` still shows NEW's address.
- [ ] If TAK Server is installed: an ATAK or port 8446 sign-in works.
- [ ] Restart both machines. Sign-in still works.

## 5. Check the way back

- [ ] Start Authentik on OLD: `cd ~/authentik && docker compose start`.
- [ ] Press **Roll back to Old Authentik Machine**, or by hand:
      `sudo bash scripts/authentik-repoint-caddy.sh 127.0.0.1`.
- [ ] Sign-in works again with Authentik stopped on NEW.

## 6. Try to break it

- [ ] Run the restore on NEW a second time without `--force`. It refuses.
- [ ] Give the repoint step a public address. It refuses and changes nothing.
- [ ] Block port 9090 from OLD to NEW. The probe says there is no response.

## Results

| Date | Module | infra-TAK | Authentik | System | Way | Result | Notes |
|---|---|---|---|---|---|---|---|
| | | | | | wizard / by hand | | |

When it is done, delete both machines and the backup file: it holds every Authentik secret.
