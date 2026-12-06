"""The ``info.registry`` consumer — Watcher's registry inbox (#254).

Archiver announces *desired registry state* per InfoItem; Watcher makes its own
``watched_items`` accounting match. Create, spec update, cadence change, and
deactivation all fall out of one loop instead of four inbound push paths, and a
missed message self-corrects at the next snapshot rather than leaving Watcher
extracting against a stale spec permanently — which is what the old
``sync_on_spec_update`` PATCH did on any failure.

**Reconcile, do not apply.** Every rule below follows from that.

*Branch on ``revoked`` first.* A tombstone carries only ``info_item_id`` +
``generation`` + ``revoked``, so reading ``watch_spec`` before the check hits
``None`` legitimately — and collapsing paused into revoked loses the pause on the
next reconcile.

*Apply iff ``generation >`` stored.* Not ``!=``: the producer's outbox drain
reorders under retry (a transiently-failed row is skipped and published on a
later drain), so a stale announcement genuinely lands after a fresh one, and on a
last-write-wins stream it would win. A revoked key keeps its generation in
``revoked_info_items`` precisely so this comparison stays total across a delete.

*``active`` is an envelope field with four cases, and the fourth is not a state.*
``None`` means the registry has no opinion yet — keep doing what you are doing.
Treating it as ``True`` un-pauses every item an operator paused, which is exactly
what the rollout looks like before CannObserv/archiver#150's import populates the
column. On a *create* there is nothing to abstain from, so the model default
(active) stands.

*``watch_spec`` absence is a different question with a different answer.* Since
cannobserv#324 the document is required on a live announcement, so the only
delegation spelling is ``{"schema_version": 1}`` with no ``interval`` — meaning
*apply your own default*, which for Watcher is the system default since F2
(#375); before it, the domain's cadence. An unparseable
interval resolves the same way and **must not stop scheduling**: co-core
deliberately does not validate the document's contents, because raising at
decode on a **no-DLQ** stream would drop the message entirely and leave the LWW
key stale. That tolerance has to live here.

*``render`` is not ``active``* (#414). ``None`` is stored as NULL, which means
``http``, as co-core reads it: NULL and ``http`` fetch the same way, so the only
announcement an abstention would change is Archiver clearing a mode it once set,
and then "no opinion yet, fetch over http" is the right reading. An
*unrecognized* mode decodes (the field is a plain ``str``) but
``ContentFetchCommandEmit`` refuses it, so storing it would wedge every publish
of the item's commands; falling back to ``http`` would bring back the empty
shell ``browser`` exists to avoid; and dropping the announcement would freeze
its specs and cadence. So it keeps the stored mode (NULL on a create), logs a
WARNING, and the rest of the announcement applies.

*``fetch_headers`` and ``fetch_credential_headers`` are stored verbatim*
(#457). ``None`` and ``{}`` both store NULL: no policy, today's command. Unlike
``render``, a set Watcher cannot send is stored anyway, not kept back: keeping
the old set could fetch with a stale credential, or none. The issue path
refuses to fetch with it and records ``fetch_policy_unsendable``
(``src/core/fetch_commands.py``), and the reconcile logs a WARNING naming the
headers — never a value — so the cause is attributable before the first tick.
Archiver's producer refuses every such set, so this is for a buggy or older one.

*``wait`` is stored verbatim too* (#486, cannobserv#820), by the same rule: it is
a map with many bad shapes, so it is stored, refused at issue as
``fetch_policy_unsendable``, and named at reconcile by the same WARNING. ``None``
alone stores NULL (no condition: store at ``load``); ``{}`` is a ``wait`` with
no ``kind``, stored and refused, not read as none.

*Watcher owns what Archiver does not.* The announcement is authoritative for
exactly nine columns — ``archiver_info_source_id``, ``effective_url``,
``source_specs``, ``announced_schedule_config``, ``is_active``, ``render``,
``fetch_headers``, ``fetch_credential_headers``, ``wait`` — plus
``domain_name`` and its denormalized state, and only when the host actually
moves. Everything else is Watcher's and survives: health, timings,
``domain_suspended``, media type, validators, audit rows.

*No DLQ, and no dead-letter path.* An undecodable frame is logged and skipped
with ``seek``; there is no group here, so there is no ack to skip past one with,
and a caller that forgets re-reads the same frame forever. The hour's snapshot
repairs whatever was dropped.
"""

