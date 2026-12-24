# Dependency sources

The runtime dependencies that resolve from somewhere other than PyPI: co-core and co-core-aio from the private co-pypi index. How each is fetched, authenticated, pinned and upgraded. Plus certifi, the one transitive floored by constraint, and the advisory fixes whose floor is the lock. Deployment itself is [DEPLOYMENT.md](DEPLOYMENT.md).

## The co-pypi index

**co-core from co-pypi (#358).** `co-core` + `co-core-aio` (the shared cannabis-observer substrate) resolve from the private Artifact Registry index `https://us-west1-python.pkg.dev/co-gcs/co-pypi/simple/` (`[[tool.uv.index]] name = "co-pypi"`), the rules being cannobserv's RELEASING.md → *Path C*. Each holds quietly, so `tests/test_dependency_index.py` pins each one:
- **The URL is the org registry's byte for byte**, trailing slash included: Dependabot matches it by string.
- **`explicit = true`, plus a `[tool.uv.sources]` entry per name.** co-core never comes from PyPI, where the names are unclaimed, and nothing else comes from co-pypi.
- **Every co-core package is declared directly.** uv binds a source to a direct dependency only.
- **`uv.lock` holds each file's sha256, and `uv sync` refuses a file that misses it.** That retired #393's `find-links` wheelhouse, its digest table and both scripts: a `find-links` path locks no hash. Before the table went, its four 0.37.0 rows were proven equal to the index's (#358).

`gs://co-gcs-pypi` stays as cannobserv's mirror, and nothing here reads it. Since cannobserv v0.41.0 every release publishes to the index, and the publish fails unless the index lists each file under its local sha256.

**Auth: a token, per command.** The index takes the username `oauth2accesstoken` and an access token as the password, which uv reads from `UV_INDEX_CO_PYPI_USERNAME` / `UV_INDEX_CO_PYPI_PASSWORD`. **Never put either in an env file.**
- **On the host,** which has no gcloud, `bash scripts/co-pypi.sh uv <command>` runs `scripts/co_pypi_token.py` under `uv run --project <checkout> --frozen --only-group co-pypi`: `pyproject.toml`'s `co-pypi` group, from public PyPI, so it needs no token. It mints the token from the `co-pypi-reader` key (`roles/artifactregistry.reader`) at `CO_PYPI_KEY`, else `[tool.co-pypi] key` in `pyproject.toml` (unset here), else `/etc/watcher/co-pypi-reader.json`, then `exec`s the one `uv` command with the pair in its environment alone.
  - It wraps nothing but `uv`, and never prints the token.
  - Both `uv`s start from an allowlisted environment, so nothing a loaded env file carries (PATs, `DATABASE_URL`) reaches them; the env files need not be loaded.
  - It is the **co-pypi set**, version 5 (#507, #546): installed by `deploying-releases`' `install.sh --co-pypi` with the wheel fetcher (`scripts/co_pypi_wheels.py`) and the closure diff (`scripts/co_pypi_closure_diff.py`), never edited here. **After every skills bump, run `bash skills-vendor/gregoryfoster-skills/skills/deploying-releases/scripts/install.sh --co-pypi --check`:** it must read `current` and name no test. On `drift`, plain `install.sh --co-pypi` upgrades the scripts; `--replace` is only for a file that isn't the set's. Pinned by `tests/test_co_pypi*.py`, at `tests/` root, which no install overwrites: delete one that `--check` calls an older copy, then install again (#516, #546). The mint test needs google-auth, a `google-cloud-storage` transitive, else skips.
- **In CI,** each WIF auth step sets `token_format: access_token`, and only the `uv sync` step gets the pair, from the masked `steps.auth.outputs.access_token` (`tests/ci/test_co_pypi_ci.py`).
- **Needs it:** every `uv lock`, even `--upgrade-package` of a PyPI package (measured: 401 on co-pypi, warm cache or cold), and a `uv sync` that has to download. Every recipe below that locks or syncs runs through the wrapper. **Doesn't:** `uv sync --locked --offline` (the start check), `uv audit --frozen`, a `uv run` whose venv already matches the lock.

**Upgrade (#408, #414):**
1. Edit both `==` pins (`co-core`, `co-core-aio[bus]`) in `pyproject.toml`.
2. `bash scripts/co-pypi.sh uv lock`. The pin is exact, so `--upgrade-package` alone moves nothing.
3. `bash scripts/co-pypi.sh uv sync`.

On the host, after the merge, run `bash scripts/co-pypi.sh uv sync --locked`, then restart; a bump with a migration runs `uv run alembic upgrade head` between the two. Currently pinned: **v0.59.0** (#541), taken for cannobserv#914: more file types resolve from the URL's extension when the header is missing or ambiguous. Earlier pins, what each carried and what its wheel diff found: [DEPENDENCIES-HISTORY.md](DEPENDENCIES-HISTORY.md).

**The 0.54.2 → 0.59.0 diff** (0.54.3–0.54.13, 0.55.0–0.59.0), wheel-to-wheel over the import closure (`scripts/co_pypi_closure_diff.py`, roots `src`, `scripts`, `tests`). Both installed trees match their wheels' `RECORD` hashes.
- `extract/media_type.py`: `AMBIGUOUS_MEDIA_TYPES` gains `application/force-download` and `application/x-download`. The extension map gains `.doc`, `.docx`, `.ppt`, `.pptx`, `.zip`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.tif` and `.tiff`. `.xls` stays out on purpose (servers send its type for CSV). What a check then does: [CONTENT-PIPELINE.md](CONTENT-PIPELINE.md) → *Extraction outcomes*.
- `changes.py`: `ContentProcessCommand` gains `extra_inputs`, so **every `content.process` frame now ends `"extra_inputs":[]`**. That and the resolved type are the frame's only changes: a `.docx` served as `application/octet-stream` went out ending `"media_type":"application/octet-stream"}` and now ends `"media_type":"application/vnd.openxmlformats-officedocument.wordprocessingml.document","extra_inputs":[]}`. The Emit's `processor` widens to `audio_features` and `align`; `extract` takes no extra input. `ProcessingFailedEvent` gains an optional `processor_version`, which watcher doesn't store, and the reason list gains `attempts_exhausted` (#535). No model watcher uses loses a field or gains a required one.
- `changes.py` now imports five new `pure/align` modules, which load neither numpy nor soundfile.
- `extract/errors.py`, `extract/extraction_defaults.py`: the `raw_bytes` algorithm; watcher loads both and calls neither. `envelope.py`, `streams.py`: the media pair only. Docstrings only: `extract/__init__.py`, `base.py`, `canonical.py`, `config.py`. Both package `__init__`s move only in `__version__`.
- Everything else in the closure is byte-identical, all of `co_core_aio/bus.py` included. The Breaking entries (0.55.0–0.59.0) are align, observation types, PDF text and extraction, none of which watcher runs. The `uv.lock` diff moves co-core and co-core-aio alone.

**Deploy order:** Processor first, live on 0.59.0 since 2026-12-24 (CannObserv/processor#245); an older one ignores `extra_inputs` and reads the new types as HTML. **The `bus` extra still caps `redis<8`** (*Dependabot PRs*).

**Every bump is diffed wheel-to-wheel** over the import closure (`scripts/co_pypi_closure_diff.py --diff --root src --root scripts --root tests`): the modules watcher names miss what those load, and a floor spanning several MINORs is not covered by any one release's notes. **`--diff` prints co-core's private source, and this repo is public:** read that report locally, and post one made without `--diff`. The current pin's diff lives above; on the next bump it moves to that version's history entry. The download goes through the wrapper.

`co-core` carries no extra: the `extract` parsers left with local extraction (#350). The content-acquisition pipeline (fetch → extract → fingerprint) is co-core's, run by Replicator and the processor; watcher no longer fetches at all (#241 step 5) — `src/core/fetch.py` is gone; the `watcher/0.1.0` User-Agent now lives in `src/core/fetch_commands.py` beside its only consumer and rides out on every `content.fetch` command's headers to preserve fingerprint byte-continuity, unless the item's announced policy replaces it (#457).

**The start check (#358).** The unit's `ExecStart` is `uv run uvicorn …`, and `uv run` syncs first. A sync that has to download from co-pypi fails, because the unit holds no token. So one fail-closed `ExecStartPre` runs before it: `uv sync --locked --offline`. Each line measured under `unshare -n`, so a boot ahead of the network can't trip it:
- **A matching venv** prints `Checked N packages` and exits 0.
- **A `pyproject.toml` edit, a comment included,** rebuilds the project offline and exits 0. uv keys the project's own install on that file, which is why this is not `--check`: that exited 1 on every start after the #358 merge until a manual sync.
- **An extraneous package** is removed; it's exact, unlike `uv run`. **A locked file missing from the venv** is reinstalled from uv's cache against the lock's sha256.
- **A locked file in neither** exits 1: ``error: Failed to download `co-core-aio==0.37.0` ``, cause *Network connectivity is disabled*. **A `pyproject.toml` the lock no longer matches** exits 1 too, as a resolution failure.
- **The fix is the deploy's sync** through the wrapper.
- **`scripts/dev_server.sh` runs the same command first (#401),** and refuses with the fix named. Its dry run reports `LOCK_CHECK=run`.

**Trap:** a co-core installed by `uv pip install <file>` records a `file://` source, which the index lock doesn't take; the fix is the same sync. A venv `uv sync` built from the old wheelhouse does match: #358 measured the live one.

**Accepted limits:**
- **The check runs only where it's wired in,** the unit and the dev server. A hand-run `uv run` in the deploy checkout still syncs the service's venv. Since #358 it can't download co-core without the wrapper, so it fails rather than installing something unchecked.
- **The token reaches whatever the wrapped `uv` spawns:** the build backend for the editable project (and `git`, should a git source come back), though nothing outside the wrapper's allowlist does (#507). CI's `uv sync` step is the same. The bound is `co-pypi-reader`'s read-only role and the token's hour.
- **Dependabot's version lookup asks PyPI before the index,** where the co-core names are unclaimed. Who registers them is CannObserv/replicator#169's open decision. Both names are ignored, so the updater never looks them up, and uv's resolution (`explicit`, a source per name) never asks PyPI. Dropping an ignore brings the limit back: a `uv` PR that moves co-core, or takes its `source` off the index URL, is a stop.
- **Rollback:** reverting #358 restores `find-links` and `scripts/sync_wheelhouse.py`; run it to refill `.wheelhouse/` before a restart. The deploy checkout's copy was deleted 2026-11-06, after part 1's first restart.

## notifier-client

**Retired by #379.** The notifier SDK, Watcher's one git-tag source (#284), went with the client that used it; Watcher holds no git source now. `tests/test_dependency_sources.py` still fails one that is not HTTPS or not pinned by `tag`, and any workflow that rewrites a git URL (`insteadOf`), should one come back.

## certifi floor

**certifi (#391).** httpx and requests trust certifi's bundle **instead of** the OS store, so an OS-level distrust (apt, exe.dev's remediation) never reaches the GCS calls (backup, restore) or the operator probe. certifi is transitive — under httpx and `google-cloud-storage` → requests — and nothing imports it, so its floor is `[tool.uv] constraint-dependencies = ["certifi>=2026.10.19"]`, not a dependency line; it resolves from PyPI. 2026.10.19 drops **emSign ECC Root CA - G3**, the root the leaked eMudhra intermediates chain to (GHSA-6q48-6c7w-9gw2); it deliberately keeps emSign G1, C1 and C3, so check for G3, not for "no emSign". `tests/test_dependency_certifi_floor.py` fails if the constraint is dropped or admits an older release, if the installed certifi is below it, or if its bundle still carries G3. **Raise the floor** the same way for a future distrust: bump the constraint and the test's `_FLOOR`, `bash scripts/co-pypi.sh uv lock`, then `… uv sync`, then `sudo systemctl restart watcher` — the running process keeps the bundle it loaded until it restarts; `watcher-backup.service` and a restore are fresh processes and pick it up on their own. The alternative, `truststore` (defer to the OS store), touches every client construction site including co-core's and the GCS client's, and was not taken.

## Advisory floors

**Lock-only advisory fixes (#392).** A runtime advisory fixed by moving the lock alone (`uv lock --upgrade-package <pkg>`) keeps its floor in `uv.lock`, not in `pyproject.toml`: no declared bound moves, and `tests/test_dependency_advisory_floors.py` fails if the *installed* release of any row drops below the one that fixed its advisories. It never asks OSV — `bash scripts/audit_lock.sh` does that (`uv audit --frozen`, runtime and dev apart), and needs the network. **Fix the next one** the same way: `bash scripts/co-pypi.sh uv lock --upgrade-package <pkg>` (one package per commit, so a bisect lands on it), add its row, `… uv sync`, then `sudo systemctl restart watcher` after the merge. A transitive that needs a floor no lock bump can hold takes a constraint, as certifi does above. **Ordering trap:** anyio ≥ 4.15 deprecates an alias starlette < 1.7 imports in `TestClient`, and the suite's `error::DeprecationWarning` filter makes that a collection error — move starlette first.

**The dev group too (#400).** The host's patch run audits the whole lock (`uv audit --frozen`, both groups: #382's `pending.language`), and the service venv is synced with `dev`, so a dev advisory is fixed the same way and gets a row. A dev package's upgrade may need a specifier to stay in its major: #400 ran `-P 'soupsieve>=2.9.0,<3'`, since bare `-P soupsieve` took 3.x (soupsieve left the lock with beautifulsoup4 in #377). The specifier binds that one run, never the lock. **Removing** a dependency needs no extra host step: the unit's `uv run` is an inexact sync and never uninstalls, but its start step is an exact offline sync (#358), so it removes a dropped package.

**Finding the next one (#397).** `.github/workflows/audit.yml` runs `scripts/audit_lock.sh` weekly, on a push or PR to `main` that touches `uv.lock`, `pyproject.toml` or the audit itself, and on `workflow_dispatch`. It is **report-only**: the job is always green, and a finding is a warning annotation (`uv.lock runtime advisories` / `uv.lock dev advisories`) plus the run's job summary. An `… audit did not run` warning means OSV or uv failed, never a clean lock. No allowlist yet: the first advisory accepted rather than fixed adds one, each ID with a reason and a review-by date (uv's `--ignore <ID>`). Pinned by `tests/scripts/test_audit_lock.py` and `tests/ci/test_audit_workflow.py`.

## Dependabot PRs (#283)

`.github/dependabot.yml` runs two weekly updaters; `tests/ci/test_dependabot.py`
pins both, because a broken config goes quiet rather than red.
- **`github-actions`:** one PR per action. Every `uses:` is `@<sha> # vX.Y.Z`
  (#360); the same test fails any other form.
- **`uv` (#358):** one PR per runtime package and one `dev-tools` PR for the dev
  group, `increase-if-necessary` (a bump past a cap rewrites the cap). It reads
  co-core from the co-pypi index over OIDC: cannobserv's org registry admits
  this repository, and `pyproject.toml`'s URL equals the registry's byte for
  byte. **Every `==` runtime pin is ignored by name** (co-core and co-core-aio
  today): they move when Processor coordinates a contract change (#408, #414),
  and the test derives the list. The open-PR limit outlasts the runtime
  packages not ignored plus the group, derived the same way.

**A Dependabot run reads its own credential context.** Its `GITHUB_TOKEN` is
read-only and only *Dependabot* secrets reach it, so every `ci.yml` job (all four
use WIF) depends on `vars.GCP_WIF_PROVIDER` resolving and on GitHub issuing the
OIDC token there. Both held on the first batch (#354–#357, 2026-10-09: every
job green, WIF auth and wheelhouse sync included, actor `dependabot[bot]`). On a red PR read the **Authenticate to Google Cloud** step
first, and match its error. *"must specify exactly one of
workload_identity_provider or credentials_json"* — the variable did not reach the
run. *"did not inject $ACTIONS_ID_TOKEN_REQUEST_TOKEN"* — no OIDC token was
granted. Past both, a token-exchange failure — the `github-ci` provider's
attribute condition or the SA binding ([COMMANDS.md](COMMANDS.md) → *CI*). None is the bump's fault.

**How one lands — by merge-commit PR, like everything else (#445, #500).** Dependabot opens
the PR; the `main` ruleset merges it on GitHub once `lint`, `test`, `integration` and
`migrations` pass on its head. The branch needn't be up to date with `main` (#513), so
`main`'s push run on the merge commit is the first test of the tree that lands, and the
host pulls only what that run proved:

```bash
# Read the action's release notes, not just the diff: a major bump can change inputs.
gh pr checks <N> --watch --required            # the four required checks, green on the head
gh pr merge <N> --merge                        # refused while a check is red or the PR conflicts
bash skills/shipping-work/scripts/pr-merge.sh wait-main "$(gh pr view <N> --json mergeCommit -q .mergeCommit.oid)"
git fetch -q origin && git merge --ff-only <sha>  # wait-main's `green <sha>`; on the host, in the main checkout: the deploy
```

Anything but `green` pulls nothing (`pr-merge.sh --help` names each exit); a red
push run is a revert PR, the operator's call. A conflict (`DIRTY`) is Dependabot's: it
rebases unasked, unless someone edited the PR (*A security PR*, below).

**CI checks the lock (#518), so `uv` PRs needn't land one at a time.** Every CI
sync is `--locked`, which refuses a lock stale against `pyproject.toml`, and `lint`
runs `uv pip check`, which refuses one whose packages conflict (measured: no `uv
sync` or `uv lock --check` form reads that). Two `uv` PRs that merge cleanly into a
bad lock turn `main`'s push run red, so `wait-main` pulls nothing: a re-lock or
revert PR.

`--watch` starts once `gh pr checks <N>` lists the head's runs: they register
seconds after a push, and a watch begun earlier can report too soon (cosmetic;
`gh pr merge` refuses regardless).

Never GitHub's *Update branch* on a Dependabot PR nobody edited: it adds a commit
that isn't Dependabot's, and Dependabot then stops rebasing that PR.

**A rebase request can go unanswered** (6 of 20 in the first `uv` batch, #416).
Post `@dependabot rebase` for a conflict Dependabot hasn't rebased; if the PR
hasn't moved about 6 minutes later, with no Dependabot reply and no *Dependabot
Updates* job running, post it again: only a push onto current `main` answers it.
A reply is an answer (it refuses a PR someone edited): read it, don't re-post. A
single-package PR gets re-posts until one takes; a **group** PR unanswered twice gets `@dependabot recreate`
instead: it rebuilds the PR from `main` (#442: the same diff, in 2 minutes) and
drops any manual edit, so only on a PR nobody edited.

The PR's title already takes the repo's form (`chore: bump …`, the
`commit-message` prefix). **Restart**
(`sudo systemctl restart watcher`) only when the pull brought something outside
`.github/` (`git diff --name-only HEAD@{1} HEAD`); an action bump alone never does.

**A `uv` bump also needs the host's venv to match before any restart.** The
unit's start step is `uv sync --locked --offline`, fail-closed (*The start
check*): a locked file that's in neither the venv nor uv's cache stops the next
start, a crash restart included. So each landing syncs, and the batch restarts
once:

```bash
gh pr diff <N> | grep -E '^[-+].*co[-_]core'   # before the merge: must print nothing
# …the merge and the pull above, then:
source scripts/load-env.sh && bash scripts/co-pypi.sh uv sync --locked
bash scripts/pre-ship.sh                       # tests/test_dependency_index.py: co-core still on the index
# After the batch's last landing:
sudo systemctl restart watcher                 # then /health reports the SHA, and NRestarts=0
```

- **co-core moving is a stop.** The ignore keeps the bot off it; without one,
  its version lookup asks PyPI first, where the names are unclaimed (*Accepted
  limits*).
- **A cap-crossing PR** rewrites the `pyproject.toml` specifier. It's a major:
  read its changelog against the code, as #294's caps intend.
- **redis majors are ignored (#441), and co-core-aio holds them anyway:**
  0.59.0's `bus` extra still requires `redis<8,>=5` (measured, #541), so no
  redis 8 bump resolves. The operator tied taking 8 to CannObserv/broker#85,
  the broker's next Redis (2026-11-17), so the `uv` block ignores redis majors
  only. 7.x minors and patches still flow. Remove the entry from
  `.github/dependabot.yml` and from `NARROWED_IGNORES` in
  `tests/ci/test_dependabot.py` once broker#85 settles **and** a co-core-aio
  release lifts `<8`. Then re-measure docs/BUS-CONNECTION-POLICY.md (redis-py 7.4.1).
- **A security PR** (its body lists the advisory) is a lock-only fix: add its
  `_FLOORS` row (*Advisory floors*) as a commit pushed to its branch before the
  merge (CI re-runs on it; Dependabot then won't rebase that PR, so merge it
  next, or bring it up to date with `gh pr update-branch <N> --rebase`: plain
  *Update branch* leaves a "Merge branch 'main'" commit in `main`'s history), or
  as a follow-up PR.
- **A batch shares `uv.lock`**, as do the hand-made co-core re-locks (#408,
  #414): a landing can leave the next PR conflicting, which Dependabot rebases unasked.
  `audit.yml` runs on each one (report-only).
- **Between landings main is ahead of live,** which the synced venv covers: a
  crash restart starts the landed lock.

**Is the `uv` updater running?** A failed run never shows as a red PR. Read the
job log (Actions → *Dependabot Updates*) for `registered gcp OIDC credentials
for python index`, `All versions of co-core ignored, no update allowed`, and,
once it re-locks for a bump, `authenticating request with OIDC token (host:
us-west1-python.pkg.dev)` and a `200`. A run with nothing to bump re-locks
nothing, so it may log neither of the last two. Symptoms: cannobserv
DEPENDABOT.md → step 4.

**`context-cadence.yml` is generated** (`install-cadence.sh`, vendored in
`skills-vendor/`), and Dependabot bumps its `actions/checkout` with `ci.yml`'s.
Take the bump: a re-run of the generator keeps an installed SHA pin
(gregoryfoster/skills#373; `--check` says `checkout pin: kept`). Since #445 it
renders the `pr` workflow (`.skills/merge_mode`): each run opens or updates one
PR from `context/weekly-measurement`. `GITHUB_TOKEN` pushes it, so GitHub holds its
CI for approval; the `start-checks` job (`actions: write` alone) approves the held runs (#539),
even when `measure` goes red after its row is on the PR (#549). A green one doesn't prove the
checks started (it also passes when no held run appears within a minute), so read the PR's own
checks. If one still waits (say, a cancelled run or a refused approval), approve it by hand, or
close and reopen the PR. A run not on `main` fails before
measuring (gregoryfoster/skills#683). A PR merged mid-run is in `main`'s history (merge
commits, #500), so the run restarts the branch at its row; one closed unmerged mid-run fails
the run: dispatch a fresh one (`gh workflow run context-cadence.yml`), never *Re-run jobs*.
