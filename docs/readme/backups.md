# PostgreSQL Backups and Point-in-Time Recovery

pgBackRest ships every WAL segment and scheduled backups of the PostgreSQL cluster to an
S3 bucket (Hetzner Object Storage), encrypted. Any moment inside the retention window can
be restored. The logical dump (`make backup`) stays as the portable copy; see
*Which tool when* below.

PostgreSQL runs under an init process (`init: true`). The async archiver outlives the
archive command, and as PID 1 the postmaster would read its failure during an S3 outage
as a crashed child and restart the cluster.

Backups are off by default. `BACKUP_ENABLED=false` makes the archive command a no-op and
starts no sidecar, and every deploy ends with `BACKUPS ARE OFF`.

## In an emergency

First stop anything that deploys. `make backup-restore` and `deploy.sh` take one lock, so neither
starts while the other runs. But a deploy that comes between a failed restore and its rerun, or
before you have checked the data, starts the app on that data and applies migrations to it:

```bash
gh run list --workflow prod_deploy.yml --status in_progress   # wait for it, or cancel it
gh workflow disable prod_deploy.yml
# ... and when the restore is over and checked:
gh workflow enable prod_deploy.yml
```

Then read *What a restore loses*, and pick the case:

| What happened | Do |
| --- | --- |
| One table or a few rows are wrong, the rest is fine | A restore costs every write since, so repair by hand if you can; a `make backup` dump gives back one table with `pg_restore --table`. The drill to a moment (`make backup-verify target="..."`) shows row counts, not the rows. Otherwise save what must survive and restore |
| A bad migration | *Restore after a bad migration* |
| The database is corrupted, the box still runs | *Restore on the same box* |
| The backup heartbeat is red and its log says `damaged pages` | *Damaged pages* |
| The box is gone | *Full loss: a replacement box* |
| A bucket key leaked | *A stolen bucket key* |

## What is backed up

| Item | Value |
| --- | --- |
| Data loss on a lost box (RPO) | about a minute while the bucket is reachable: `archive_timeout = 60` closes a quiet WAL segment every minute and the async archiver uploads it |
| Full backup | Sundays 22:00 UTC (03:00 Asia/Tashkent) |
| Differential backup | Monday to Saturday 22:00 UTC |
| Archive check | every hour at minute 17 |
| Expire | every day 00:00 UTC, on its own (*Why expire runs on its own*) |
| Retention | 14 days (`repo1-retention-full-type=time`, `repo1-retention-full=14`): every full backup needed to restore a moment of the last 14 days stays, with its differentials and WAL |
| Encryption | `aes-256-cbc`, passphrase `PGBACKREST_REPO1_CIPHER_PASS` |
| Bucket | Object Lock COMPLIANCE, default retention 9 days; lifecycle expires noncurrent versions after 10 days |
| Stanza | `main`, path `/pgbackrest` in the bucket |

The schedule is `infra/backup/crontab`, run by supercronic in the `backup` sidecar. The
sidecar runs the postgres image on the same data volume and the same unix socket
(`postgres-socket` volume), because pgBackRest reads the data directory.

Object Lock is the protection against a stolen key: a COMPLIANCE lock cannot be removed by
anyone, the account owner included, so while a version is locked a delete request only adds
a delete marker and the version stays readable and restorable. The lock lasts 9 days, longer
than the weekly full-backup interval, so the newest full backup and everything after it are
always locked; an older version whose lock has ended can be deleted for good by whoever holds
the key. Lifecycle removes noncurrent versions 10 days after they become noncurrent, which is
why the bucket does not grow without bound, and also the window for undoing a stolen key's
delete markers (*A stolen bucket key* below).

### What is not

- **Redis**: sessions, one-time tokens (password reset, email verification), rate limits, the
  cache and the tasks waiting in the queue. It survives a restart (`appendonly yes`), not a lost
  box: every user signs in again and queued tasks are gone. A task that must not be lost goes
  through the outbox, which is a PostgreSQL table.
- **Uploaded files** in the S3 bucket of `S3_BUCKET_NAME`. A database restored to an earlier
  moment can name a file deleted since. Turn versioning on for that bucket, with a lifecycle rule
  that keeps noncurrent versions at least 14 days, so a deleted file can come back too.
- **`.env` and `.env.backup`**: keep both in the password manager.

The passphrase is the one thing the bucket cannot give back. Keep a copy outside the server
(a password manager); without it every backup in the bucket is unreadable.

## Enabling backups on a box

1. Create the bucket in the Hetzner console with **Object Lock enabled**. Hetzner allows the
   lock only at creation, and versioning comes with it. S3 credentials reach every bucket of
   their Hetzner project: in a project of its own the backup key is isolated, in a shared one
   (next to the media bucket) the other keys can read the backups and add delete markers. The
   lock and the encryption hold either way, so a shared project is a valid choice.