import asyncio
import logging
from collections import deque

from co_core.effects.bus import BusMessage
from co_core.pure.adapters.bus import streams
from co_core.pure.adapters.bus.exceptions import BusMessageAnomaly
from co_core.pure.models.changes import RegistryAnnouncementState
from co_core_aio.bus import AsyncBusTailReader
from redis.asyncio import Redis
from sqlalchemy import select

from src.core import read_windows
from src.core.domains import domain_name_for_url, ensure_domain_and_resolve_suspension
from src.core.fetch_commands import fetch_policy_refusal
from src.core.logging import get_logger
from src.core.models.audit_log import EventType, audit
from src.core.models.revoked_info_item import RevokedInfoItem
from src.core.models.watched_item import RENDER_MODES, WatchedItem
from src.core.scheduling.cadence import parse_interval
from src.core.ulids import parse_canonical_ulid
from src.core.validators import canonical_specs
from src.workers.consume_loop import back_off, log_poll_recovery
from src.workers.watch_status import defer_status_republish

logger = get_logger(__name__)

# Read block per poll; also the shutdown latency ceiling. Owned by the leaf
# module so `src.core.bus` can derive its socket_timeout from the longest
# window without importing this one (#287) — re-exported here because this is
# where a reader of the loop looks for it.
BLOCK_MS = read_windows.REGISTRY_BLOCK_MS
# Insurance against a client that ignores `block` (fakeredis) busy-spinning.
IDLE_SLEEP_SECONDS = 0.05
ERROR_BACKOFF_SECONDS = 5.0
# Loop backoffs against one held announcement before dropping it. There is no PEL
# to park a message in and no DLQ to route it to, so the choice is retry-in-memory
# or drop — and a drop is survivable only because the periodic snapshot
# republishes. Bounded so a genuinely poisonous payload cannot wedge the loop
# forever; the backoff is loop-level so a global failure costs one sleep, not N.
MAX_APPLY_ATTEMPTS = 3

# `count=1` throughout, deliberately. `AsyncBusTailReader.read` does not advance
# its cursor unless the whole batch decodes, so a poison frame in a `count > 1`
# batch discards the well-formed messages ahead of it and needs a re-read at
# `count=1` before `seek` can pass it — reading one at a time sidesteps the
# entire sequence. The registry is small enough that the round trips are free.
#
# The loop does not *depend* on this being 1 (CR-13): it queues whatever a read
# returns and applies one at a time. Raising it trades the poison-recovery
# simplicity above for throughput, nothing more.
READ_COUNT = 1


def _announced_schedule_config(watch_spec: dict | None) -> dict | None:
    """The announced cadence, or ``None`` when the registry delegates.

    ``None`` covers three inputs that mean the same thing to the scheduler —
    no document, no ``interval`` in it, an ``interval`` that does not parse — and
    they collapse here rather than at the call site so there is exactly one
    fallback branch to get right. Only the *third* is a divergence worth
    reporting; ``applied_interval`` on ``info.watch-status`` is where that goes
    (CannObserv/watcher#264), and it reads this same column.
    """
    if not isinstance(watch_spec, dict):
        return None
    interval = watch_spec.get("interval")
    if interval is None:
        return None
    try:
        parse_interval(interval)
    except (TypeError, ValueError):
        logger.warning(
            "unparseable announced interval — falling back to the local cadence",
            extra={"interval": repr(interval)},
        )
        return None
    return {"interval": interval}


