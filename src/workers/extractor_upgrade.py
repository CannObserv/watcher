"""Which moved the text: the page, or a Processor upgrade (#569).

A text that differs on the first check under a new Processor version has two
suspects. Until #569 the extractor was always blamed and the item re-baselined
silently, so a real change that landed on an upgrade notified nobody. Now the
**previous check's bytes** go through the new Processor, and its answer is the
verdict: the new text means the extractor did it; anything else means the page
changed too.

The comparison is one more ``content.process`` command filed under the waiting
check, which stays ``PROCESSING`` until it is answered. Nothing is written
before then, so a check superseded meanwhile loses no change: the newer one
compares against the same previous text.

**Silence has to be proved.** No stored run, an expired blob, or a comparison
that failed, was never answered or was answered by another version all notify.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.logging import get_logger
from src.core.models.fetch_command import FetchCommand, FetchCommandStatus
from src.core.models.process_command import ProcessCommand, ProcessCommandStatus
from src.core.models.watched_item import WatchedItem
from src.core.process_commands import UnsendableProcessCommand, create_comparison_command
from src.workers.pipeline import ExtractionOutcome, UpgradeVerdict, upgrade_in_question

logger = get_logger(__name__)


async def _previous_run(
    session: AsyncSession, watched_item: WatchedItem, fingerprint: str
) -> tuple[ProcessCommand, datetime | None] | None:
    """The item's newest applied check whose text was ``fingerprint``, with its
    blob's horizon.

    The newest, not the one that recorded the revision: the bytes can change
    while the text does not, and only the latest are what the page last was —
    and the likeliest to be still stored. ``SUCCEEDED`` leaves out superseded
    checks, and a comparison's own answer is about older bytes.
    """
    found = (
        await session.execute(
            select(ProcessCommand, FetchCommand.blob_expires_at)
            .join(FetchCommand, FetchCommand.command_id == ProcessCommand.fetch_command_id)
            .where(
                ProcessCommand.watched_item_id == watched_item.id,
                ProcessCommand.output_digest == fingerprint,
                # With the digest, the partial index's own predicate (#345).
                ProcessCommand.status == ProcessCommandStatus.COMPLETED,
                ProcessCommand.output_uri.is_not(None),
                ProcessCommand.compares_command_id.is_(None),
                FetchCommand.status == FetchCommandStatus.SUCCEEDED,
            )
            .order_by(FetchCommand.issued_at.desc())
            .limit(1)
        )
    ).first()
    return (found[0], found[1]) if found is not None else None


async def judge_upgrade(
    session: AsyncSession,
    watched_item: WatchedItem,
    row: ProcessCommand,
    outcome: ExtractionOutcome,
    *,
    now: datetime,
) -> UpgradeVerdict | ProcessCommand | None:
    """Decide ``row``'s move, or return the comparison that will.

    ``None``: nothing to decide, because the text did not move under a new
    extractor. A verdict: decided from what is stored. A ``ProcessCommand``: a
    comparison, added to the session for the caller to commit and publish.
    """
    previous = await upgrade_in_question(session, watched_item, outcome)
    if previous is None:
        return None
    found = await _previous_run(session, watched_item, previous.content_fingerprint)
    if found is None:
        return UpgradeVerdict.NO_PREVIOUS_RUN
    run, blob_expires_at = found
    if run.input_digest == row.input_digest:
        return UpgradeVerdict.SAME_BYTES
    # An unknown horizon is worth a try: the processor says if the blob is gone.
    if blob_expires_at is not None and blob_expires_at <= now:
        return UpgradeVerdict.PREVIOUS_BLOB_EXPIRED
    try:
        comparison = await create_comparison_command(session, row, run, now=now)
    except UnsendableProcessCommand as exc:
        # Both halves were sent once, so only a stricter co-core gets here.
        logger.warning(
            "comparison is unsendable — notifying without one",
            extra={"command_id": row.command_id, "error": str(exc)},
        )
        return UpgradeVerdict.COMPARISON_FAILED
    logger.info(
        "text moved under a new extractor — re-extracting the previous bytes",
        extra={
            "watched_item_id": str(watched_item.id),
            "command_id": row.command_id,
            "comparison_command_id": comparison.command_id,
            "previous_processor_version": watched_item.processor_version,
            "processor_version": outcome.processor_version,
        },
    )
    return comparison


async def comparison_verdict(
    session: AsyncSession,
    watched_item: WatchedItem,
    comparison: ProcessCommand,
    outcome: ExtractionOutcome,
) -> UpgradeVerdict | None:
    """What ``comparison``'s answer, or its silence, says about ``outcome``.

    ``None`` when the question has closed since it was asked; the apply then
    treats the outcome like any other.
    """
    previous = await upgrade_in_question(session, watched_item, outcome)
    if previous is None:
        return None
    if comparison.status != ProcessCommandStatus.COMPLETED:
        logger.warning(
            "comparison gave no verdict — notifying without one",
            extra={
                "command_id": comparison.command_id,
                "status": comparison.status,
                "failure_reason": comparison.failure_reason,
                "failure_detail": comparison.failure_detail,
            },
        )
        return UpgradeVerdict.COMPARISON_FAILED
    if comparison.processor_version != outcome.processor_version:
        # Deployed or rolled back while the comparison waited: the bytes and the
        # extractor both differ again, so even the new text proves nothing.
        logger.warning(
            "comparison was answered by another processor version — notifying without one",
            extra={
                "command_id": comparison.command_id,
                "processor_version": outcome.processor_version,
                "comparison_processor_version": comparison.processor_version,
            },
        )
        return UpgradeVerdict.COMPARISON_FAILED
    if comparison.empty:
        return UpgradeVerdict.BOTH_CHANGED
    if comparison.output_digest == outcome.content_fingerprint:
        return UpgradeVerdict.EXTRACTOR_ONLY
    if comparison.output_digest == previous.content_fingerprint:
        return UpgradeVerdict.PAGE_CHANGED
    return UpgradeVerdict.BOTH_CHANGED