2. Create an access key for that project.
3. Apply the lock default and the lifecycle rules, with the keys in the environment so they
   never touch a file:

   ```bash
   AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... make backup-bucket BUCKET=<bucket> REGION=<fsn1|nbg1|hel1>
   AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... scripts/ops/backup_bucket.sh show <bucket> <region>
   ```

   `show` prints versioning, the lock and the lifecycle; check all three. Wait 2 minutes
   after applying the rules before you write to the bucket: they can take that long to reach
   every node. Where aws-cli cannot read a lifecycle, `show` says so instead of crashing; look
   at the bucket in the Hetzner console then.
4. Create three Fettle heartbeats (or any monitor that takes a URL ping). `check_env.py`
   refuses an empty URL, since nothing else reports a backup that stopped:
   - backup: `period` 86400 s, `grace` 21600 s. A scheduled run pings `/start`, then the
     bare URL on success or `/fail` on failure, a backup with damaged pages included. A failed attempt is retried after 5, 10, 15
     and 15 minutes (`BACKUP_RETRY_PAUSES`), and the last retry starts within an hour of the
     start (`BACKUP_RETRY_WINDOW_SECONDS`): a short outage of the bucket pages nobody.
   - archive: `period` 3600 s, `grace` 1800 s. The hourly check pings the bare URL when
     archiving works and `/fail` otherwise.
   - expire: `period` 86400 s, `grace` 259200 s. It pings the bare URL only on success and
     never `/fail`: one bad night is no incident, and days of silence turn it late.
5. On the box, create `.env.backup` from the example, owned by `deploy` like `.env`:
   `sudo install -o deploy -g deploy -m 0600 .env.backup.example .env.backup`, and fill it:
   bucket, endpoint (no scheme, e.g. `nbg1.your-objectstorage.com`), region, the key pair,
   `PGBACKREST_REPO1_CIPHER_PASS` (`openssl rand -hex 32`) and the three heartbeat URLs. Values
   are written bare: no quotes, `$` or `#`; `check_env.py` refuses them. Compose loads this
   file into the postgres and backup containers only.
6. Save the passphrase and the box's `.env` in the password manager.
7. In `.env` set `BACKUP_ENABLED=true`. `BACKUP_ARCHIVE_QUEUE_MAX` (default `4GiB`) is the
   WAL the box holds while the bucket is unreachable: a whole number with a unit (`MiB`,
   `GiB`, `TiB`), at least `16MiB`. `check_env.py` refuses any other spelling, because
   pgBackRest would reject it at every archive call and nothing would bound the queue.
8. Deploy. `deploy.sh` runs `stanza-create` and `pgbackrest check`, asks PostgreSQL whether
   archiving works, then starts the sidecar. When one of them fails it stops before the migrations,
   with the app still serving. Take the first full backup right away:
   `make backup-now type=full`. Until there is one the archive heartbeat is red. Then check that the lock really
   lands on what pgBackRest writes; this must print `COMPLIANCE` and a date about 9 days ahead:

   ```bash
   docker run --rm -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_DEFAULT_REGION=<region> \
     -e AWS_REQUEST_CHECKSUM_CALCULATION=when_required -e AWS_RESPONSE_CHECKSUM_VALIDATION=when_required \
     amazon/aws-cli:2.38.1 --endpoint-url https://<region>.your-objectstorage.com s3api head-object \
     --bucket <bucket> --key pgbackrest/backup/main/backup.info \
     --query '[ObjectLockMode,ObjectLockRetainUntilDate]' --output text
   ```

`BACKUP_ENABLED` and every value in `.env.backup` are part of the postgres container's
environment, so changing either (steps 5 and 7 here, a rotated key, turning backups off) makes
the next deploy recreate the postgres container: the database restarts and the app sees a few
seconds of refused connections. Deploy such a change at a quiet hour.

While backups are off PostgreSQL throws its WAL away, so switching them on again leaves a hole
after the last backup. The hourly check finds it and takes a differential, and until that is done
a restore cannot pass the hole. Do not wait for it: `make backup-now type=diff` right after the
deploy.

`make backup-info` lists the backups and the WAL range in the repository.

A manual `make backup-now` does not ping the heartbeat, and a failure there pages nobody;
only the scheduled runs report. It makes one attempt, without the scheduled run's retries.

A deploy may run beside a backup or an expire. They hold the lock `stanza-create` needs, so the
deploy tries for 10 seconds, skips it, and `pgbackrest check`, which takes no lock, covers the
stanza. Only a deploy that recreates PostgreSQL or the sidecar (a changed `.env.backup`, postgres
image, configuration or resource profile) kills the backup running at that moment, and the
heartbeat goes red. Hold such a deploy from 22:00 UTC until the backup has finished: after a failure
it retries for up to an hour, and the last attempt may run past it.