def _announced_policy(policy: dict | None) -> dict | None:
    """An announced fetch-header map as stored: verbatim, with ``{}`` as NULL (#457)."""
    return dict(policy) if policy else None


async def _stored_generation(session, info_item_id: str, row: WatchedItem | None) -> int | None:
    """The generation this key has applied — from the row, or its tombstone.

    A revoked key has no row, which is exactly when the ordering guard matters
    most: the stale-live-after-tombstone case would otherwise find nothing to
    compare against and resurrect a retired item.
    """
    if row is not None and row.applied_generation is not None:
        return row.applied_generation
    tomb = await session.get(RevokedInfoItem, info_item_id)
    return tomb.generation if tomb is not None else None


# The columns an announcement is authoritative for — the diff's whole subject.
# ``domain_name`` is deliberately absent: it is derived, and it only ever moves
# with ``effective_url``, which is already here.
_ANNOUNCED_COLUMNS = (
    "archiver_info_source_id",
    "effective_url",
    "source_specs",
    "announced_schedule_config",
    "is_active",
    "render",
    "fetch_headers",
    "fetch_credential_headers",
    "wait",
)


def _announcement_changes(before: dict, after: dict) -> dict:
    """What the registry actually moved, as ``{column: {old, new}}``.

    ``source_specs`` is compared through ``canonical_specs`` rather than by
    equality, so the codebase holds exactly one answer to "did the specs change?"
    — the same one ``validator_source_key`` uses to invalidate conditional-GET
    validators (#269). Order across the list counts; key order inside a spec does
    not, because a JSONB round-trip does not preserve it and reporting that churn
    would train the operator to ignore the signal.

    Emptiness is the point: the hourly snapshot re-announces every item
    unchanged, and an event per item per hour would bury the one that matters.
    """
    changes = {}
    for column in _ANNOUNCED_COLUMNS:
        old, new = before[column], after[column]
        if column == "source_specs":
            if canonical_specs(old) == canonical_specs(new):
                continue
        elif old == new:
            continue
        changes[column] = {"old": old, "new": new}
    return changes


