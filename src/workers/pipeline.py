"""Per-WatchedItem history: compare an outcome, record it, stage the change.

The processor extracts and fingerprints (#326, #350); this module holds what
happens to its answer. ChangeRevision rows serve as the local fingerprint
history; the first row is a baseline (announced to Archiver, no
notification, #367); each subsequent change stages one ``change_detected``
fact for ``info.watch-events`` (#369), which Archiver notifies from. Watcher
sends nothing itself since F3 (#376).
"""

import enum
from dataclasses import dataclass, field
from datetime import UTC, datetime

from co_core.pure.extract import CANONICAL_TEXT_MEDIA_TYPE
from co_core.pure.util.blobstore import validate_fingerprint
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.logging import get_logger
from src.core.models.audit_log import EventType, audit
from src.core.models.change_revision import ChangeRevision
from src.core.models.pending_archiver_sync import PendingArchiverSync
from src.core.models.watched_item import WatchedItem
from src.core.stored_text import stored_text_location
from src.core.utils import format_utc_iso
from src.core.watch_events import enqueue_change_detected

logger = get_logger(__name__)

# The provenance fields ``SourceRevisionObservedEmit`` requires — the ones a
# renewal must not blank out on a queued row (#293, CR 1). Named here rather
# than derived from the model: the wire coupling belongs to the drain (#253),
# and importing the bus contract into the pipeline to answer this would move it.
# `tests/test_renewal_wire_contract.py` pins the list against co-core's own
# model, so promoting a field to required there fails the suite rather than
# silently reopening the vector (CR 9). ``blob_fingerprint`` joined at co-core
# 0.40.0 (cannobserv#494, #408).
WIRE_REQUIRED_PROVENANCE_FIELDS = (
    "blob_uri",
    "blob_fingerprint",
    "source_media_type",
    "content_media_type",
)


@dataclass(frozen=True)
class BlobProvenance:
    """The correlated ``content.blobs`` fact, carried onto the outbox row (#253).

    Supplied by the apply path, which holds the ``FetchCommand`` when it calls
    the pipeline. Required since the cutover: an observation Watcher cannot say
    where it came from has nothing to publish.

    Every field is nullable because its source column is (``fetch_commands`` fact
    fields are all populated by the consumer, so they are NULL until the fact
    lands). In practice a row that reaches apply has read its blob, so
    ``blob_uri`` is set, and ``media_type`` is required on ``BlobAvailableEvent``
    — but a dataclass validates nothing, and declaring ``str`` while a ``None``
    flows through would move the failure from the publisher's dead-letter path,
    where it is classified, to a type annotation nobody enforces (CR-2).
    """

    command_id: str
    blob_uri: str | None
    source_media_type: str | None
    blob_expires_at: datetime | None = None
    # Replicator's raw-bytes digest, the fact's ``content_fingerprint`` verbatim
    # (#329) — never parsed out of ``blob_uri``, never the extracted fingerprint.
    blob_fingerprint: str | None = None


@dataclass
class ExtractionOutcome:
    """What a ``content.derived`` fact reports about one occasion's text."""

    content_fingerprint: str
    content_size_bytes: int
    schema_version: int
    # Identity of the spec the chain actually bound — per-spec, so a fallback
    # from spec[0] to spec[1] moves it (cannobserv#309). ``None`` when the
    # processor could not derive one; a diagnostic must never fail a check.
    spec_fingerprint: str | None = None
    # The media type of the EXTRACTED text, not of what the origin served; the
    # wire keeps it beside ``source_media_type`` because they differ for one
    # revision. co-core's constant (#324).
    content_media_type: str = CANONICAL_TEXT_MEDIA_TYPE
    # Identity of the extraction itself (#324), as the processor reports it;
    # ``None`` is unknown, and Option A then triggers on nothing.
    processor_version: str | None = None
    # Where the processor stored this text (its ``output_uri``) — the change
    # fact's ``current_text_uri`` (#369).
    text_uri: str | None = None


