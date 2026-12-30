# Content Pipeline

How a WatchedItem becomes bytes, a fingerprint, and a SourceRevision — and what
Watcher owns on each side of that path. Two boundaries meet here: Replicator
does the fetching, Archiver holds the registry, and Watcher issues commands to
one while projecting rows from the other. AGENTS.md carries the one-line
summaries and points here for the mechanics. The revisions half — the outbox,
the drain and the #293 renewal — is [CONTENT-REVISIONS.md](CONTENT-REVISIONS.md).

Two normative contracts live in the **Replicator** repo. Link, never copy:

- [`content-fetch-issuer-contract.md`](https://github.com/CannObserv/replicator/blob/main/docs/contracts/content-fetch-issuer-contract.md)
  — the eight MUSTs: per-occasion `command_id`, persist-before-publish, correlate
  on `command_id` only, idempotent upsert, no fingerprint dedupe, handle
  `fetch_failed` + keep a reaper, copy blob bytes before expiry, handle
  `not_modified` before sending a validator. `blob_uri` is `file://` on
  Replicator's host under the default backend and `gs://co-gcs-blobs/…` under
  the object-store backend production runs (replicator#7) — branch on the
  scheme, parse nothing below it.
- [`replicator-boundaries.md`](https://github.com/CannObserv/replicator/blob/main/docs/contracts/replicator-boundaries.md)
  — what belongs on which side of the fetch boundary.

## Phase 4 (#241) — Watcher is the issuer, not the fetcher

**Done.** Watcher **is** the `content.fetch` issuer and `content.blobs` consumer;
it makes no origin request of its own on any scheduled path. Cut over
2026-08-06; `WATCHER_FETCH_MODE` and the inline-fetch branch were deleted in
step 5 (soak record + retirement notes: the design doc's cutover section).
Design: [`docs/plans/2026-08-06-phase-4-content-fetch-producer-design.md`](plans/2026-08-06-phase-4-content-fetch-producer-design.md).

What that leaves in the code:

- **The `fetch_commands` table** — outbox + pending map + inbox, keyed
  `command_id` ([`src/core/fetch_commands.py`](../src/core/fetch_commands.py)).
- **The issue path** — the whole of `check_watched_item` now: fresh ULID per
  occasion, persist-before-publish plus an every-minute sweep, pinned watcher
  User-Agent, `info_source_id`, one-open-command gate, the announced fetch-header
  policy (#457, below).
- **The `content.blobs` consumer** —
  [`src/workers/fetch_facts.py`](../src/workers/fetch_facts.py), consumer group
  `watcher.blobs` with a single member — derived by `group_name`, never
  hand-written (#285) — started in the lifespan when `WATCHER_BUS_REDIS_URL` is
  set **and** `WATCHER_BUS_ENABLED=1` (#262: a URL is configuration, not
  permission). Correlates on `command_id` only, never dedupes
  on fingerprint, branches `terminal` first on `fetch_failed`.
- **The apply tasks** — `apply_fetch_blob` / `apply_fetch_failure` /
  `apply_fetch_not_modified` in
  [`src/workers/fetch_commands.py`](../src/workers/fetch_commands.py):
  status-guarded against duplicates, supersession-guarded against out-of-order
  facts. The blob apply hands the check to the processor (#326, below); the
  derived leg closes it through the shared `_record_check_success` /
  `record_check_failure` in that same module.
- **The reaper** — `reap_fetch_commands`, every 5 minutes, keyed on signal age
  `coalesce(fact_at, published_at)`. A stale row holding a blob fact gets its
  apply **re-deferred**; anything else is expired and re-issued with `intent_id`
  lineage. Knobs: `WATCHER_FETCH_COMMAND_TIMEOUT_SECONDS`,
  `WATCHER_FETCH_MAX_REISSUES` (shared with the apply path — it caps a lineage,
  not a sweep); hitting the cap sets ERROR health and lifts the gate.

### An unreadable blob is capped, not retried forever (#275)

Watcher never opens a raw blob (#350); the processor does, and answers
`input_unreadable` when the blob is gone or its download fails the checksum (a
refused grant is transient there: no fact, so `processing_timeout`). That
re-fetches in full (#361) under a fresh `command_id`, **capped** at
`WATCHER_FETCH_MAX_REISSUES` across both legs' re-issue counts. The cap is
load-bearing: a re-issue publishes immediately, so the scheduling gate never
sees it, and an uncapped loop runs at Replicator's round-trip, each turn a real
origin request. At the cap the check ends `FAILED`,
`failure_reason="blob_unreadable"` (the remedy is the blob store, not the
origin), `CHECK_FETCH_FAILED`, ERROR health, one `watch_error` fact (reminders are
Archiver's, #376), and the gate lifts. `clear_validators` fires (#362).
Watcher reads no blob at all since #379: the change diff, the last reader of
the processor's stored canonical text, went with the notification renderer.

### `not_modified` is a success, not a failure (#249)

A 304 rides `FetchFailedEvent` with `reason="not_modified"`, `terminal=True`,
`status_code=304` — co-core's registry calls it "the one token on this event that
is **not** a failure", and rejected a dedicated `content_unchanged` event because
the event's real meaning is *"this command will not produce a blob"*. There is no
new dispatch arm; the consumer branches `terminal` first, then the reason.

Watcher's handling, top to bottom:

| Piece | Behaviour |
|---|---|
| Row status | `FetchCommandStatus.NOT_MODIFIED` — its own member, so a 304 is not confusable with `SUCCEEDED` ("a blob went through the pipeline") in any status-keyed query. No migration: `status` is a plain `String(20)`. |
| `failure_reason` | Stays NULL. At steady state this token outnumbers every real failure combined, so journalling it as one would destroy `failure_reason` as a signal. |
| Fingerprint | Nothing written. There is no item-level fingerprint to reuse (Watcher's extracted-text identity lives on `ChangeRevision`), and `fetch_commands.content_fingerprint` is Replicator's *raw-bytes* identity for an occasion that produced bytes. The item keeps the content it already has. |
| Apply | `apply_fetch_not_modified` → OK health, fresh `last_checked_at`, `last_observed_at` stamped (the content *was* verified current), `CHECK_NO_CHANGE` audit carrying `source: not_modified`, `WATCH_RECOVERED` if the item was in ERROR. Never `CHECK_FETCH_FAILED`, never `WATCH_ERROR`. |
| Revision half | Skipped entirely — no extraction, no `ChangeRevision`, no `PendingArchiverSync`, no `content.revisions` frame. |
| Gate / reaper | `OPEN_STATUSES` is a *positive* enumeration, so the new member is closed to the scheduling gate and invisible to the reaper for free. |

### Conditional GET: storing and replaying validators (#269)

Split out to [CONDITIONAL-GET.md](CONDITIONAL-GET.md) — the gate
(`WATCHER_CONDITIONAL_GET_ENABLED`), snapshot-at-issue, the deterministic
invalidation rules (`validator_source_key`, the age ceiling), and the
`invalid_request_options` clear.

### Extraction outcomes: empty is a failure (#258, #260)

`source_specs` are tried in order — one command per spec — and the first
yielding non-empty text wins.

**A spec-less item is unextractable, not a whole-page watch (#260).** The
synthetic `[{}]` full-page default — inherited unremarked from #185's pipeline
rewrite, never ratified — is gone, and with it the "optional at create"
affordance: until #378 the API's create and `PATCH` required non-empty
`source_specs`, and a row that carries none is unsendable at the blob
apply (`UnsendableProcessCommand`) and fails the check there. Settled that way
because Archiver, the only caller, always has specs in hand: its registry
refuses to announce a source as live without non-empty `source_specs`, and
provisioning always sends them.

**The residual, stated rather than gated.** The `info.registry` reconcile writes
`list(payload.source_specs or [])` and co-core's announcement still declares the
field optional, so a spec-less row remains *reachable over the wire* after the
API door closed. That path is deliberately **not** gated a second time: an
announcement is authoritative for `source_specs`, and refusing one would break
the cold-start convergence #254 exists to provide. Such a row can only come from
a source Archiver would not announce as live, which therefore never schedules —
and if one ever does check, the unsendable guard is what makes it loud.

When **every** spec comes back empty, the check fails (`_decide`) and writes
nothing — no `ChangeRevision`, no `PendingArchiverSync`, no notification:
`CHECK_EXTRACTION_FAILED` + ERROR health, dispatched once on the OK→ERROR
transition. Unconditional, on both sides of a baseline. Empty content
fingerprints *consistently*: without the rule, selector rot presented as a
**content change** — a zero-byte revision, a `CHANGE_DETECTED`, health still
OK — and an item broken from its first check baselined on the empty digest and
never reported again. A false ERROR on a legitimately-emptied source is
recoverable at a glance; a false "content changed" is silent.

**A Word file has no text (#541).** Word, PowerPoint, zip and image types (SVG
aside) come back `empty`, so the next spec runs; with none left the check fails,
where it used to baseline on HTML garbage. A spec with a selector or `ignore_selectors`
is refused on them instead (`extraction_error`), and no later spec runs.

### The fingerprint's bytes are co-core's (#324)

`content_fingerprint` is `co_core.pure.extract.canonical_text_fingerprint` over
the chunks, so every fingerprint is the address the processor stores the text
under ([design](plans/2026-09-24-observo-extraction-and-diff-design.md)).
`ChangeRevision` carries two **nullable** columns (`ccc7de7cabf8`):
`spec_fingerprint` and `processor_version`, both as the derived fact reports
them. NULL means *unknown*, and Option A (#326, below) treats unknown as
neither a spec label nor a re-baseline. `src/core/media_type.py` re-exports
`co_core.pure.extract.media_type`; its test pins *identity*, because the issuer
resolves the dispatch essence onto the command.

### `content.process` (#325)

The processor (CannObserv/processor, on `co-processor`) runs co-core's
extraction behind the `content.process` / `content.derived` pair
(cannobserv#486; [design](plans/2026-09-24-observo-extraction-and-diff-design.md)
Sections 1, 2, 5). Watcher extracts nothing itself (#350).

**`process_commands`** (`2bc94dabe269`) is `fetch_commands`' discipline again:
persist-before-publish, the every-minute `publish_pending_process_commands`
sweep, correlation on `command_id` only. One row per (blob, spec) occasion —
one `source_spec` per command (D3), so the fallback loop is a **chain**: an
`empty` outcome with a spec left issues spec[i+1] under the same `intent_id`,
from the item's *current* specs. The row snapshots the whole wire command; the
dispatch essence is resolved by Watcher (cannobserv#486 D1), `None` when nothing
is informative; `input_digest` is the blob fact's bare hex, refused at the
occasion when it is not. `ix_process_commands_output_digest` (#345) serves the
stored-text lookup (`src/core/stored_text.py`) whose location rides the
`change_detected` fact.

**The `watcher.derived` consumer settles a row on its first terminal fact.** A
lost ack makes the processor publish the same outcome again under a fresh
`occurred_at` — a distinct envelope key — and its give-up (processor#17) may
follow a success it could not ack, so any later fact for a settled row is
logged and dropped; a fact for an expired row is late and dropped. A
non-terminal `transient` only refreshes `fact_at`. It runs on the same loop as
`content.blobs` (`run_fact_consumer`).

**Downtime is delay, never failure** (`reap_process_commands`, every 5 min).
In-flight past `WATCHER_PROCESS_COMMAND_TIMEOUT_SECONDS` (1800) is re-issued
**only once the processor has read past it** — answered a command published
*after* it — capped at `WATCHER_FETCH_MAX_REISSUES`. Otherwise it is held (a
command in `processor.process` is not lost, and a processor draining its
backlog in order has simply not reached it; a duplicate would sit in a stream
nothing trims) and one warning per pass says `processor has not reached held process commands`. Past
`WATCHER_PROCESS_COMMAND_HARD_LIMIT_SECONDS` (86400) the lineage ends either
way: a refused failure fact leaves one command with no reply, and a quiet
period has no other fact to go on. A settled row whose apply never ran is
re-deferred once per window, touching `updated_at` — never `fact_at`, the
processor's own answer time. A comparison (#569, below) follows none of this.

### Processor-decided extraction (#326)

Switched on 2026-10-06 after #325's shadow window (87/87 matched); the local
path, the mode and the shadow leg were deleted after the soak (#350). A lineage
is **decisive iff its fetch row is `PROCESSING`**; an answer for a check that
already closed decides nothing.

- **Blob leg** (`_hand_to_processor`): the raw blob is never opened; the row
  goes `PROCESSING` (open, so the gate holds) in **one commit** with the
  spec[0] command. Nothing to send fails the check at once.
- **Derived leg** (`_decide`): supersession guard; derived text →
  `apply_extraction_outcome` (history, #293 renewal, Option A), `SUCCEEDED`,
  validators recorded with the outcome. Empty on the last spec or any terminal
  reason → extraction failure, `processing_failed` (detail audited, never
  branched on), the strike cap's `attempts_exhausted` too (`extraction_error`
  before processor#224). `input_unreadable` → forced re-fetch under the #275
  cap, across both legs. `dead_lettered` — the escape cap, the command
  quarantined in `content.process.dlq` (#386) — blames the processor, not the
  spec: the check fails under that reason, the pair cleared, nothing re-fetches.
- **Downtime** is delay: the reaper logs `processing delayed` with item ids;
  the hard limit or re-issue cap fails the check (`processing_timeout`) and
  clears the pair (#363) — the same processor-fault closer as `dead_lettered`.
- **Audit names the party at fault** (#386): a spec or bytes failure is
  `CHECK_EXTRACTION_FAILED`; a processor fault (`processing_timeout`,
  `dead_lettered`) is `CHECK_PROCESSING_FAILED`, `reason` saying which. Timeouts
  audited before #386 kept the extraction event.
- **Health reason** (#370): every failed check writes its token to
  `health_reason` — the fetch failure's Replicator reason verbatim (plus
  `health_status_code`), else `fetch_timeout`, `blob_unreadable`,
  `processing_failed`, `processing_timeout` or `dead_lettered` — and leaving
  ERROR clears both. `info.watch-status` carries them in `"error"` only, and
  the edge into ERROR sends the token as `WatchErrorEvent.reason` on
  `info.watch-events` (#369, [WATCH-EVENTS.md](WATCH-EVENTS.md)).

**Option A** (D6, `extraction_change`) runs on every change.
Bound spec moved → notify, labelled (`extraction_changed = "spec"`).
Only the extractor moved — against **`WatchedItem.processor_version`**, read
before the outcome refreshes it → the page and the extractor are both suspects,
and a comparison decides (below). An equal digest refreshes the item's version
only. NULL triggers neither; the column is **not backfilled** (a revision's
version trails the installed one and would put the next real change in question).

### A text that moves on a Processor upgrade (#569)

Until #569 the extractor was always blamed: 13 of 107 moves in 20 days were
re-baselined silently, some of them probably real changes. Now the **previous
check's bytes** go through the new Processor (`src/workers/extractor_upgrade.py`):

| Verdict | Found | Outcome |
|---|---|---|
| `same_bytes` | The raw bytes are the previous check's; nothing is sent | silent |
| `extractor_only` | The previous bytes now give the new text | silent |
| `page_changed` | They still give the previous text | notify |
| `both_changed` | They give neither text, or none | notify |
| `no_previous_run` | No stored run of the previous text | notify |
| `previous_blob_expired` | Its `blob_expires_at` has passed (NULL is tried) | notify |
| `comparison_failed` | Any terminal failure, or no answer in time | notify |

- **Silent** is the old re-baseline: the revision is written and announced,
  nobody is notified, `last_changed_at` stays, `check.rebaselined` is audited.
  **Notify** is an ordinary change with no label. The verdict is in the journal
  line and in the check's audit (`upgrade_verdict`) either way.
- **The previous check** is the item's newest `SUCCEEDED` one with the previous
  text, not the one that recorded the revision: bytes can change under a text.
- **The comparison** is one `process_commands` row filed under the waiting
  check, `compares_command_id` naming the command it decides: the previous
  input and media type, the current spec. It chains no spec, re-fetches nothing
  and never fails a check.
- **The check stays `PROCESSING`** and nothing is written until it is answered,
  so a check superseded meanwhile loses no change.
- **Unanswered** `WATCHER_PROCESS_COMMAND_TIMEOUT_SECONDS` after it was issued,
  published or not, it expires at the next reaper pass and the check closes,
  notified. Not held or re-issued: the check already has its text.

**What it still gets wrong**, always towards an extra notice: an item checked
weekly or less often has no previous bytes left (Replicator keeps blobs 7 days
today), so every move on an upgrade notifies. `both_changed` can't say how much of the
difference is the page's, and `change_detected` doesn't say an upgrade was
involved.

Journal, after an upgrade:
`journalctl -u watcher -o cat | grep -E 'under a new extractor|re-baselined'`.

### Reporting revisions on `content.revisions` (#253, #293)

Split out to [CONTENT-REVISIONS.md](CONTENT-REVISIONS.md) — the six provenance
columns on `pending_archiver_sync`, the drain's two failure classes, what
retired with the scratch-cache transport, and the #293 renewal that re-announces
an unchanged fingerprint's blob reference.

### `info_source_id` on the wire (#252)

co-core **0.8.0** (cannobserv#300) makes `info_source_id` required on all three
content contracts and `BlobAvailableEvent.command_id` non-optional. On this side:

- **Issue.** `create_fetch_command` snapshots
  `WatchedItem.archiver_info_source_id` onto the `fetch_commands` row (`NOT
  NULL`) and `publish_fetch_command` sends it. Snapshotted rather than joined
  because the pending-publish sweep holds only the row — a join would also lose
  the issue-time value on a later InfoSource change.
- **Correlate.** Unchanged: `command_id` only (MUST-3). Facts still upsert onto
  the row; the echo is cross-checked against the command's own value and a
  mismatch logs a warning, never refuses the fact.
- **Discard.** An unmatched fact stays discarded. The stream is broadcast, so a
  fact naming one of our InfoSources may answer another issuer's command —
  fetched under a User-Agent watcher's fingerprints are sensitive to, which is
  why applying it would manufacture a change signal. `_log_orphan` reports it at
  WARNING with the WatchedItem the id resolves to. Recovery is deliberately not
  built; revisit only if production shows a nonzero orphan count.
- **MUST-2 is bookkeeping now.** The wire carries the domain key, so a lost row
  no longer makes a fact uncorrelatable in principle. Persist-before-publish
  stays — the row holds request options, health, re-issue lineage, and reaper
  state, none of which the wire replaces.

**Deploy ordering.** Replicator must ship its echo (replicator#28) to production
**before** watcher upgrades. A 0.8.0 consumer against 0.7.7 facts fails required-
field validation, and an undecodable frame is acked past — silent loss until the
reaper re-issues. The reverse ordering is safe (`extra="ignore"` on both sides).
Facts published before Replicator's upgrade and still unread at watcher restart
hit the same path, so prefer a quiet window.

The **migration** has its own ordering problem, unrelated to Replicator: no
order of `alembic upgrade head` and `systemctl restart` avoids a brief window of
failing command INSERTs. [`MIGRATIONS-HISTORY.md`](MIGRATIONS-HISTORY.md) → "No safe order" has
the procedure and what it looks like in the journal.

**Async create (step 3).** Nothing on a create path probes. Since #251 the only
producer of `health_status='probing'` was the dashboard's `effective_url` edit
(`resolve_watch_target`), and #377 deleted both. With no row left in the state
(0 on 2026-11-10), #380 deleted PROBING and the fetch apply's branch that moved
`effective_url` to `final_url` for it. Every redirect is now audit-only
(`CHECK_REDIRECT_OBSERVED`).

**Retired in step 5, with the fetch path:** the in-process `DomainRateLimiter`
and its config poller + startup hydration, the 429 backoff/decay helpers,
`HttpFetcher` and the registry's fetcher slot, the create-time probe on
watched-item routes, and the dashboard Backoff badge/filter.

`Domain.current_interval` / `max_concurrency` / `decay_window` /
`last_request_at` survived step 5 as inert columns and were dropped in #272
(migration `10783d8a2405`, restart-before-migrate — see
[docs/MIGRATIONS-HISTORY.md](MIGRATIONS-HISTORY.md)) together with the API create/PATCH write
sites and the `DomainResponse` fields; the API itself went at #378.

#245 was the cutover's ordering blocker — politeness must not lapse when the
fetch path becomes a publish path — and shipped first.

### Fetch-header policy on the command (#457)

Archiver announces each source's fetch-header policy on `info.registry`
(`fetch_headers`, `fetch_credential_headers`, co-core 0.53.2,
[REGISTRY.md](REGISTRY.md)). `create_fetch_command` snapshots both maps onto the
row, verbatim, like `render`; `publish_fetch_command` merges them, so the sweep
republishes byte-identical.

- **`headers`** is Archiver's D3 order, Watcher's half: the pinned
  `user-agent` < the announced plain map < the replayed validators. An announced
  `User-Agent`, in any case, **replaces** the pin — a fingerprint discontinuity
  Archiver flags on its side. Every name goes lower-cased, one line each.
- **`credential_headers`** is the announced credential map, names lower-cased,
  references byte for byte. Replicator resolves them on its own host
  (cannobserv#577); no secret is ever on the frame or in Watcher.
- **A set Watcher cannot send blocks the fetch** (`fetch_policy_refusal`):
  a non-string value, a name twice by case, a conditional validator, or
  anything `ContentFetchCommandEmit` refuses under the item's `render` — any
  credential or non-UA header under `browser`, a reference off `fetch-<role>`,
  `user-agent` as a credential, a name in both maps. `create_fetch_command`
  raises before any row exists, on the issue and every re-issue path; the
  caller records `fetch_policy_unsendable` (ERROR health, a
  `check.fetch_failed` audit naming the headers, one `watch_error` on the edge,
  `last_checked_at` stamped, so the retry waits for the cadence). A re-issue
  fails its prior row with the same reason. A `watch_check` is answered as a
  failed check, not a rejection: `CheckRejectionReason` is closed.
- **Replicator's closes** — `credential_unknown`, `credential_refused`, and
  `invalid_request_options` for a resolved set over its bounds — are terminal
  `fetch_failed` reasons and take the ordinary apply path; the last also clears
  the stored validators.

With no policy the frame is the pre-#457 one plus `"credential_headers":null`,
which every co-core decodes.

### Wait condition on the command (#486)

Archiver announces each source's wait condition on `info.registry` (`wait`,
co-core 0.54.2, cannobserv#820, [REGISTRY.md](REGISTRY.md)): what a
`render="browser"` page must reach before Replicator stores it — co-core's
`CaptureWait`, kind `networkidle`, `selector` or `delay`. NULL stores at the
load event, the pre-#486 behaviour. It exists for pages that render after
`load` (a Blazor Server page over SignalR flips between full, partial, empty).

- **Snapshotted like the header maps**, sent as `ContentFetchCommand.wait`, so
  the sweep republishes byte-identical. The Emit sends its canonical dump, all
  three keys (`{"kind":"networkidle","selector":null,"seconds":null}`); with no
  `wait`, every frame ends `"wait":null`.
- **Part of `fetch_policy_refusal`.** A `wait` off `browser`, or one
  `CaptureWaitEmit` refuses (unknown kind or key, blank selector, `seconds` not
  positive and finite, a field the kind doesn't use), blocks the fetch as
  `fetch_policy_unsendable`, like a bad header set. **A `wait` alone is
  probed**: skipping it would mint a row that raises at every publish, #457's
  wedge.
- **`wait_timeout` needs no code.** An unmet condition at Replicator's bound
  fails the fetch and stores nothing; as a terminal reason other than
  `not_modified` it takes `apply_fetch_failure` and never becomes a revision.
- **Two `invalid_request_options` forms the probe can't see:** a `delay` over
  Replicator's bound (30 s per stage by default, per CannObserv/replicator#285;
  Watcher sends no `timeout_seconds`) and a selector its browser can't parse.
  The apply clears the stored validators, harmless since none replays under
  `browser`. **They don't heal**: the item fails every cycle until Archiver
  changes the `wait`. The warning carries `wait_kind`; the bound is a knob on
  Replicator's host, so it is not hard-coded here.
- **A `wait` change is a fingerprint discontinuity Watcher leaves alone**, as a
  `render` flip is: Archiver flags it on its side (archiver
  `src/core/fetch_commands.py`, #457 D3), and Watcher just announces the
  revision.

## Registry linkage (#251) — every WatchedItem is an InfoItem being watched

`archiver_info_item_id` and `archiver_info_source_id` are both **NOT NULL**;
bare-URL WatchedItems were rolled back (epic: CannObserv/archiver#137 step 1;
production had zero bare rows). The `info.registry` reconcile is the only create
path since #378, which deleted `POST /api/v1/watched-items` (Archiver's old "Begin
Watching" provisioning call); the dashboard create went at #377. Both ids are
parsed as **canonical uppercase Crockford base32 only** (`parse_canonical_ulid`,
which rejects the lowercase form whatever python-ulid accepts — #432).

What the nullability had been buying was two silent-drop branches on the
SourceRevision path — the pipeline's `if watched_item.archiver_info_source_id:`
gate around the scratch write + outbox insert, and the drain's matching guard —
both deleted, so a captured revision is now always enqueued and posted. The
drain keeps only its `wi is None` half (a WatchedItem deleted mid-batch,
reachable only across concurrent transactions since the pending row is
`ON DELETE CASCADE`).

`effective_url` is stored verbatim from the announcement and `domain_name`
derived from it — no probe on the create path (#241), and a fresh item starts
`health_status='unknown'`, not `probing`: Archiver is authoritative for the URL.
When an announcement moves `effective_url` (the URL-succession path), `domain_name`
is re-derived from the URL **without** re-probing and `domain_suspended` is
re-evaluated through `ensure_domain_and_resolve_suspension` in
[`src/core/domains.py`](../src/core/domains.py) (#196), whose one caller is the
reconcile since #380.

**Deploy note.** `d5a71c93e0f2` is the one migration that inverts the standard
order — restart first, then upgrade. See `docs/MIGRATIONS-HISTORY.md` →
"Restart-before-migrate".