async def reconcile_announcement(session, payload: RegistryAnnouncementState) -> str:
    """Reconcile one announcement into ``watched_items``; returns an outcome tag.

    Commits before returning — the row is the durable record. Redelivery is a
    no-op via the generation guard, which is what makes replaying the whole
    stream at boot cheap.
    """
    try:
        info_item_ulid = parse_canonical_ulid(payload.info_item_id)
    except (ValueError, TypeError):
        # Nothing to reconcile against and nowhere to route it. Log attributably
        # and drop; the next snapshot supersedes it.
        logger.warning(
            "announcement carries a malformed info_item_id — dropping",
            extra={"info_item_id": repr(payload.info_item_id), "generation": payload.generation},
        )
        return "invalid"

    key = str(payload.info_item_id)
    row = (
        (
            await session.execute(
                select(WatchedItem).where(WatchedItem.archiver_info_item_id == info_item_ulid)
            )
        )
        .scalars()
        .one_or_none()
    )

    stored = await _stored_generation(session, key, row)
    if stored is not None and payload.generation <= stored:
        logger.info(
            "stale announcement ignored",
            extra={"info_item_id": key, "generation": payload.generation, "stored": stored},
        )
        return "stale"

    # Branch on `revoked` FIRST — a tombstone carries no descriptive fields.
    if payload.revoked:
        if row is not None:
            await session.delete(row)
        tomb = await session.get(RevokedInfoItem, key)
        if tomb is None:
            session.add(
                RevokedInfoItem(
                    info_item_id=key,
                    generation=payload.generation,
                    revoked_at=payload.occurred_at,
                )
            )
        else:
            tomb.generation = payload.generation
            tomb.revoked_at = payload.occurred_at
        await session.commit()
        logger.info(
            "watched_item revoked",
            extra={"info_item_id": key, "generation": payload.generation},
        )
        # Post-commit by placement (#264): the tombstone row is durable before
        # the status stream can carry it. Best-effort — the periodic republish
        # is the recovery bound.
        await defer_status_republish()
        return "revoked"

    created = row is None
    if created:
        row = WatchedItem(
            archiver_info_item_id=info_item_ulid,
            effective_url=payload.url,
            archiver_info_source_id=payload.info_source_id,
        )
        session.add(row)

    # Any live announcement retires the tombstone — not just one that creates the
    # row (#254 CR-2). The adopt path matters too: a POST can re-provision a
    # previously-revoked InfoItem, and leaving the tombstone behind breaks the
    # "a key has a row XOR a tombstone" invariant this table exists to hold. The
    # cost shows up later, when that row is deleted and `_stored_generation`
    # falls back to a tombstone holding a *lower* generation than was actually
    # applied — re-opening the resurrection window the table was added to close.
    tomb = await session.get(RevokedInfoItem, key)
    if tomb is not None:
        await session.delete(tomb)

    # Snapshot before the overwrite — this is the only moment the previous
    # announcement's values still exist anywhere (#274).
    before = {column: getattr(row, column) for column in _ANNOUNCED_COLUMNS}

    row.archiver_info_source_id = payload.info_source_id
    row.effective_url = payload.url
    row.source_specs = list(payload.source_specs or [])
    row.announced_schedule_config = _announced_schedule_config(payload.watch_spec)

    # `active is None` is an abstention, not a default — leave the column alone.
    # There is nothing to abstain from on a create, where the model default
    # (active) stands. Applied unconditionally otherwise: a local pause is NOT
    # sticky (archiver#150).
    if payload.active is not None:
        row.is_active = payload.active

    # `render is None` is NOT an abstention (#414): NULL means http. An unknown
    # mode keeps the stored one rather than wedging the publish or dropping the
    # rest of the announcement — see the module docstring.
    if payload.render is None or payload.render in RENDER_MODES:
        row.render = payload.render
    else:
        logger.warning(
            "announcement carries an unrecognized render mode — keeping the stored one",
            extra={
                "info_item_id": key,
                "generation": payload.generation,
                "render": repr(payload.render),
                "stored_render": row.render,
            },
        )

    # Verbatim, `{}` as NULL (#457). An unsendable set is stored too, and named
    # here by its headers alone: the issue path refuses to fetch with it.
    row.fetch_headers = _announced_policy(payload.fetch_headers)
    row.fetch_credential_headers = _announced_policy(payload.fetch_credential_headers)
    # Verbatim, `{}` included (#486): only `None` means no condition.
    row.wait = dict(payload.wait) if payload.wait is not None else None
    refusal = fetch_policy_refusal(
        fetch_headers=row.fetch_headers,
        fetch_credential_headers=row.fetch_credential_headers,
        render=row.render,
        wait=row.wait,
    )
    if refusal is not None:
        logger.warning(
            "announced fetch policy cannot be sent — the item's checks will "
            "fail as fetch_policy_unsendable until it is corrected",
            extra={"info_item_id": key, "generation": payload.generation, "detail": refusal},
        )

    # Re-derive the domain only when the host actually moves. Doing it on every
    # announcement would clear a `domain_suspended` an operator set — host-level
    # mechanism the registry has no opinion on.
    domain_name = domain_name_for_url(payload.url)
    if domain_name != row.domain_name:
        suspended = await ensure_domain_and_resolve_suspension(session, domain_name)
        row.domain_name = domain_name
        row.domain_suspended = suspended

    row.applied_generation = payload.generation

    # In the same transaction as the writes it describes: an audit row that can
    # outlive a rolled-back reconcile describes a change that never happened.
    if created:
        # The id is assigned at flush, and the audit payload needs it. It happens
        # to be there already — the `session.get(RevokedInfoItem, ...)` above
        # autoflushes — but that is a load-bearing side effect of an unrelated
        # lookup, and the failure mode if it ever moves is silent: a literal
        # "None" in the payload, an audit row belonging to no item.
        await session.flush()
        # No "before" to diff against — a create that also emitted a diff would
        # report every column as changed. Parity with the API create path (gone
        # since #378), which always recorded a birth; without this, a registry-born item reads
        # in the Audit Log as having appeared from nowhere.
        audit(
            session,
            EventType.WATCHED_ITEM_CREATED,
            watched_item_id=str(row.id),
            info_item_id=key,
            generation=payload.generation,
            source="registry",
        )
    else:
        changes = _announcement_changes(
            before, {column: getattr(row, column) for column in _ANNOUNCED_COLUMNS}
        )
        if changes:
            audit(
                session,
                EventType.WATCHED_ITEM_ANNOUNCEMENT_APPLIED,
                watched_item_id=str(row.id),
                info_item_id=key,
                generation=payload.generation,
                changes=changes,
            )

    await session.commit()

    # The reconcile ack (#264): defer AFTER the commit above, and the publisher
    # reads committed rows — so applied_generation can never travel before the
    # reconcile it claims is durable. A failed reconcile raises out before this
    # line and publishes nothing.
    await defer_status_republish()

    outcome = "created" if created else "updated"
    logger.info(
        "watched_item reconciled",
        extra={
            "info_item_id": key,
            "generation": payload.generation,
            "outcome": outcome,
            "watched_item_id": str(row.id),
        },
    )
    return outcome