def _provenance_columns(blob: BlobProvenance, outcome: ExtractionOutcome) -> dict[str, object]:
    """The outbox columns that say where one observation came from (#253).

    One spelling for both writers. The change branch inserts them and the
    renewal branch upserts them (#293); a renewal that carried a different
    column set would publish an observation shaped unlike the one it renews,
    and the drain builds the wire payload from exactly these columns.
    """
    return {
        "command_id": blob.command_id,
        "blob_uri": blob.blob_uri,
        "blob_expires_at": blob.blob_expires_at,
        "blob_fingerprint": blob.blob_fingerprint,
        "source_media_type": blob.source_media_type,
        "content_media_type": outcome.content_media_type,
        "spec_fingerprint": outcome.spec_fingerprint,
    }


def _is_bare_hex_digest(value: str) -> bool:
    """Whether ``value`` passes the Emit's ``blob_fingerprint`` validator (#408)."""
    try:
        validate_fingerprint(value)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# Per-WatchedItem history.
# ---------------------------------------------------------------------------


@dataclass
class WatchedItemResult:
    """Outcome of one check cycle for a WatchedItem."""

    baseline_established: bool = False
    cache_hit: bool = False
    changed: bool = False
    errors: list[str] = field(default_factory=list)
    # `changed` implies an outbox row since #251 (a detected change always
    # enqueues one), and `baseline_established` since #367. This is the third
    # writer: a cache hit that re-announced the latest revision because this
    # cycle's full fetch renewed the blob reference behind it (#293). Never set
    # beside `changed`.
    renewal_enqueued: bool = False
    # Option A (D6, #326): the fingerprint moved because the extractor did, so
    # a revision was written and announced but nobody was notified. Never set
    # beside `changed`.
    rebaselined: bool = False
    # What decided a move under a new extractor (#569), whichever way it went.
    # None on every other outcome.
    upgrade_verdict: "UpgradeVerdict | None" = None


class ExtractionChange(enum.StrEnum):
    """Why a fingerprint may have moved other than the page changing (D6)."""

    SPEC = "spec"
    PROCESSOR = "processor"


class UpgradeVerdict(enum.StrEnum):
    """What moved a text that differs on the first check under a new extractor
    (#569) — ``src.workers.extractor_upgrade`` reaches it."""

    SAME_BYTES = "same_bytes"  # the page's bytes are the previous check's
    EXTRACTOR_ONLY = "extractor_only"  # the previous bytes now give the new text
    PAGE_CHANGED = "page_changed"  # they still give the previous text
    BOTH_CHANGED = "both_changed"  # they give neither, or no text
    NO_PREVIOUS_RUN = "no_previous_run"  # no stored run of the previous text
    PREVIOUS_BLOB_EXPIRED = "previous_blob_expired"  # its bytes are gone
    COMPARISON_FAILED = "comparison_failed"  # failed, unanswered, or by another version


# The two that prove this extractor sees no change in the page. Every other move
# is notified: a missed change is the defect, an extra notice is not (#569).
SILENT_VERDICTS = frozenset({UpgradeVerdict.SAME_BYTES, UpgradeVerdict.EXTRACTOR_ONLY})


def extraction_change(
    last_rev: ChangeRevision,
    outcome: ExtractionOutcome,
    *,
    known_processor_version: str | None,
) -> ExtractionChange | None:
    """Option A's classifier for a fingerprint change (D6, #326).

    * The spec that bound moved → ``SPEC``: notify, labelled. Checked first,
      because re-baselining a spec edit would mask a coincident page change.
    * The extractor moved, the spec did not → ``PROCESSOR``: either may have
      moved the text, so an ``UpgradeVerdict`` decides (#569).
    * Otherwise ``None``: a content change, notified as ever.

    Spec identity is compared against the previous **revision**. Processor
    identity is compared against the **item's** (``known_processor_version``,
    read before this outcome moves it): an equal digest under a new version
    refreshes the item and never rewrites a revision, so the revision's own
    version may be older than the extractor the item has already met. ``None``
    on either side is *unknown* and triggers neither.
    """
    if (
        last_rev.spec_fingerprint is not None
        and outcome.spec_fingerprint is not None
        and last_rev.spec_fingerprint != outcome.spec_fingerprint
    ):
        return ExtractionChange.SPEC
    if (
        known_processor_version is not None
        and outcome.processor_version is not None
        and known_processor_version != outcome.processor_version
    ):
        return ExtractionChange.PROCESSOR
    return None


