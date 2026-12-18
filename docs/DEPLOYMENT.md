# Deployment

Configuration — env files, every variable, and the unit-only credentials:
[ENVIRONMENT.md](ENVIRONMENT.md).

## Systemd Service

A systemd unit file is provided at `deploy/watcher.service`.

### Installation

> **Install the Archiver service first** — see [§ Archiver Service](#archiver-service) below. Watcher no longer holds an Archiver SDK and will boot without one (#254), but `info.registry` is Archiver's stream on the broker, so until Archiver is producing, `watched_items` cannot reconcile and no registry state arrives.

> **Join the tailnet first, too** (#280). The broker in `WATCHER_BUS_REDIS_URL`
> is a MagicDNS name on the `cannobserv.org.github` tailnet, so a host that has
> not joined cannot resolve or reach it; the service still starts, and the
> startup PING logs the failure at ERROR (#287). This node's identity, its
> peers, the cold-boot race and the ACL rules:
> [reference/tailscale.md](reference/tailscale.md).

> **Set the host's memory posture too** (#307, #309). This VM has no swap and
> shares memory with agent sessions the OOM killer cannot pick, so the kernel
> reserve and the slice reservations are part of the install, not tuning done
> later: [HOST-MEMORY.md](HOST-MEMORY.md).

```bash
# Create system env directory
sudo mkdir -p /etc/watcher
# Add production secrets (at minimum DATABASE_URL)
echo 'DATABASE_URL=postgresql+asyncpg://watcher:watcher@localhost:5432/watcher' | sudo tee /etc/watcher/.env
sudo chmod 640 /etc/watcher/.env
sudo chown root:exedev /etc/watcher/.env

# IMPORTANT: /etc/watcher/.env must exist before starting the service. Without
# it, systemd refuses to start the unit (its EnvironmentFile= line is required).

# Copy (or symlink) the unit file
sudo cp deploy/watcher.service /etc/systemd/system/watcher.service

# Reload systemd, enable, and start
sudo systemctl daemon-reload
sudo systemctl enable watcher
sudo systemctl start watcher

# needrestart lists restarts, never performs them (#331): without it a libc6
# security update restarts watcher and PostgreSQL mid-apply. Takes effect at
# the next apt run; `sudo needrestart -m u -r l -b` prints "Disabling Ubuntu
# mode" once it is read, and restarts nothing. It does not reach maintainer
# scripts — postgresql-16's own upgrade still restarts its cluster. Measured on
# a scratch cluster (#338, 2026-09-30): requests ride through it — 5xx only
# while the cluster is down, none after, thanks to the checkout ping (#335) —
# but the worker stops and restarts (#340): *Managing the Service*.
sudo install -D -m 644 deploy/needrestart.conf.d/watcher.conf \
     /etc/needrestart/conf.d/watcher.conf

# Scope each third-party apt origin the patching knob follows (#382): catch-all
# at 100, the packages it was added for at 600. The first replaces the `nodejs`
# file NodeSource's setup script writes. Read the effect with `apt-cache policy`.
sudo install -m 644 deploy/apt-preferences.d/tailscale.pref deploy/apt-preferences.d/nodesource.pref \
     /etc/apt/preferences.d/
sudo rm -f /etc/apt/preferences.d/nodejs

# Tailscale moves only in a patch run (#382): its auto-update is off for the
# tailnet (admin console), and off on the node too.
sudo tailscale set --auto-update=false
```

### OS patching (#382)

Patched by the vendored `patching-hosts` skill, `posture scheduled`: a weekly
owner-approved run (#438), the apt timers masked. **What only this repo knows is in
`.skills/patching-hosts`**: the cadence, the window (Mon 01:00–03:00 UTC, the owner's Sun
17:00–19:00 Pacific in winter), the backup that stands in for a dump, the
`inflight` and `health` commands, the Tailscale hold. `tests/deploy/test_patching_knob.py`
pins each decision; change it there first. The run itself, every gate and
trap: the skill's `SKILL.md` → *The run*.

- **`inflight`** is `python -m src.ops.inflight --env-file /etc/watcher/.env`:
  the Procrastinate jobs in `doing`, read-only, as `exedev`, and stdout is the
  count alone. It must print `0` before each step and in the reboot chain.
- **`health`** is `/health`, `/ready`, and a `getent` of the backup's GCS host:
  a tailscaled start, the patch reboot's included, can lose public DNS while
  `/ready` stays green (#473; [reference/tailscale.md](reference/tailscale.md)
  → *DNS triage*).
- **A Dependabot runtime bump may ride a run** (#438, #435's precedent):
  merge it, then `bash scripts/co-pypi.sh uv sync --locked`, all before the
  reboot chain, whose restart is then the deploy. Before the reboot, run the
  unit's own start check by hand, `uv sync --locked --offline`: it must exit 0,
  or the boot's `ExecStartPre` refuses to start the service
  ([DEPENDENCIES.md](DEPENDENCIES.md) → *The start check*).
- **Never drive an apply or a reboot from a Shelley session** — use SSH or VS
  Code. `shelley.service` is `KillMode=process`: `reboot-chain.sh` would end
  the session running it (#399).
- **After any reboot**, re-read the setup-script containment: `/exe.dev/setup`
  `600 root:root`, `exe-setup.service` disabled. Delivery re-runs at every boot
  (CannObserv/provisioner#4); the knob's `setup-script:redelivered` exception
  records why that isn't a finding.
- **The image's nginx is pruned** (#440, the skill's `references/pruning.md`):
  masked 2026-11-17, then purged 2026-11-26 by way of the savepoint taken during
  the soak, with no `remove` stage. Both packages (`nginx`, `nginx-common`) are
  gone, with no `rc` residue, and so are `/etc/nginx`, `/var/log/nginx`,
  `/var/lib/nginx` and `/var/www`. The knob
  declares `purged:nginx`. Its date is a recheck, and the line stays while the
  image ships nginx.
  - **The mask stays** (`/etc/systemd/system/nginx.service` → `/dev/null`):
    a later install stays down until someone unmasks it.
  - **The stage logs and the savepoint** (config tarball, versions) are kept in
    `/var/backups/patching-hosts-prune-nginx`, root-only.
  - **Undo:** install the `versions` file's packages, restore `config.tar`,
    then `sudo systemctl unmask nginx` alone: it was never enabled or started.
    The archive may have dropped those versions; the list says what was there,
    not what can come back.
  - **The knob test:** past a `disabled:`/`removed:` date it passes the
    `soak-ended` finding; any other lapsed exception, `purged:` included,
    still fails it.

### The host's uv (#525)

`/usr/local/bin/uv` and `uvx`, from Astral's standalone installer as root
(receipt `/root/.config/uv/uv-receipt.json`). The unit runs it, and so do
`dev_server.sh` and `co-pypi.sh`; the interpreter is apt's, not uv's. The knob names
this repo its owner; the probe never reports a newer one. **An upgrade is one
change**, since CI pins it (#522). Steps 2–3 are untested; 4 was measured on copies (#525):

1. On a branch, move the five `version:` pins (`ci.yml` ×4, `audit.yml`).
2. `sudo mkdir /root/uv-rollback-<old>`, then `sudo cp -p` both binaries and the receipt into it.
3. `sudo /usr/local/bin/uv self update --dry-run <version>`, then for real.
4. **At once**, as exedev in the deploy checkout:
   `/usr/local/bin/uv sync --locked --offline` exits 0, else
   `bash scripts/co-pypi.sh uv sync --locked` and check again.
5. `scripts/pre-ship.sh` in the branch's worktree, merge, `wait-main`, pull.

- **No restart** [traced]: the installer swaps by rename, so the running uv keeps its file.
- **Cache buckets moved** (0.13.17, 0.14.0): a fresh venv or a lock change syncs
  through `co-pypi.sh`.
- **Rollback** [untested]: copy each back beside its target and `mv` it over (a
  `cp` onto a running binary fails), restore the receipt, revert the pins.
- **From 3 to the pull** the pin test fails on the host, and with it every other
  branch's pre-ship: ship nothing else.

### Managing the Service

```bash
# Restart after code changes. After a uv.lock change, sync first, through the
# token wrapper — the unit's offline start check fails on any file it would
# have to download (#358): source scripts/load-env.sh && bash scripts/co-pypi.sh uv sync --locked
sudo systemctl restart watcher

# After any PostgreSQL cluster restart (apt or manual) the embedded worker
# stops (#338) and the supervisor restarts it with backoff (#340): an ERROR
# "procrastinate worker stopped unexpectedly" or "… died" (one per attempt
# while the cluster is down), then "Starting worker on all queues". The stop
# waits for running jobs (aborting any left at 30s, #334) and an unregister
# (7s, 30s measured 2026-09-30), and /ready's "queue" stays true meanwhile —
# trust the journal. No "Starting worker" minutes after the cluster is back →
# restart watcher.
sudo journalctl -u watcher --since -10min | grep -E 'supervisor|Starting worker'
curl -s localhost:8000/ready   # {"status":"ready","db":true,"queue":true}

# A job a dead worker left in `doing` (SIGKILL, OOM, a restart above) is retried
# by the 5-minute sweep once its worker is 120s silent (#334): WARNING "stalled
# job retried"; ERROR "stalled job failed" carries its `reason` (attempts_cap,
# abort_requested); ERROR "… not recovered" repeats per sweep until its
# conflict clears.
sudo journalctl -u watcher --since -1h | grep 'stalled job'

# Check status
sudo systemctl status watcher

# Follow logs
sudo journalctl -u watcher -f

# Follow WARNING+ only (app records are JSON: timestamp/level/logger/message — #238).
# `-R` + `fromjson?` is load-bearing: the ExecStartPre start check writes
# plain-text lines on every start (#247, #358), and bare `jq` aborts on the
# first with a parse error — killing the follow and hiding every record after
# it. Non-JSON lines are tagged PLAIN rather than dropped, so a failed check
# still surfaces here.
# Needs jq (present on this VM at /bin/jq); the grep below is the no-jq fallback.
sudo journalctl -u watcher -f -o cat | jq -R 'fromjson? // {level: "PLAIN", message: .} | select(.level | IN("WARNING","ERROR","CRITICAL","PLAIN"))'
sudo journalctl -u watcher -f -o cat | grep -E '"level": "(WARNING|ERROR|CRITICAL)"|^error: '

# Reload after editing deploy/watcher.service
sudo systemctl daemon-reload && sudo systemctl restart watcher
```

Every line the **application** writes is JSON, uvicorn's included: the unit's
`ExecStart` passes `--log-config src/core/log_config.json`, which routes uvicorn's
own `uvicorn`/`uvicorn.access`/`uvicorn.error` loggers (`propagate=False`,
plain-text handlers by default) through the app's `build_json_formatter()` (#244),
and strips uvicorn's ANSI `color_message` duplicate from the payload (#246). Drop
the flag and the `jq` filter above silently skips the access/boot lines, which come
back as plain text. Same flag is baked into `scripts/dev_server.sh`.

The unit's `ExecStartPre` steps are the exception (#247): they run before the
project is importable, so their output is plain text by design — the start
check writes uv's `Resolved N packages …` / `Checked N packages …` on every start
and `error: Failed to download …` when it stops one (#358), and the
BUILD_ID stamp writes plain text on failure. Any pipeline that `json.loads` every `MESSAGE` must tolerate
them; reading journald's own fields (`_SYSTEMD_UNIT`, `SYSLOG_IDENTIFIER`,
`MESSAGE`) is unaffected. See
[CONVENTIONS.md](CONVENTIONS.md) → *`ExecStartPre` output is plain text*.

### Host memory posture

Split out to [HOST-MEMORY.md](HOST-MEMORY.md) — the #307 reservation, the
#309 slice drop-ins and dependency-chain table, the kernel reserve, why earlyoom
is declined (#323), and the pinned SocratiCode install.

## Database Migrations

Split out to [MIGRATIONS.md](MIGRATIONS.md) — the manual `alembic upgrade head`
step and the two-role grant model (#259). The applied one-time orderings and the
`information`-schema drop (#271) are in [MIGRATIONS-HISTORY.md](MIGRATIONS-HISTORY.md);
the autogenerate scratch-database rule is in [COMMANDS.md](COMMANDS.md).

## Archiver Service

The Archiver is a sibling service on its own VM (`co-registrar`, `archiver.service` on
port 8000 there, per archiver's own AGENTS.md) that owns the canonical InfoItem /
InfoSource / SourceRevision / RepSpec registry.

**Watcher makes no HTTP calls to it.** The SDK, its API key, and the lifespan pre-warm
were removed in #254 together with the last outbound call (`get_info_item` on WatchedItem
create); registry state now arrives as `info.registry` announcements, which Watcher
reconciles into `watched_items`. `watcher.service` therefore boots regardless of
Archiver's state — but with the broker down or the producer not running, the registry
simply never converges, and the log line to look for is the `info.registry` consumer
failing to start.

See the Archiver repo's `docs/DEPLOYMENT.md` for the full Archiver install on its
VM (key generation, env-var registration, systemd unit). After installing
`archiver.service` there, restart `watcher.service` here:

```bash
sudo systemctl restart watcher
```

## Archiver Sync

Every detected change enqueues a `pending_archiver_sync` row, and a full fetch
that renews the blob reference behind the latest revision upserts one (#293); the
`drain_pending_archiver_sync` periodic task
(`src/workers/source_revisions_drain.py`) publishes each as
`source_revision_observed` on `content.revisions`, on a fixed **1-minute**
cadence — a hardcoded Procrastinate `cron`, not an env var. Nothing is POSTed to
Archiver any more (#253); Archiver consumes the stream and decides what to
persist. A broker outage self-heals within a minute of Redis returning, and the
outbox holds the backlog meanwhile.

With `WATCHER_BUS_REDIS_URL` unset the drain skips loudly and rows accumulate
rather than draining — the same "no bus, no publish" posture as the watch-status
producer, and the reason an unset broker URL shows up as a growing backlog.

The drain runs on the embedded worker inside the single uvicorn process; there
is no separate unit to start or monitor.

**There is no scratch cache any more (#253).** Watcher used to write its own
copy of the extracted bytes, report *that* path as `content_cache_uri`, sweep it,
and PATCH null — three moving parts doing nothing Replicator's `blob_uri` does.
The copy, the sweeper, and the `WATCHER_CACHE_*` variables are gone; a stuck
outbox now shows up only as backlog rows, never as disk growth.

**A dead-lettered row is the one thing the backlog query can miss.** A row whose
payload cannot be built (a missing wire-required field) is stamped
`dead_lettered_at` and stops being selected — deliberately, so it cannot spin
forever. It will sit in the table indefinitely, so count it separately rather
than reading a flat backlog number as "the drain is fine".

To spot one:

```bash
source scripts/load-env.sh
# Backlog size, age of the oldest undrained row, and the last failure reason.
# psql needs a driverless URL — strip the SQLAlchemy "+asyncpg" dialect suffix.
psql "${DATABASE_URL/+asyncpg/}" -c \
  "SELECT count(*), min(created_at) AS oldest, max(attempts) AS max_attempts FROM pending_archiver_sync;"
psql "${DATABASE_URL/+asyncpg/}" -c \
  "SELECT id, attempts, last_error FROM pending_archiver_sync ORDER BY created_at LIMIT 5;"
# Rows that will never drain on their own — these need an operator, not patience.
psql "${DATABASE_URL/+asyncpg/}" -c \
  "SELECT id, dead_lettered_at, last_error FROM pending_archiver_sync
   WHERE dead_lettered_at IS NOT NULL ORDER BY dead_lettered_at DESC LIMIT 10;"
```

A non-empty backlog with an oldest row older than a few minutes means the drain
is failing, not merely busy — check `journalctl -u watcher -f` for
`drain attempt failed` and confirm Archiver is reachable.

## Watch events

`drain_pending_watch_events` publishes `pending_watch_events` to
`info.watch-events` every minute, on the same embedded worker (#369). Its
backlog and dead-letter queries, and the CannObserv/broker#93 grant it needs
before its first deploy: [WATCH-EVENTS.md](WATCH-EVENTS.md) → *Operating it*.

## BUILD_ID

The systemd unit automatically sets `BUILD_ID` to the current git short SHA before each start via `ExecStartPre`. This value is used for:

- Static asset cache-busting (`?v=<sha>` query params)
- Page footer version display
- `/health` endpoint `build` field

### Manual Override

To pin a specific build ID, set it in `.env`:

```bash
echo 'BUILD_ID=abc1234' >> .env
```

`.env` is loaded after `/etc/watcher/.env` and `/run/watcher/build-id` (both use the `-` prefix to be optional), so values in `.env` take precedence.

### Fallback

When `BUILD_ID` is not set (e.g., running locally without the systemd unit), the application defaults to `"dev"`.

## Disk GC

The 25 GB root is kept by the **cohort disk GC** (#385), Provisioner's canonical
GC and headroom sensor (CannObserv/provisioner#61), installed from the pinned
`co-image-base` layer by the vendored `maintaining-host-disk` skill. It replaced
`scripts/cleanup.sh` and `watcher-cleanup.timer` (#122), retired in the change
that enabled it; `tests/deploy/test_cleanup_retired.py` keeps them gone.

| What | Where |
|---|---|
| The GC, `VERSION`, `MANIFEST`, units, journald drop-in | `/usr/local/lib/cannobserv/disk-gc/`, `/usr/local/lib/systemd/` — the layer's, **never edited here**: a change goes to Provisioner through the operator |
| Config (tiers, lines, the SocratiCode pin) | `deploy/disk-gc.conf` → `/etc/cannobserv/disk-gc/disk-gc.conf` (root, 0644) |
| Check-in key | `/etc/cannobserv/disk-gc/checkin.key` (root, 0600): the `co-watcher` tenant's key, the backup's |
| Monitor | `co-watcher-disk-headroom` on co-status, tenant `co-watcher` |
| Install record | #385 |

`cannobserv-disk-gc.timer` prunes daily at 05:15 UTC plus up to 30 min, with no
catch-up at boot; `cannobserv-disk-headroom.timer` checks `/` every 10 minutes
and checks in, alerting at 85% and clearing at 80%. The tiers are the
template's, with docker and worktrees off. Two rules this host relies on:

- **The pinned SocratiCode tree survives.** `npx_spec_files` names this repo's
  `.claude/settings.json`, and the GC reads VS Code's machine setting too, so
  the `npx` tier keeps the tree `SOCRATICODE_SPEC` resolves to. The `npm-cache`
  tier wipes `~/.npm/_cacache` daily: an exact-version spec found in the `_npx`
  tree installs nothing, so only that tree has to survive ([HOST-MEMORY.md](HOST-MEMORY.md)).
- **The journal is capped at 512M** by the layer's `zz-cannobserv-journal.conf`.

Install the config after editing it, then read a report-only run (removes nothing):

```bash
sudo install -D -m 0644 -o root -g root deploy/disk-gc.conf /etc/cannobserv/disk-gc/disk-gc.conf
sudo /usr/bin/python3 -I /usr/local/lib/cannobserv/disk-gc/disk-gc gc
```

Reading its runs (with `sudo`: without it, `journalctl` prints `-- No entries --`):

```bash
systemctl list-timers 'cannobserv-disk-*'
sudo journalctl -u cannobserv-disk-gc.service --since -1d
sudo journalctl -u cannobserv-disk-headroom.service -p err --since -1d
```

A healthy sensor run logs `checked in ok (ok): HTTP 202`; an `ok:` line alone
is logged whether it checked in or not. Updating to a new `VERSION`, and
removing it: the skill.

**What the old script did that the GC doesn't**, dropped on purpose (#385):
`apt-get clean` (the image's `/etc/apt/apt.conf.d/docker-clean` deletes
`archives/*.deb` after every dpkg run and `apt update`; the guard pins it), the
14-day journal vacuum (the 512M cap replaces it) and the Playwright audit (no
cache on this host).

### Job history — not the GC

Procrastinate's finished jobs are pruned **in-process**, by the hourly
`prune_job_history` periodic task (`src/workers/retention.py`, #296 D7):
succeeded jobs after **7 days**; failed, cancelled and aborted after **30**.
Unfinished jobs are never touched, events cascade with their job, and
`watcher_app` already holds the `DELETE` it needs. Before #296 nothing pruned
them, and the two tables were 96 % of the database — 679 k jobs back to March.

A backlog that size is pruned once from a shell, not by the task's first run.
Every `delete_old_jobs` call sorts every event in the table (its age filter sits
outside the sort), and the task runs inside the service's worker, one job at a
time — so the first run over 679 k jobs would have been one long transaction
there. The script steps the horizon down a week at a time, from one step below
the oldest job, one statement per slice, with progress: each step repeats the
sort, but bounds the rows each transaction deletes. It deletes irreversibly, so
take a dump first:

```bash
source scripts/load-env.sh
WATCHER_ALLOW_PRODUCTION_DB=1 uv run python -m src.ops.prune_job_history --dry-run
WATCHER_ALLOW_PRODUCTION_DB=1 uv run python -m src.ops.prune_job_history
```

**If a backlog ever comes back** — a restore of the pre-prune safety dump, say —
prune it this way **before** the service starts. Procrastinate defers a missed
periodic tick up to ten minutes late at boot, so a start soon after :23 runs the
task at once: the #296 restart at 23:26 did exactly that, harmlessly, because
the backlog was already gone.

**The disk does not shrink.** Deleted rows free space for Postgres to reuse, not
back to the filesystem: the two tables' files keep their size until a
dump-and-restore (the #296 move does one) or a `VACUUM FULL`. A `pg_dump` is
compact either way — 1.7 MB after the prune.

## Database Backup Timer

`watcher-backup.timer` dumps the database to `gs://co-gcs-watcher-backup` nightly (03:17 UTC, `Persistent=true`) through `watcher-backup.service` — create-only, holding no database credential, run as its own dynamic user with no capabilities (#297), and checking in to a co-status dead-man monitor on every run (#296 D8/D9, #330). The role script, install, why its sandbox has this shape, and the restore runbook with its go/no-go gates: [RECOVERY.md](RECOVERY.md); the bucket, the three files and the monitor: [RECOVERY-PROVISIONING.md](RECOVERY-PROVISIONING.md). **Enable the timer only after a hand-started run has succeeded.**

## Cannobserv wheelhouse

**Retired by #358:** co-core comes from the co-pypi index, [DEPENDENCIES.md](DEPENDENCIES.md) → *The co-pypi index*.

## notifier-client

**Retired by #379:** Watcher holds no notifier client.