async def run_registry_consumer(
    client: Redis,
    session_factory,
    *,
    stop: asyncio.Event,
    block_ms: int = BLOCK_MS,
    error_backoff_seconds: float = ERROR_BACKOFF_SECONDS,
) -> None:
    """Replay the registry from ``0-0``, then tail it until ``stop`` is set.

    Groupless: ``info.registry`` is a config/state stream, so every consumer
    needs every message and a consumer group here would accumulate a PEL nothing
    drains. ``AsyncBusTailReader`` starts at ``0-0`` and offers no way to ask for
    ``$`` — the mistake it exists to prevent, since a worker that boots at ``$``
    reads nothing and looks exactly like a worker whose registry is empty.

    Replay is not a special mode: the generation guard makes re-reading applied
    announcements a no-op, so boot and steady state run the same code. A stream
    that has been trimmed replays fewer messages, not wrong ones — retention is a
    consumer contract carried by the producer's ``maxlen``.

    **The end of a failure run is logged** (#436), as in ``run_fact_consumer``:
    every pass that backs off — a read failure, a reconcile failure, the
    give-up pass that drops — adds to ``failed_passes``, and the first pass
    that completes logs ``info.registry poll cycle recovered``
    (``log_poll_recovery``). Completed includes an idle read, the replay's
    first empty one and a frame ``seek``-ed past. It is loop-level, separate
    from ``attempts``, which counts against one held announcement (CR-11). A
    restart resets it.
    """
    reader = AsyncBusTailReader(client, topic=streams.INFO_REGISTRY)
    replayed = False
    # Messages read but not yet applied, oldest first. Held across iterations
    # because the cursor has already moved past them and `seek` only goes forward
    # — dropping one on a failure would be silent loss until the next snapshot
    # (#254 CR-5). A queue rather than a single slot so the loop stays correct
    # if READ_COUNT is ever raised (CR-13); at count=1 it holds at most one.
    pending: deque[RegistryAnnouncementState] = deque()
    attempts = 0
    # Passes that backed off since the last one that completed (#436). Not
    # `attempts`: that one is per held announcement and resets on its apply.
    failed_passes = 0

    while not stop.is_set():
        try:
            if not pending:
                messages: list[BusMessage] = await reader.read(
                    count=READ_COUNT, block_ms=None if not replayed else block_ms
                )
                if not messages:
                    if not replayed:
                        replayed = True
                        logger.info("info.registry replay complete — tailing")
                    else:
                        # A client that ignores `block` would busy-spin without this.
                        await asyncio.sleep(IDLE_SLEEP_SECONDS)

                for message in messages:
                    if not isinstance(message.payload, RegistryAnnouncementState):
                        logger.info(
                            "unexpected payload type on info.registry — ignoring",
                            extra={"event_type": getattr(message.payload, "event_type", "?")},
                        )
                        continue
                    pending.append(message.payload)

            # No `continue`s above: an idle or all-ignored pass completes too,
            # and must reach the reset below.
            if pending:
                announcement = pending[0]
                async with session_factory() as session:
                    outcome = await reconcile_announcement(session, announcement)
                logger.info(
                    "info.registry announcement processed",
                    extra={"info_item_id": announcement.info_item_id, "outcome": outcome},
                )
                pending.popleft()
                attempts = 0
        except BusMessageAnomaly as exc:
            # No group, so no ack to skip past a poison frame with: the cursor
            # must be advanced explicitly or the next read raises on the same
            # frame forever. Safe at `count=1` — there is no well-formed prefix
            # to strand.
            message_id = getattr(exc, "message_id", None)
            logger.warning(
                "undecodable frame on info.registry — seeking past it",
                extra={"message_id": message_id, "error": str(exc)},
            )
            if message_id and message_id != "?":
                reader.seek(message_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            failed_passes += 1
            # One backoff for the *loop*, not per message. A reconcile failure is
            # almost always global (the database is down), and retrying each of N
            # announcements through its own escalating sleep turns a five-minute
            # outage into an hours-long replay that drops every message anyway.
            # Holding `pending` means the backoff costs latency, never data.
            #
            # Attempts are counted only against a held announcement (CR-11). This
            # handler also catches read failures, where nothing is pending and
            # nothing can be dropped — reporting those as a drop would put the one
            # log line that means "a registry key is now stale" into every broker
            # outage, naming no key.
            if pending:
                attempts += 1
                give_up = attempts >= MAX_APPLY_ATTEMPTS
                logger.log(
                    logging.ERROR if give_up else logging.WARNING,
                    "info.registry reconcile failed — %s",
                    "dropping this announcement; the next snapshot must repair the key"
                    if give_up
                    else "backing off and retrying the same announcement",
                    extra={"attempt": attempts, "info_item_id": pending[0].info_item_id},
                    exc_info=True,
                )
                if give_up:
                    pending.popleft()
                    attempts = 0
            else:
                logger.warning("info.registry read failed — backing off", exc_info=True)
            await back_off(stop, error_backoff_seconds)
            continue
        # The pass completed: the one handler that backs off `continue`d above.
        failed_passes = log_poll_recovery(logger, streams.INFO_REGISTRY, failed_passes)


def start_registry_consumer(client: Redis, session_factory, *, stop: asyncio.Event) -> asyncio.Task:
    """Spawn the consumer loop as a lifespan task (caller owns client + stop).

    The done-callback is the dead-man's switch: the lifespan never awaits this
    task until shutdown, so an escaped exception would otherwise leave the
    registry silently frozen while the process keeps serving — the exact
    silent-divergence failure this channel replaces.
    """
    task = asyncio.create_task(run_registry_consumer(client, session_factory, stop=stop))

    def _observe(t: asyncio.Task) -> None:
        if t.cancelled() or stop.is_set():
            return  # orderly shutdown
        exc = t.exception()
        if exc is not None:
            logger.critical(
                "info.registry consumer task DIED — the registry will diverge until restart",
                exc_info=exc,
            )
        else:
            logger.critical("info.registry consumer task exited unexpectedly")

    task.add_done_callback(_observe)
    return task