## Alerts

| Heartbeat | Red means | Do |
| --- | --- | --- |
| archive | `pgbackrest check` failed: WAL is not reaching the bucket; or a segment was dropped from the queue, or skipped while backups were off, and a gap is open; or PostgreSQL still fails to archive a segment after 5 minutes of asking; or the repository holds no backup of this cluster, or a restore to latest cannot start from its newest backup, or follows another server | `make logs s=backup` and `make logs s=postgres`; test the bucket and keys with `make backup-info`; fix the cause, then `make backup-now type=diff` if the gap is still open, `type=full` if there is no backup. On `holds damaged pages` go to *Damaged pages*, on `a restore to latest` or `another server` to *A backup past a fork*, on `has not been able to archive` with `[045]` to *A lost timeline history* |
| backup | the last scheduled backup failed, did not start, holds damaged pages, or ran while PostgreSQL could not archive | `make logs s=backup`; on `damaged pages` go to *Damaged pages*, on `a restore to latest` or `another server` to *A backup past a fork*, on `has not been able to archive` with `[045]` to *A lost timeline history*; otherwise fix the cause, run `make backup-now type=full` |
| expire | no expire finished for days. Backups are safe; the repository only grows | `make logs s=backup`; run one between 06:00 and 20:00 UTC, not alongside a drill: `docker compose --env-file .env -f infra/docker-compose.yml --profile backup exec backup run-expire` |

The archive heartbeat also goes red when the async queue hit `archive-push-queue-max`
(`BACKUP_ARCHIVE_QUEUE_MAX`). pgBackRest then drops WAL instead of filling the disk, which
leaves a hole recovery cannot cross. The hourly check notices the drop in the pgBackRest
log, pings archive `/fail` and starts a differential backup that closes the gap, and
retries it every hour until one succeeds. When a scheduled backup is running at that moment,
the differential steps aside without paging the backup heartbeat. A backup closes only a gap
marked before it started, since a later hole can lie past its end; the next check closes that one.
When the newest backup holds damaged pages the check takes no differential, which would copy the
same pages and fail, and the heartbeat stays red until a clean full. The differential makes one
attempt, with no retries, and when the scheduled backup is waiting to retry, the differential
runs and reports to the backup heartbeat itself. The heartbeat turns green again after a backup
succeeds. Until then a restore reaches only the moment before the hole.

The causes seen most often: the bucket or endpoint is unreachable, a key was revoked, the
disk is full, or `.env.backup` lost a value after an edit.

## Damaged pages

pgBackRest checks the checksum of every page it copies. On a wrong one it warns, finishes the
backup and exits 0, and later refuses to restore the file. So `run-backup` reads the result, fails
the backup and turns the heartbeat red: the live database has a damaged file, usually from a
failing disk. Every new backup copies the damage until it is repaired, and the last clean backup
expires after 14 days.

1. Find the file. `make logs s=backup` shows
   `invalid page checksum found in file .../base/<database>/<number> at page <n>` for a page this
   backup copied. A differential that only refers to a damaged file of its full prints no such line,
   so ask for the list; the label is in the message of `run-backup`:

   ```bash
   docker compose --env-file .env -f infra/docker-compose.yml --profile backup run --rm --no-deps \
     backup pgbackrest --stanza=main --set=<label> info     # "error list: base/<database>/<number>"
   ```

2. Find what it is, in `make psql` (`<number>` without a suffix such as `.1`):
   `SELECT relname, relkind FROM pg_class WHERE oid = pg_filenode_relation(0, <number>);`
3. An index (`relkind` `i`) is rebuilt from its table: `REINDEX INDEX <name>;`. Go to step 6.
4. Anything else comes from the last clean backup. The WAL after it holds every later write, so
   nothing is lost. `make backup-verify` refuses the damaged backup and names the clean one:

   ```bash
   make backup-verify                                   # prints backup=<label>
   make backup-verify backup=<label>                    # the drill from the clean one
   make backup-restore backup=<label> CONFIRM=1
   ```

   With no clean backup left, `backup=<label of the damaged one>` restores it as it is: the server
   starts, and reading the damaged page fails as it does now. The drill and the restore end with a
   warning then.

   When a gap is open as well, no backup closes it, and the clean one stops at the hole. Compare what
   each way loses. A damaged backup taken after the hole keeps every later write, the damage
   included: take one with `make backup-now type=diff` (it reports a failure, and the backup is
   there), then `RESTORE_ACCEPT_GAP=1 make backup-restore backup=<its label> CONFIRM=1`.
