# Watch check

Archiver asks Watcher to "check this item now" with a `watch_check` command on
`info.watch-check` (#371; contract `docs/change_bus/watch.md` at cannobserv
v0.37.0). Watcher is the stream's one consumer group. Archiver has issued
commands since F4 (CannObserv/archiver#370, on since 2026-11-09). Watcher holds
group read only, so it cannot `XADD` one.

## The consumer: `src/workers/watch_check.py`

- **Group `watcher.watch-check`**, one member `watcher-watch-check-1`, started
  in the lifespan beside the fact inboxes. It runs on the same loop
  (`fetch_facts.run_fact_consumer`, a blocking `XREADGROUP` through
  co-core-aio), with two differences that come from this being a command stream:
  - **The group is created at `0`, never `$`** (CannObserv/broker#93). A
    command issued before the group existed is still owed an answer.
  - **An undecodable command is dead-lettered** to `info.watch-check.dlq`. It
    is not acked past. The loop reclaims the frame with `claim_stale_page`,
    which returns its raw fields, and `dead_letter` copies them there and acks
    the original. The DLQ is Watcher's: it writes, audits (`XLEN`/`XRANGE`)
    and `XDEL`s it, and nothing trims it.
  - **So is a command that keeps failing** (#389). The shared loop counts the
    times `process` raises on a message. After `MAX_DELIVERY_ATTEMPTS` (5,
    `src/workers/fetch_facts.py`), the next pass dead-letters it without
    processing it again. The reason is `failed 5 attempts: <ExceptionClass>`,
    with no message text, because an error's text can quote the payload.
    #371's example is a NUL in `info_item_id`: JSONB refuses it at the outbox
    write, as `DataError` (a plain `DBAPIError` before SQLAlchemy 2.1.10, #498).
    A connection error is not an attempt (DB or broker unreachable: an
    `OSError` other than a filesystem one, `OperationalError` from SQLAlchemy
    or psycopg, an invalidated connection, Postgres refusing service by
    SQLSTATE — class 08, class 53, 57P01–57P03, which is how a restart arrives
    — and redis connection or timeout). An outage therefore retires nothing.
    A SQLAlchemy `OperationalError` that carries a server SQLSTATE is judged
    by that SQLSTATE alone. Since 2.1.10, asyncpg's statement timeout (57014),
    class 40 and class 55 arrive as `OperationalError`, and they still count (#498).
    `InterfaceError` counts, because asyncpg raises it for session-state
    misuse, which recurs. The count lives in the process, so a restart resets
    it. A dead-lettered command gets **no** `check_rejected`, and Archiver
    hears nothing back for that `command_id`.
- **Already accepted** (a `fetch_commands` row has this `check_command_id`)
  → `duplicate`, and nothing is done. A crash between the commit and the ack
  redelivers the command while its fetch is open, and pre-flight alone would
  refuse a running check as `fetch_open`.
- **Rejected** → a `check_rejected` fact through the
  [watch-events outbox](WATCH-EVENTS.md), committed before the ack. It reaches
  the stream on the drain's next pass, within about a minute.
- **Accepted** → a forced full fetch issued inline (`issue_fetch_command`,
  the path `check_watched_item` uses) and audited
  `watched_item.check_requested` with `source: bus`.

## Pre-flight: `src/core/check_now.py`

The consumer's verdict is `preflight_check`, a core service rather than a route
helper. Its other caller, `POST /api/v1/watched-items/{id}/check-now`, went with
`/api/v1` (#378). Checked in order, first match wins:

| Refusal | `check_rejected.reason` |
|---|---|
| domain suspended | `domain_suspended` |
| no `effective_url` | `no_url` |
| a fetch command open (pending publish, in flight, processing) | `fetch_open` |
| no WatchedItem for `info_item_id`, or the id is not a ULID | `unknown_item`, `info_source_id` null |

**An inactive item is checked like any other** (#540, reversing that part of
#371). A check is one fetch; `is_active` describes the schedule, and only
`schedule_tick` and `check_watched_item` gate on it. The item stays off the
schedule, so its status reads `applied_active: false` beside a fresh
`last_full_fetch_at`. Watcher never sends `paused` now; the token stays in
co-core's vocabulary for older frames. Archived items arrive as inactive too,
and Watcher cannot tell them apart: Archiver sends no checks for those.

## The outcome is a level

There is no success fact. Archiver reads the check's outcome on
`info.watch-status`: `last_full_fetch_at` passing the command's `requested_at`,
plus `health` and `health_reason`. `last_attempt_at` alone is not the reading,
because a scheduled 304 can move it; with `health` `error` it is, since a
failed fetch never moves `last_full_fetch_at` (CannObserv/archiver#730).

That stream publishes only on transitions and its periodic tick. So **a
commanded check's completion republishes it, whatever the outcome**, a 304
included. Every terminal path takes the fetch row's `check_command_id` into
`record_check_failure` or `_record_check_success`, and `republish_status`
defers one republish when either a health transition or a command asks for one
(`src/workers/fetch_commands.py`). A commanded fetch that is **superseded**
republishes too: the newer check that closed first may be a scheduled one,
which publishes nothing of its own.

**`fetch_commands.check_command_id` is lineage**, like `forced_full_fetch`:
the reaper's re-issue and the processor's `input_unreadable` re-fetch carry it,
so whichever command in the lineage completes the check republishes.

## Deploying it

Migration `5580ec57b7aa` adds `fetch_commands.check_command_id` (nullable, no
backfill). Use the repo default: `uv run alembic upgrade head`, then restart.
New code against an unmigrated schema fails every load of a `FetchCommand`.

## Operating it

```bash
# Consumer joined, and what each command came to (accepted / duplicate /
# rejected_<reason>):
sudo journalctl -u watcher --since today -o cat | grep -E 'info.watch-check|watch_check'
```

A dead letter logs `info.watch-check frame dead-lettered` at ERROR, with
`message_id`, `command_id` (null for an undecodable frame), `dlq_id` and `reason`. The attempts before it each log
`info.watch-check consumer error — backing off` with the traceback; the first
pass after such a run that completes logs `info.watch-check poll cycle recovered`
at INFO with `after_failures` (#436; [BUS.md](BUS.md)). broker probes the DLQ's
length and age.

The rejections are queued in `pending_watch_events`; see
[WATCH-EVENTS.md](WATCH-EVENTS.md) → *Operating it*.