async def _latest_revision(
    session: AsyncSession, watched_item: WatchedItem
) -> ChangeRevision | None:
    return (
        await session.execute(
            select(ChangeRevision)
            .where(ChangeRevision.watched_item_id == watched_item.id)
            .order_by(ChangeRevision.captured_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def upgrade_in_question(
    session: AsyncSession, watched_item: WatchedItem, outcome: ExtractionOutcome
) -> ChangeRevision | None:
    """The revision ``outcome`` moved from under a new extractor, or ``None``.

    Not ``None`` means the page and the extractor are both suspects, and
    ``apply_extraction_outcome`` needs an ``UpgradeVerdict`` to tell them apart
    (#569). Reads only; call it before the apply, which moves the item's
    ``processor_version``.
    """
    last_rev = await _latest_revision(session, watched_item)
    if last_rev is None or last_rev.content_fingerprint == outcome.content_fingerprint:
        return None
    change = extraction_change(
        last_rev, outcome, known_processor_version=watched_item.processor_version
    )
    return last_rev if change is ExtractionChange.PROCESSOR else None


async def _renew_blob_reference(
    session: AsyncSession,
    watched_item: WatchedItem,
    rev: ChangeRevision,
    *,
    blob: BlobProvenance,
    outcome: ExtractionOutcome,
    now: datetime,
) -> bool:
    """Re-announce ``rev`` under this cycle's blob reference (#293).

    Replicator re-references the blob on every full re-fetch of unchanged bytes
    and publishes a fresh fact with a later ``blob_expires_at``; Archiver's row
    for the pair took only the first observation's horizon, so a stable item
    became unreplicable once it passed — while the bytes sat alive. The renewal
    is the same row shape for the same revision: the drain publishes it under
    the same envelope key, and Archiver dedupes on the pair and moves the
    horizon forward-only (archiver#201). For a baseline recorded before #367,
    which was never announced, this is Archiver's *first* observation of the
    pair — the backfill, under this cycle's live reference.

    An upsert on ``change_revision_id``, which is unique, rather than an ORM
    add: a row the drain has not published yet takes the newer provenance in
    place and is pulled to ``now``, and a dead-lettered row is revived — that
    verdict was about values this observation has replaced. ``attempts`` is
    left alone; the history it records is still true. Done as one statement so
    a drain holding the row ``FOR UPDATE`` resolves in Postgres: the insert
    waits, then either updates the row the drain kept or inserts fresh after
    the drain deleted it, instead of a stale ORM UPDATE matching zero rows.

    Returns whether it renewed. **A renewal may only ever improve a queued
    row** (CR 1): this is the one writer that overwrites provenance rather than
    creating it, so a reference missing a field the wire requires would replace
    a publishable row with one the drain dead-letters — a real revision lost to
    a refresh, where the change path's equivalent gap costs only an observation
    that never existed. Declining also keeps a row that could only dead-letter
    out of the outbox when there is nothing there to protect. Unreachable
    today: a command is unsendable without a ``blob_uri``, the consumer
    writes ``media_type`` in the same upsert, and a process command is
    unsendable without a bare-hex ``content_fingerprint`` — but nothing else
    enforces it, and the asymmetry is what makes it worth a guard. A present
    but off-spec ``blob_fingerprint`` counts as missing: the Emit refuses it
    just as it refuses a null (#408).
    """
    provenance = _provenance_columns(blob, outcome)
    missing = [name for name in WIRE_REQUIRED_PROVENANCE_FIELDS if provenance[name] is None]
    if blob.blob_fingerprint is not None and not _is_bare_hex_digest(blob.blob_fingerprint):
        missing.append("blob_fingerprint")
    if missing:
        logger.warning(
            "blob reference is unpublishable — declining to renew",
            extra={
                "watched_item_id": str(watched_item.id),
                "change_revision_id": str(rev.id),
                "command_id": blob.command_id,
                "missing": missing,
            },
        )
        return False

    await session.execute(
        pg_insert(PendingArchiverSync)
        .values(
            change_revision_id=rev.id,
            watched_item_id=watched_item.id,
            next_attempt_at=now,
            **provenance,
        )
        .on_conflict_do_update(
            index_elements=["change_revision_id"],
            set_={
                **provenance,
                "next_attempt_at": now,
                "dead_lettered_at": None,
                "last_error": None,
            },
        )
    )
    logger.info(
        "blob reference renewed — re-announcing the latest revision",
        extra={
            "watched_item_id": str(watched_item.id),
            "change_revision_id": str(rev.id),
            "command_id": blob.command_id,
            "blob_expires_at": (
                format_utc_iso(blob.blob_expires_at) if blob.blob_expires_at else None
            ),
        },
    )
    return True


async def apply_extraction_outcome(
    session: AsyncSession,
    watched_item: WatchedItem,
    outcome: ExtractionOutcome,
    *,
    blob: BlobProvenance,
    upgrade: UpgradeVerdict | None = None,
) -> WatchedItemResult:
    """Compare one outcome against the item's history and act on it.

    Called with what a ``content.derived`` fact reported (#326):

    a. First run: insert a baseline ChangeRevision and enqueue a
       PendingArchiverSync for it (#367), no notification.
    b. Same fingerprint: cache hit — no revision, no notification. Upsert a
       PendingArchiverSync for the latest revision carrying this cycle's blob
       reference (#293). For a baseline recorded before #367 this is
       Archiver's first observation of it, under a fresh reference.
    c. Changed: insert a new ChangeRevision, enqueue PendingArchiverSync, then
       Option A (``extraction_change``): a move ``upgrade`` puts down to the
       extractor writes ``CHECK_REBASELINED`` and stages nothing; anything
       else stages one ``change_detected`` fact (#369), labelled when the spec
       moved, for Archiver to notify from (#376). Only this branch stages one:
       a baseline, a cache hit and a re-baseline are not content changes.

    ``last_changed_at`` is updated on a content change; ``last_checked_at``
    and ``health_status`` are the caller's (``close_succeeded``). ``blob``
    carries the correlated ``content.blobs`` fact onto the outbox row (#253).

    ``watched_item.processor_version`` is read as the comparison base and then
    set to the outcome's, on every branch: an unchanged outcome under a new
    extractor teaches the item that version without a revision.

    ``upgrade`` is the verdict on a move ``upgrade_in_question`` named, and is
    read for no other. ``None`` there notifies, as every verdict outside
    ``SILENT_VERDICTS`` does: silence has to be proved (#569).
    """
    now = datetime.now(UTC)
    known_processor_version = watched_item.processor_version
    watched_item.processor_version = outcome.processor_version

    last_rev = await _latest_revision(session, watched_item)

    if last_rev is None:
        # First run: establish baseline — announced, nobody notified. Archiver
        # has no baseline concept: a source it never hears of is never
        # persisted, and a stable one never reaches it at all (#367).
        baseline = ChangeRevision(
            watched_item_id=watched_item.id,
            content_fingerprint=outcome.content_fingerprint,
            captured_at=now,
            content_size_bytes=outcome.content_size_bytes,
            schema_version=outcome.schema_version,
            spec_fingerprint=outcome.spec_fingerprint,
            processor_version=outcome.processor_version,
        )
        session.add(baseline)
        await session.flush()  # populate baseline.id before the outbox row references it
        session.add(
            PendingArchiverSync(
                change_revision_id=baseline.id,
                watched_item_id=watched_item.id,
                next_attempt_at=now,
                **_provenance_columns(blob, outcome),
            )
        )
        return WatchedItemResult(baseline_established=True)

    if last_rev.content_fingerprint == outcome.content_fingerprint:
        # Cache hit. Bytes arrived, so Replicator renewed the blob reference
        # behind this revision; tell Archiver, or its stored horizon freezes at
        # the first observation (#293). Bounded by full fetches — a 304 never
        # reaches this function. Unconditional: Archiver dedupes on the pair,
        # so for a baseline recorded before #367 this is its first observation
        # under a live reference, and a horizon refresh for everything else.
        renewed = await _renew_blob_reference(
            session, watched_item, last_rev, blob=blob, outcome=outcome, now=now
        )
        return WatchedItemResult(cache_hit=True, renewal_enqueued=renewed)

    # Fingerprint changed: insert new ChangeRevision.
    rev = ChangeRevision(
        watched_item_id=watched_item.id,
        content_fingerprint=outcome.content_fingerprint,
        captured_at=now,
        content_size_bytes=outcome.content_size_bytes,
        schema_version=outcome.schema_version,
        spec_fingerprint=outcome.spec_fingerprint,
        processor_version=outcome.processor_version,
    )
    session.add(rev)
    await session.flush()  # populate rev.id before the outbox row references it

    # The outbox row is the observation, so it carries where the bytes came from
    # (#253): the blob facts as Replicator stated them, plus the identity of the
    # spec they were extracted under. Snapshotted here rather than joined at
    # drain time — the FetchCommand's lifecycle is not the outbox row's, and the
    # values are free at this point because the apply path already holds them.
    # No scratch copy: the durable-ish blob is Replicator's, at blob_uri, and
    # writing our own copy of bytes it already stored only to report *that* path
    # was three moving parts doing nothing the blob URI does.
    session.add(
        PendingArchiverSync(
            change_revision_id=rev.id,
            watched_item_id=watched_item.id,
            next_attempt_at=now,
            **_provenance_columns(blob, outcome),
        )
    )

    change = extraction_change(last_rev, outcome, known_processor_version=known_processor_version)
    # Of use only to a move in question; anything else has no verdict to record.
    verdict = upgrade if change is ExtractionChange.PROCESSOR else None
    if verdict in SILENT_VERDICTS:
        # Option A (D6): the extractor moved the text and the page did not
        # (#569). The revision stands — it is the baseline the next outcome
        # compares against, and Archiver records it like any other — but nothing
        # is sent, and the change clock stays where the last *content* change
        # left it.
        audit(
            session,
            EventType.CHECK_REBASELINED,
            watched_item_id=str(watched_item.id),
            change_revision_id=str(rev.id),
            previous_fingerprint=last_rev.content_fingerprint,
            content_fingerprint=outcome.content_fingerprint,
            previous_processor_version=known_processor_version,
            processor_version=outcome.processor_version,
            verdict=verdict,
        )
        logger.info(
            "extractor change moved the fingerprint — re-baselined without notifying",
            extra={
                "watched_item_id": str(watched_item.id),
                "change_revision_id": str(rev.id),
                "previous_processor_version": known_processor_version,
                "processor_version": outcome.processor_version,
                "verdict": verdict,
            },
        )
        return WatchedItemResult(rebaselined=True, upgrade_verdict=verdict)

    if change is ExtractionChange.PROCESSOR:
        logger.info(
            "text moved under a new extractor — notifying as a content change",
            extra={
                "watched_item_id": str(watched_item.id),
                "change_revision_id": str(rev.id),
                "previous_processor_version": known_processor_version,
                "processor_version": outcome.processor_version,
                "verdict": verdict,
            },
        )

    # #349: the change before this one, the fact's ``previous_changed_at`` —
    # read before it is overwritten, since `last_changed_at` is about to be
    # this change. None on an item's first change: a baseline never sets it.
    previous_changed_at = watched_item.last_changed_at
    watched_item.last_changed_at = now

    # #369: the fact Archiver will notify from, staged beside the revision so
    # the caller's commit records both or neither. The previous text's location
    # is the processor's answer; one stored before shadow mode has none.
    previous_text = await stored_text_location(session, last_rev.content_fingerprint)
    enqueue_change_detected(
        session,
        watched_item,
        now=now,
        previous_fingerprint=last_rev.content_fingerprint,
        current_fingerprint=outcome.content_fingerprint,
        previous_text_uri=previous_text.uri if previous_text is not None else None,
        current_text_uri=outcome.text_uri,
        # The one label the wire has: an upgrade's move is an ordinary change.
        extraction_changed=change.value if change is ExtractionChange.SPEC else None,
        previous_changed_at=previous_changed_at,
    )

    return WatchedItemResult(changed=True, upgrade_verdict=verdict)