5. Deploy to start the rest of the stack.
6. Check the disk (`dmesg`, `smartctl`, the provider's status page) before you trust the box again.
7. `make backup-now type=full` must finish without `damaged pages`.

## Why expire runs on its own

Hetzner Object Storage is slow at deletes and cuts a silent connection. Measured there: about
1 PUT and 1.3 deletes per second; a batch of 256 keys, one WAL directory, takes about 3 minutes;
the connection is cut at 60 s with `[FileReadError] unexpected eof` (rc=104) while the deletes
go on. One attempt clears 1 or 2 WAL directories. Inside `pgbackrest backup` that error fails a
backup that is fine, so `expire-auto=n` keeps expire out of it. A failed expire costs no backup:
`backup.info` changes first, and leftover WAL only keeps the repository larger.

`run-expire` starts at 00:00 UTC and tries again a minute after each failure, for up to 6 hours.
From 20:00 UTC it starts no new attempt, so the backup at 22:00 finds the lock free; a run stopped
by either limit is picked up by the next night. While it runs it holds the backup lock, so
`make backup-now` and the gap's differential step aside (rc=50), and a deploy cannot create the
stanza of a new `PGBACKREST_REPO1_PATH`: it stops with `stanza-create could not run`. To free the lock now,
stop the expire:
`docker compose --env-file .env -f infra/docker-compose.yml --profile backup restart backup`.
That is safe, the next run goes on from where it stopped.

## Monthly verification drill

```bash
make backup-verify
make backup-verify target="2026-10-30 14:03:00+00"
make backup-verify target="2026-10-30 14:03:00+00" timeline=2
make backup-verify backup=<label>
```

Start it between 06:00 and 20:00 UTC: an expire removes objects the repository check has
listed, which reads as damage. A drill that fails with an expire running says so; run it again
later.

The drill restores the newest backup (or the given moment) into a throwaway volume, starts
PostgreSQL in a throwaway container, prints the last replayed transaction and the largest
tables with their row counts, and removes the container and volume. It never touches the
live data volume and never archives. `VERIFY_MEMORY` and `VERIFY_CPUS` (default `1g` and `1`)
cap the container so the drill cannot starve the live server. Ctrl-C stops it and removes
both. The copy shares the disk with the live database, so the drill first compares the free space
with what it needs, the size of the data and a quarter more plus 4 GiB, and refuses when it is
short. It runs as well on any other box with this checkout, `.env` and `.env.backup`.
Run it on the live box once a month and after any change to the backup settings.

Read the table counts against what you know the database holds. Then judge the age check:
without `target` the drill fails when the last replayed transaction is older than two
hours (`VERIFY_MAX_REPLAY_AGE_SECONDS` overrides the limit, in seconds). The check applies
only without a target, since a drill to a past moment is old by design.

A failure with no replayed transaction at all means nothing committed after the newest
backup reached the repository. Right after a backup on a database nobody writes to (a box
before its first users, a drill straight after `make backup-now`) that is expected: commit
one transaction and close its WAL segment on the live server, then rerun the drill.

```sql
-- in `make psql` on the live box
select txid_current();
select pg_switch_wal();
```

`txid_current()` assigns a transaction id, so its commit writes a commit record with a
timestamp; `pg_switch_wal()` closes the segment so the archiver ships it at once instead of
after `archive_timeout`. If the database did have writes since the backup, treat it as the
WAL gap below.

A failure on age has two causes:

- A quiet database. No write for two hours leaves nothing newer to replay. Look at whether
  the database had writes in the window (the app's last activity, `pg_stat_database` counters
  on the live server). If it was idle, rerun with a larger limit:
  `VERIFY_MAX_REPLAY_AGE_SECONDS=86400 make backup-verify`.
- A real WAL gap or archiving that stopped. Writes happened, but the repository does not
  hold them. Check the archive heartbeat and `make backup-info` (the WAL range should end a
  minute or two ago), find why archiving stopped, and take a backup.

The drill also fails on what would stop a real restore:

- **The repository holds damaged objects** or **a backup that cannot be restored**: `pgbackrest
  verify` checks every object against its checksum first, and exits 0 either way, so the drill
  reads its report. Each object it names is damaged or missing: restore the versions from the
  bucket (*A stolen bucket key*), or take a full backup and let the bad one expire.
  On MinIO a backup expire removed reads as a missing manifest, with the warning `found in the
  repository but not in backup.info`; the drill does not count that one.
- **A gap is open on the live server**: the WAL has a hole no backup has closed. Run
  `make backup-now type=diff`, then the drill.
- **A hole in the WAL**: replay ended before the last segment the live server archived. Recovery
  stops at a missing segment with no error, on data that can still look recent. A segment under
  a delete marker can come back (*A stolen bucket key*); otherwise `make backup-now type=diff`
  closes it for the future, and the moments inside the hole are lost.
- **A target past a fork**: see *Restore on the same box*.
- **A backup with damaged pages**: see *Damaged pages*.
- **A backup past a fork** or **a lost timeline history**: see the sections of those names.

With no live server running (a replacement box) the two live checks are skipped, and the drill
says so.

Timings: `pgbackrest verify` reads about 3 objects per second (measured on Hetzner), so a
repository of a few thousand objects takes a quarter of an hour or more. Restoring takes about
2 minutes per GB and replaying a quiet day of WAL about 15 minutes (estimates, extrapolated from
small databases on Hetzner; a drill on your own data is the real number).

`make test-backup` runs the whole chain against a local MinIO: backup, rows written after it,
restore to the latest point and to an earlier moment, an expire under Object Lock, and each
failure above. CI runs it; it needs Docker and no secrets.

## What a restore loses

A restore goes back to a moment, for everything in the cluster. Before starting, know what that
costs:

- Every commit between the target and the moment the app stopped is gone, in every table, not
  only the damaged one. Save what must survive first, from the live server:
  `docker compose --env-file .env -f infra/docker-compose.yml exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --table=<table>' > <table>.sql`.
- Systems outside the database do not roll back. Payments taken, emails sent and calls made to
  third parties in that window stay done, and the restored data no longer knows about them.
  Reconcile them against the provider's records.
- The scheduler and the outbox wake up on the old data and may repeat what they had already done.
  Check before the rest of the stack starts.

## Restore on the same box

Use this for a bad migration, a deleted table or a corrupted database on a box that still
runs. Pick the moment just before the damage, in UTC:

```bash
make backup-restore target="2026-10-30 14:03:00+00" CONFIRM=1
```

Stop the deploys first (*In an emergency*). `make backup-restore` refuses without `CONFIRM=1`:
it replaces the live database. It first checks the repository, and while anything can still
refuse it stops nothing: the repository must answer and hold a backup, the target must be a real
moment between the oldest backup and now, and not lie past a fork, and the backup it starts from
must hold no damaged page (*Damaged pages*), be of this major version, named or not, and not lie
past a fork itself (*A backup past a fork*). Then it stops
app, worker, scheduler, the sidecar and postgres, restores over the data directory
(`--delta`, only the changed files), starts postgres, and waits until PostgreSQL leaves
recovery (bounded by `RESTORE_RECOVERY_TIMEOUT_SECONDS`, default 21600, six hours). Without
`target` it replays to the end of the archived WAL.

If the server stops during recovery, the target is past the end of the archived WAL and
the container would restart in a loop. The command fails, prints the log tail and the
command that stops the server; run it (or `make down`) and repeat with an earlier target.
`make backup-info` shows the WAL range.

Without `target` the same failure means that the backup it started from misses its WAL. A backup
taken while the archive heartbeat was red with `has not been able to archive` is one: the repository
holds WAL of another history under its segment names. Start from an older one, which
`make backup-info` lists: `make backup-restore backup=<label> CONFIRM=1`. What was written after
archiving stopped never reached the repository, so no restore brings it back.

Without `target`, two checks guard against a restore that stops short:

- An open gap marker refuses before anything stops: latest would end before the hole and older
  data would replace newer. Close it with `make backup-now type=diff` and start from that backup:
  drop an older `backup=<label>`, which would still stop at the hole.
- After recovery, replay must reach the newest segment the repository holds. If it ended before,
  the command fails with `a hole in the WAL`, and the server stays up on the data before the hole.
  A segment under a delete marker can come back (*A stolen bucket key*): then restore with
  the `timeline=N` the message names, because a plain rerun follows the branch this run created
  and does not see the hole again.

To take the data before a hole on purpose, set `RESTORE_ACCEPT_GAP=1`:
`RESTORE_ACCEPT_GAP=1 make backup-restore CONFIRM=1`.

A restore leaves a fork: the old timeline goes on past the target, but a later restore follows
the newest branch, which does not hold it. A target in that stretch would stop at the fork with
older data, so the drill and the restore refuse it and name the timeline. If that old history is
what you want, name it: `make backup-restore target="..." timeline=N CONFIRM=1`.

The app, worker, scheduler and sidecar stay stopped. Then:

1. Check the data: `make psql`, or a quick look through the app after the next step.
2. Run `infra/deploy/deploy.sh` (`make deploy-prod`, or rerun the CD workflow) to start the rest
   of the stack.
3. Take a full backup: `make backup-now type=full`. After a restore the cluster archives
   into the same stanza on a new timeline; the full backup anchors that timeline, and
   a restore to a moment after the restore needs it.

Run the drill with the same `target` first when time allows: it proves the moment is
recoverable without touching the live database.

## A backup past a fork

A restore opens a new timeline, and a later restore follows the newest one. The timeline's
`.history` file in the repository says where each earlier timeline was left. A backup that ended
past that point holds data the followed branch never had, and pgBackRest fails on it with
`[058]` once the services are stopped. Two things leave such a backup as the newest one: this
database was restored to an earlier moment and has no full backup since, or an old box still
writes into the repository (*Full loss*).

The drill and the restore refuse it before anything stops, and the archive check is red from the
next hour until a backup of the followed branch exists. The refusal names two ways on:

- `backup=<label>`: the newest clean backup of the followed branch, with all the WAL after it.
- `backup=<label> timeline=N`: the data of the timeline that was left.

pgBackRest does not choose the older backup itself, so the label has to be named. To turn the
check green, stop the old box if there is one, then `make backup-now type=full`.

`another server was restored from this repository` in the archive check means that this server is
the old box. If the other one replaced it, stop this one. To go on with this one instead:

1. Stop the other one.
2. If the check says that a gap is open, run `make backup-now type=diff`. It closes the gap, reports a
   failure because a restore to latest still follows the other server, and prints the restore command.
   An older backup would stop at the hole.
3. Run the `make backup-restore` command the check or that backup printed. A full backup alone does
   not help, because a restore would still follow the other server.
4. `make backup-now type=full`.

## A lost timeline history

`the repository lacks 0000000N.history` or `cannot read the timeline history`: PostgreSQL finds a
timeline by that file. Without it a restore to latest stops on an older timeline, and the server then
opens the lost number again. The repository already holds WAL segments under the same names and
refuses the new ones with `[045]`, so archiving fails for good.

1. Bring the file back. It lies under a delete marker, or under a newer version if it was overwritten:
   step 2 of *A stolen bucket key*, with
   `--prefix pgbackrest/archive/main/<version>-<number>/0000000N.history`. Then run the restore again.
2. Only if the file is gone, restore without it: `timeline=current` stays on the timeline of the
   backup it starts from, the newest one unless `backup=<label>` names another. What later timelines
   hold is left out, so look at `make backup-info` first.
3. If that restore ends with `opened timeline N, and the repository already holds other WAL`, set a
   new path in `.env.backup`, such as `PGBACKREST_REPO1_PATH=/pgbackrest-2`, before you deploy. The
   deploy creates the stanza there. Then `make backup-now type=full`. The old path keeps the old
   backups: to restore one, set it back.

While the server that opened the lost timeline still runs, nothing needs to be restored:
`make backup-now type=full` there gives a restore a backup that does not need the file.

`pgbackrest check` and a backup do not see this one: they look for a segment by its name and find the
old one. So the archive check and every backup also ask PostgreSQL whether archiving works. While it
fails they ask again for up to 5 minutes, which covers the end of an outage, then fail and name no
restore command. A deploy asks too, and stops before its migrations. Start no restore from such a
backup: it may need WAL of the other history. It leaves the gap marker, so once archiving works again
the hourly check takes another backup.

## Restore after a bad migration

A deploy runs `alembic upgrade head`, so restoring and deploying the same code applies the same
migration again.

1. Stop the deploys and read *What a restore loses*.
2. Pick the moment just before the migration from the deploy log, and run the drill to it.
3. `make backup-restore target="..." CONFIRM=1`, then check the data with `make psql`.
4. Revert the migration in `main`, and compare what that code applies with what the database
   holds. On your own machine, in an up-to-date checkout of `main` (`alembic heads` reads only the
   files; on the box it would read the image, which still holds the bad migration):

   ```bash
   alembic heads
   ```

   On the box, in `make psql`:

   ```sql
   SELECT version_num FROM alembic_version;
   ```

   When they match, the deploy migrates nothing. When they differ,
   `alembic history -r <version_num>:head` lists what the deploy will apply after `<version_num>`:
   the bad migration must not be there.
5. Enable the workflow, deploy, and take a full backup: `make backup-now type=full`.

## Full loss: a replacement box

Stop the deploys first (*In an emergency*): one that lands on the new box would start an empty
database.

Then make sure the old box cannot come back. Two boxes with one `.env.backup` write into one
repository, and a backup the old box takes after the restore is useless to the new one (*A backup
past a fork*). The new server ships the `.history` file of its timeline at its first start, before it
has a backup of its own, and from then on the archive check of the old box is red, that of the new
box turns red once the old one has backed up, and the drill and the restore refuse such a backup.

- The provider's console opens: power the old server off and delete it. Keep a snapshot if you
  want to look at its disk.
- It answers over SSH: `docker compose --env-file .env -f infra/docker-compose.yml --profile backup down`,
  and `BACKUP_ENABLED=false` in its `.env`.
- Neither works: create a new bucket key, delete the old one, and use the new one on the new box.

If it did come back, stop it and take `make backup-now type=full` on the new box. Until that is
done, restore with the `backup=<label>` the refusal names.

1. Provision the server (`make server-bootstrap`, `make server-provision`; see
   `infra/ansible/README.md`) and clone the repository.
2. Put `.env` and `.env.backup` from the password manager next to it, with
   `BACKUP_ENABLED=true`. The passphrase must be the original one.
3. Restore before the first deploy:

   ```bash
   make backup-restore CONFIRM=1
   ```

   It works on a fresh box: the restore runs the postgres service definition in a container
   of its own and needs neither a deployed stack nor a running sidecar. Add `target=...` to
   stop before a bad moment. Before the server starts, it writes the `stanza-ready` marker
   on the new volume (a restore from the stanza proves this cluster owns it), so the server
   archives from its first start, the new timeline's `.history` file included. Without that
   file in the repository a second loss would restore the old timeline to its end and drop
   everything this box wrote. A new volume has no gap marker, so a hole shows only after
   recovery, as `a hole in the WAL` (*Restore on the same box*).
4. Check the data with `make psql`.
5. Deploy. `stanza-create` finds the stanza of this very cluster and continues it on the new
   timeline.
6. `make backup-now type=full`.

`deploy.sh` fails on a box whose volume holds a cluster other than the one in the bucket's
stanza: a fresh empty volume against an existing bucket is exactly that, and it is the reason
to restore first. Do not delete the stanza to get past it. When the database already holds
migrations the message says not to restore over data you need: that is a move to a new major
version without its `stanza-upgrade`, or the bucket path of another project. A replacement box
first deployed with backups off has migrations and no data: restore there.

## A new major version of PostgreSQL

A major version keeps its data in a directory of its own (`/var/lib/postgresql/<major>/main`) and
cannot read the old one, so the data moves through a dump. The deploy refuses to start the new
version on an empty directory while the volume holds another cluster. The app is down from step 3
to step 8: practise on a copy first and time it.

The change itself is a pull request with the new major in every place
`tests/unit/test_postgres_image_pins.py` checks. Disable the deploy workflow before you merge it
(*In an emergency*). With `BACKUP_ENABLED=false` skip every `make backup-now`, the marker in step 5
and step 7. On the box, in the checkout, still at the old version:

1. Define the compose command with the box's profile, and, with backups on, take a backup:

   ```bash
   dc() { docker compose --env-file .env -f infra/docker-compose.yml \
     -f "infra/resources/$(python3 scripts/ops/check_env.py --get RESOURCE_PROFILE)/compose.yml" --profile backup "$@"; }
   make backup-now type=full
   ```

2. Check the free disk: `df -h /var/lib/docker .` must have room for a second copy of the database
   and for the dump.
3. Stop what writes, then dump and stop the old server. The dump of the database holds no roles, so
   they get a file of their own; it carries password hashes:

   ```bash
   dc stop app worker scheduler backup
   make backup
   (umask 077; dc exec -T postgres sh -c 'pg_dumpall --roles-only -U "$POSTGRES_USER"' > backups/roles.part) \
     && mv backups/roles.part backups/roles.sql
   ls -l backups            # both files, neither of them empty
   dc stop postgres
   ```

4. Move the checkout to the merged commit and build the new image:

   ```bash
   git fetch origin && git checkout <commit>
   make backup-image
   ```

5. With backups on, remove the marker that lets the server archive, or the new cluster cannot finish
   its first start. WAL is skipped until the next deploy, so mark the hole:

   ```bash
   dc run --rm --no-deps -T -u postgres postgres sh -c \
     'cd /var/lib/postgresql/pgbackrest/state && rm -f stanza-ready && touch gap-open'
   ```

   Start the new cluster. From here to the end of step 6 do not deploy: the new directory is no
   longer empty, so the deploy would not refuse, and the app would serve an empty database.

   ```bash
   dc up -d --no-deps --wait postgres
   ```

6. Load the roles, then the dump. `role "<POSTGRES_USER>" already exists` is expected:

   ```bash
   dc exec -T postgres sh -c 'psql -X -q -U "$POSTGRES_USER" -d postgres' < backups/roles.sql
   make restore f=backups/<file>.dump
   ```

   In `make psql` compare the row counts of the main tables with what you expect, and run `ANALYZE;`.
7. With backups on, tell the repository about the new cluster:

   ```bash
   dc exec -T -u postgres postgres pgbackrest --stanza=main stanza-upgrade
   ```

8. Deploy (`make deploy-prod`, or enable the workflow and rerun it). With backups on, then
   `make backup-now type=full`; until that backup is done the archive heartbeat is red.
9. After a week without trouble remove `backups/roles.sql` and the old cluster. Its files belong to
   `postgres`, the directory above them to root:

   ```bash
   dc exec -T -u postgres postgres find /var/lib/postgresql/<old major>/main -mindepth 1 -delete
   dc exec -T postgres rmdir /var/lib/postgresql/<old major>/main /var/lib/postgresql/<old major>
   ```

To go back before step 7: `dc stop postgres`, check out the old commit, deploy it, and, with backups
on, take a full backup. The old cluster is untouched; what was written to the new one stays there.

To restore a moment from before the upgrade, from the backups of the old version, use the old
version; the new one refuses them. Check out the old commit, and

```bash
make backup-restore target="..." backup=<label from make backup-info> CONFIRM=1
dc exec -T -u postgres postgres pgbackrest --stanza=main stanza-upgrade
```

then deploy that commit and take a full backup. Without a `target` the restore replays to the end of
the old cluster's WAL.

## A stolen bucket key

A key that leaked can read the backups (they stay encrypted unless the passphrase leaked as
well), add delete markers that hide locked versions, and delete for good the versions whose
lock has ended. Act in this order:

1. Rotate the key first: create a new access key in the Hetzner project, delete the leaked
   one, put the new pair into `.env.backup` and deploy (the database restarts, see *Enabling
   backups on a box*). Until then anything you repair the old key can undo.
2. Bring the hidden objects back. A delete marker on a versioned bucket hides the versions
   under it; deleting the marker by its version id makes the newest version current again.
   With the new key in the environment, in the same `aws-cli` container
   `scripts/ops/backup_bucket.sh` runs:

   ```bash
   REGION=<fsn1|nbg1|hel1> BUCKET=<bucket>
   s3api() {
     docker run --rm -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_DEFAULT_REGION="$REGION" \
       -e AWS_REQUEST_CHECKSUM_CALCULATION=when_required -e AWS_RESPONSE_CHECKSUM_VALIDATION=when_required \
       amazon/aws-cli:2.38.1 --endpoint-url "https://$REGION.your-objectstorage.com" s3api "$@" </dev/null
   }
   export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
   s3api list-object-versions --bucket "$BUCKET" --prefix pgbackrest/ \
     --query 'DeleteMarkers[?IsLatest] | [].[Key, VersionId]' --output text > markers.txt
   while read -r key version; do
     [ "$key" = None ] && continue
     s3api delete-object --bucket "$BUCKET" --key "$key" --version-id "$version"
   done < markers.txt
   ```

   `--prefix` is the repository path without its leading slash (`PGBACKREST_REPO1_PATH` when
   `.env.backup` overrides it). Do this within 10 days of the markers being added: lifecycle
   expires a version 10 days after it became noncurrent, and the hidden versions are gone for
   good after that. An object the key overwrote instead of deleting has a new locked version on
   top; copy the previous version back over it (`s3api copy-object --bucket "$BUCKET"
   --key <key> --copy-source "$BUCKET/<key>?versionId=<id>"`).
3. `make backup-info` must list the backups and a WAL range ending a minute or two ago. Run
   the drill (`make backup-verify`) and take a full backup (`make backup-now type=full`).

If the passphrase leaked too, every backup in the bucket is readable by whoever holds the
old key's copies. pgBackRest cannot re-encrypt a repository: start a new one with a new
passphrase and a new path (*A new database against an existing bucket*) and take a full
backup there.

## A new database against an existing bucket

A genuinely new database (another project, or a deliberate start from zero) must not share
a stanza with the old one: pgBackRest would refuse it, and forcing it would orphan the old
history. Give it a new repository path deliberately: `PGBACKREST_REPO1_PATH=/pgbackrest-<name>`
in that box's `.env.backup` (pgBackRest reads it over `repo1-path` in
`infra/backup/pgbackrest.conf`), or use a new bucket.

## Which tool when

| Need | Use |
| --- | --- |
| Lost box, corrupted cluster, bad migration, any moment in the last 14 days | pgBackRest: `make backup-restore` |
| Copy one database to a laptop or another server | logical dump: `make backup` / `make restore f=...` |
| Move to a new PostgreSQL major version | logical dump, with the steps of *A new major version of PostgreSQL* |
| A dump taken before a risky manual change, kept beside the work | `make backup` |

`make backup` is a snapshot at one instant of one database. It cannot replay to a moment and
lives on the same box unless copied off.

## Targets

| Command | Does |
| --- | --- |
| `make backup-bucket BUCKET=... REGION=...` | applies Object Lock default and lifecycle to the bucket |
| `make backup-info` | lists backups and the WAL range |
| `make backup-now type=full\|diff` | takes a backup now, reports to no heartbeat |
| `make backup-verify [target="..."] [timeline=N] [backup=LABEL]` | restore drill in a throwaway container |
| `make backup-restore [target="..."] [timeline=N] [backup=LABEL] CONFIRM=1` | restores the live database |
| `make test-backup` | end-to-end check against a local MinIO |

The targets build the postgres image on the box first (`make backup-image`) and start
containers of their own: `backup-info` and `backup-now` run the sidecar's service definition,
`backup-restore` the postgres service, `backup-verify` a plain `docker run` on a throwaway
volume. So they work before the first deploy.
