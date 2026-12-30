"""Tests for the history half of a check: ``apply_extraction_outcome``.

The processor extracts (#326, #350); these tests hand the comparison an
outcome as a ``content.derived`` fact reports it — baseline, cache hit (#293
renewal), change, and Option A.
"""

import hashlib
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from co_core.pure.models.changes import ChangeDetectedEmit
from sqlalchemy import select

from src.core.fetch_commands import create_fetch_command
from src.core.models.audit_log import AuditLog, EventType
from src.core.models.change_revision import ChangeRevision
from src.core.models.pending_archiver_sync import PendingArchiverSync
from src.core.models.pending_watch_event import PendingWatchEvent
from src.core.models.process_command import ProcessCommandStatus
from src.core.process_commands import create_process_command
from src.core.watch_events import enqueue_change_detected
from src.workers.pipeline import (
    BlobProvenance,
    ExtractionOutcome,
    UpgradeVerdict,
    WatchedItemResult,
    apply_extraction_outcome,
    upgrade_in_question,
)
from tests.conftest import make_watched_item

_SPEC_FULL_PAGE = {"schema_version": 1, "extraction": {"algorithm": "full_page"}}
SPEC_FP = "spec1:sha256:" + "11" * 32
VERSION = "0.19.7+1"
BASE_FP = "sha256:" + "aa" * 32
NEXT_FP = "sha256:" + "bb" * 32


def _outcome(fingerprint=BASE_FP, *, spec=SPEC_FP, version=VERSION) -> ExtractionOutcome:
    return ExtractionOutcome(
        content_fingerprint=fingerprint,
        content_size_bytes=10,
        schema_version=1,
        spec_fingerprint=spec,
        processor_version=version,
    )


# Provenance is required since the cutover — an observation Watcher cannot say
# where it came from has nothing to publish. Most tests do not care about the
# values, only that the comparison has some.
_BLOB = BlobProvenance(
    command_id="01KZMNQR9B5CQZ1CRGR1E393R6",
    blob_uri="gs://co-gcs-blobs/blobs/test.bin",
    source_media_type="text/html",
    blob_fingerprint="a" * 64,  # wire-required since co-core 0.40.0 (#408)
)


def _spy_fact():
    """Spy on the ``change_detected`` fact (#369) — what a detected change does
    since F3 (#376), where it used to dispatch."""
    return patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)


@pytest.mark.integration
class TestApplyExtractionOutcome:
    async def test_first_run_establishes_baseline_no_notification(self, db_session):
        """First run: ChangeRevision inserted, no CHANGE_DETECTED notification."""
        wi = await make_watched_item(db_session)
        wi.effective_url = "https://example.com"
        wi.source_specs = [{"schema_version": 1, "extraction": {"algorithm": "full_page"}}]
        await db_session.flush()

        with _spy_fact() as mock_dispatch:
            result = await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)

        assert isinstance(result, WatchedItemResult)
        assert result.baseline_established is True
        assert result.cache_hit is False
        assert result.changed is False
        mock_dispatch.assert_not_called()

        revs = (
            (
                await db_session.execute(
                    select(ChangeRevision).where(ChangeRevision.watched_item_id == wi.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(revs) == 1
        assert revs[0].content_fingerprint == BASE_FP

    async def test_same_fingerprint_is_cache_hit_no_new_revision(self, db_session):
        """Second run with same content: cache hit, no new ChangeRevision."""
        wi = await make_watched_item(db_session)
        wi.effective_url = "https://example.com"
        wi.source_specs = [{"schema_version": 1, "extraction": {"algorithm": "full_page"}}]
        await db_session.flush()

        # Establish baseline
        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)
        await db_session.flush()

        # Same content
        with _spy_fact() as mock_dispatch:
            result = await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)

        assert result.cache_hit is True
        assert result.changed is False
        mock_dispatch.assert_not_called()

        revs = (
            (
                await db_session.execute(
                    select(ChangeRevision).where(ChangeRevision.watched_item_id == wi.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(revs) == 1  # only the baseline

    async def test_changed_fingerprint_inserts_revision_and_stages_its_fact(self, db_session):
        """Content change: new ChangeRevision + one change_detected fact for the item."""
        wi = await make_watched_item(db_session)
        wi.effective_url = "https://example.com"
        wi.source_specs = [{"schema_version": 1, "extraction": {"algorithm": "full_page"}}]
        await db_session.flush()

        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)
        await db_session.flush()

        with _spy_fact() as mock_dispatch:
            result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=_BLOB)

        assert result.changed is True
        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.args[1] is wi

        revs = (
            (
                await db_session.execute(
                    select(ChangeRevision).where(ChangeRevision.watched_item_id == wi.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(revs) == 2

    async def test_change_updates_last_changed_at(self, db_session):
        """last_changed_at is set on WatchedItem when fingerprint changes."""
        wi = await make_watched_item(db_session)
        wi.effective_url = "https://example.com"
        wi.source_specs = [{"schema_version": 1, "extraction": {"algorithm": "full_page"}}]
        await db_session.flush()

        assert wi.last_changed_at is None
        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)
        assert wi.last_changed_at is None  # baseline: no change event

        before = datetime.now(UTC)
        await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=_BLOB)
        assert wi.last_changed_at is not None
        assert wi.last_changed_at >= before

    async def test_archiver_sync_enqueued_on_every_revision(self, db_session):
        """#251: every detected change enqueues a PendingArchiverSync — no guard.
        #367: so does the baseline.

        archiver_info_source_id is NOT NULL, so the old conditional could only
        ever drop a captured revision on the floor.
        """
        wi = await make_watched_item(db_session)
        wi.effective_url = "https://example.com"
        wi.source_specs = [{"schema_version": 1, "extraction": {"algorithm": "full_page"}}]
        await db_session.flush()

        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)
        await db_session.flush()
        result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=_BLOB)
        await db_session.flush()

        assert result.changed is True
        syncs = (
            (
                await db_session.execute(
                    select(PendingArchiverSync).where(PendingArchiverSync.watched_item_id == wi.id)
                )
            )
            .scalars()
            .all()
        )
        # One per revision: the baseline is announced too (#367).
        assert len(syncs) == 2
        # No scratch copy since the cutover: the row points at Replicator's blob.
        assert all(sync.blob_uri == _BLOB.blob_uri for sync in syncs)


@pytest.mark.integration
class TestRevisionExtractionIdentity:
    """#324: a revision records which spec and which processor produced it.

    Both were computed and discarded with the outbox row. The design's Option A
    reads them off the previous and current revisions to tell a spec-induced
    or processor-induced fingerprint move from a content change; NULL on a row
    written before this landed means *unknown* and triggers neither.
    """

    async def _revisions(self, db_session, wi):
        return (
            (
                await db_session.execute(
                    select(ChangeRevision)
                    .where(ChangeRevision.watched_item_id == wi.id)
                    .order_by(ChangeRevision.captured_at)
                )
            )
            .scalars()
            .all()
        )

    async def test_baseline_carries_spec_and_processor_identity(self, db_session):
        wi = await make_watched_item(db_session, source_specs=[_SPEC_FULL_PAGE])
        await db_session.flush()

        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)
        await db_session.flush()

        (baseline,) = await self._revisions(db_session, wi)
        assert baseline.spec_fingerprint == SPEC_FP
        assert baseline.processor_version == VERSION

    async def test_unknown_identity_stores_null_not_a_lost_revision(self, db_session):
        # The processor reports no spec identity when it cannot derive one; the
        # identity is a diagnostic, so the revision is still written — with
        # NULL, which Option A reads as unknown.
        wi = await make_watched_item(db_session, source_specs=[_SPEC_FULL_PAGE])
        await db_session.flush()

        await apply_extraction_outcome(
            db_session, wi, _outcome(BASE_FP, spec=None, version=None), blob=_BLOB
        )
        await db_session.flush()

        (baseline,) = await self._revisions(db_session, wi)
        assert baseline.spec_fingerprint is None
        assert baseline.processor_version is None


@pytest.mark.integration
class TestOutboxProvenance:
    """#253: the outbox row is the observation, so it carries where it came from."""

    async def test_every_revision_records_blob_provenance_and_spec_identity(self, db_session):
        wi = await make_watched_item(db_session)
        wi.effective_url = "https://example.com"
        wi.source_specs = [_SPEC_FULL_PAGE]
        await db_session.flush()

        blob = BlobProvenance(
            command_id="01J9ZZZZZZZZZZZZZZZZZZZZZZ",
            blob_uri="file:///var/lib/replicator/blobs/abc.bin",
            source_media_type="text/html",
            blob_expires_at=datetime(2026, 8, 16, tzinfo=UTC),
            blob_fingerprint="c" * 64,
        )

        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=blob)
        await db_session.flush()
        await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=blob)
        await db_session.flush()

        rows = (
            (
                await db_session.execute(
                    select(PendingArchiverSync).where(PendingArchiverSync.watched_item_id == wi.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2  # the baseline and the change (#367)
        for row in rows:
            assert row.command_id == blob.command_id
            assert row.blob_uri == blob.blob_uri
            assert row.source_media_type == "text/html"
            assert row.blob_expires_at == blob.blob_expires_at
            assert row.blob_fingerprint == blob.blob_fingerprint
            assert row.spec_fingerprint == SPEC_FP
            assert row.content_media_type == "text/plain; charset=utf-8"


# Two full fetches of the same bytes: Replicator re-references the blob on the
# second and publishes a fresh fact with a later horizon (replicator
# docs/STORAGE.md). Same URI, later expiry, new command. The digests differ on
# purpose: unchanged *extracted* text does not mean unchanged raw bytes, and
# Archiver pairs the digest with the URI it arrives beside (archiver#280), so a
# renewal that kept the old one would fail every persist (#329).
_FIRST_BLOB = BlobProvenance(
    command_id="01J9AAAAAAAAAAAAAAAAAAAAAA",
    blob_uri="gs://co-gcs-blobs/abc",
    source_media_type="text/html",
    blob_expires_at=datetime(2026, 9, 1, tzinfo=UTC),
    blob_fingerprint="f" * 64,
)
_RENEWED_BLOB = BlobProvenance(
    command_id="01J9BBBBBBBBBBBBBBBBBBBBBB",
    blob_uri="gs://co-gcs-blobs/abc",
    source_media_type="text/html",
    blob_expires_at=datetime(2026, 9, 8, tzinfo=UTC),
    blob_fingerprint="d" * 64,
)


@pytest.mark.integration
class TestBlobReferenceRenewal:
    """#293: an unchanged fingerprint re-announces the latest revision when a
    full fetch renews the blob reference behind it.

    Archiver's ``content_cache_expires_at`` for a pair froze at the first
    observation because this branch announced nothing, so a stable item became
    unreplicable once that horizon passed — while Replicator kept renewing the
    blob on every full re-fetch. The renewal is the same outbox row shape for
    the same ``ChangeRevision``; Archiver dedupes on the pair and moves the
    horizon forward-only (archiver#201), so the wire is unchanged.
    """

    async def _item(self, db_session):
        wi = await make_watched_item(db_session)
        wi.effective_url = "https://example.com"
        wi.source_specs = [_SPEC_FULL_PAGE]
        await db_session.flush()
        return wi

    async def _outbox_rows(self, db_session, wi) -> list[PendingArchiverSync]:
        # populate_existing: the renewal is a Core upsert, so an identity the
        # test loaded earlier must be re-read from the row, not the map.
        result = await db_session.execute(
            select(PendingArchiverSync)
            .where(PendingArchiverSync.watched_item_id == wi.id)
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def _revisions(self, db_session, wi) -> list[ChangeRevision]:
        result = await db_session.execute(
            select(ChangeRevision)
            .where(ChangeRevision.watched_item_id == wi.id)
            .order_by(ChangeRevision.captured_at.desc())
        )
        return list(result.scalars().all())

    async def _baseline_then_change(self, db_session, wi) -> None:
        """A baseline the drain has published (#367), then a change whose row
        is the only one queued."""
        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_FIRST_BLOB)
        await db_session.flush()
        for row in await self._outbox_rows(db_session, wi):
            await db_session.delete(row)
        await db_session.flush()
        await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=_FIRST_BLOB)

    async def test_cache_hit_after_a_change_re_announces_the_latest_revision(self, db_session):
        """The drained case: the change's row is gone, the renewal enqueues a new
        one for the same revision, carrying the fresh fact's provenance."""
        wi = await self._item(db_session)
        await self._baseline_then_change(db_session, wi)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        await db_session.delete(queued)  # the drain published it
        await db_session.flush()

        with _spy_fact() as mock_dispatch:
            result = await apply_extraction_outcome(
                db_session, wi, _outcome(NEXT_FP), blob=_RENEWED_BLOB
            )
        await db_session.flush()

        assert result.cache_hit is True
        assert result.changed is False
        assert result.renewal_enqueued is True
        mock_dispatch.assert_not_called()

        revs = await self._revisions(db_session, wi)
        assert len(revs) == 2  # a renewal is not a revision
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.change_revision_id == revs[0].id
        assert row.command_id == _RENEWED_BLOB.command_id
        assert row.blob_uri == _RENEWED_BLOB.blob_uri
        assert row.blob_expires_at == _RENEWED_BLOB.blob_expires_at
        assert row.blob_fingerprint == _RENEWED_BLOB.blob_fingerprint
        assert row.source_media_type == "text/html"
        assert row.content_media_type == "text/plain; charset=utf-8"
        assert row.spec_fingerprint == SPEC_FP
        assert row.dead_lettered_at is None

    async def test_first_run_announces_the_baseline(self, db_session):
        """#367: the baseline is an observation like any other. Archiver has no
        baseline concept — a source it never hears of is never persisted, and a
        stable source never reaches it at all — so the first run enqueues the
        baseline with this cycle's provenance."""
        wi = await self._item(db_session)

        result = await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_FIRST_BLOB)
        await db_session.flush()

        assert result.baseline_established is True
        (baseline,) = await self._revisions(db_session, wi)
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.change_revision_id == baseline.id
        assert row.command_id == _FIRST_BLOB.command_id
        assert row.blob_uri == _FIRST_BLOB.blob_uri
        assert row.blob_expires_at == _FIRST_BLOB.blob_expires_at
        assert row.blob_fingerprint == _FIRST_BLOB.blob_fingerprint
        assert row.source_media_type == "text/html"
        assert row.content_media_type == "text/plain; charset=utf-8"
        assert row.spec_fingerprint == SPEC_FP

    async def test_a_never_announced_baseline_is_announced_by_the_next_full_fetch(self, db_session):
        """#367 backfill: a baseline recorded before the first run announced it
        reaches Archiver on the item's next full fetch, under that cycle's fresh
        blob reference — never a replay of the original, long past Replicator's
        temp window."""
        wi = await self._item(db_session)
        legacy = ChangeRevision(
            watched_item_id=wi.id,
            content_fingerprint=BASE_FP,
            captured_at=datetime(2026, 6, 21, tzinfo=UTC),
            content_size_bytes=10,
            schema_version=1,
            spec_fingerprint=SPEC_FP,
            processor_version=VERSION,
        )
        db_session.add(legacy)
        await db_session.flush()
        assert await self._outbox_rows(db_session, wi) == []

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(BASE_FP), blob=_RENEWED_BLOB
        )
        await db_session.flush()

        assert result.cache_hit is True
        assert result.renewal_enqueued is True
        assert len(await self._revisions(db_session, wi)) == 1
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.change_revision_id == legacy.id
        assert row.command_id == _RENEWED_BLOB.command_id
        assert row.blob_expires_at == _RENEWED_BLOB.blob_expires_at
        assert row.blob_fingerprint == _RENEWED_BLOB.blob_fingerprint

    async def test_a_published_baseline_is_renewed_like_any_revision(self, db_session):
        """Once announced, the baseline is an ordinary revision to Archiver:
        a later full fetch of unchanged bytes refreshes its horizon (#293)."""
        wi = await self._item(db_session)
        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_FIRST_BLOB)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        await db_session.delete(queued)  # the drain published it
        await db_session.flush()

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(BASE_FP), blob=_RENEWED_BLOB
        )
        await db_session.flush()

        assert result.renewal_enqueued is True
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.command_id == _RENEWED_BLOB.command_id

    async def test_renewal_upserts_a_still_queued_row(self, db_session):
        """``change_revision_id`` is unique: a renewal of a row the drain has not
        published yet updates its provenance in place, never adds a second."""
        wi = await self._item(db_session)
        await self._baseline_then_change(db_session, wi)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        queued_id = queued.id

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(NEXT_FP), blob=_RENEWED_BLOB
        )
        await db_session.flush()

        assert result.renewal_enqueued is True
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.id == queued_id
        assert row.command_id == _RENEWED_BLOB.command_id
        assert row.blob_expires_at == _RENEWED_BLOB.blob_expires_at
        assert row.blob_fingerprint == _RENEWED_BLOB.blob_fingerprint
        assert row.next_attempt_at <= datetime.now(UTC)

    async def test_renewal_revives_a_dead_lettered_row(self, db_session):
        """Dead-lettering is for a payload that is unbuildable *from the row's
        values*; a renewal replaces those values, so the verdict no longer
        applies. The attempt history stays — it is still true."""
        wi = await self._item(db_session)
        await self._baseline_then_change(db_session, wi)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        queued.attempts = 1
        queued.last_error = "unbuildable_payload: ValidationError(...)"
        queued.dead_lettered_at = datetime.now(UTC)
        queued.next_attempt_at = datetime(2099, 1, 1, tzinfo=UTC)
        await db_session.flush()

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(NEXT_FP), blob=_RENEWED_BLOB
        )
        await db_session.flush()

        assert result.renewal_enqueued is True
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.dead_lettered_at is None
        assert row.last_error is None
        assert row.next_attempt_at <= datetime.now(UTC)
        assert row.attempts == 1
        assert row.blob_expires_at == _RENEWED_BLOB.blob_expires_at
        assert row.blob_fingerprint == _RENEWED_BLOB.blob_fingerprint

    async def test_an_unpublishable_reference_never_degrades_a_queued_row(self, db_session):
        """CR 1: the renewal is the only writer that can *overwrite* provenance.

        The change path can only ever create a row, so a wire-required field it
        lacks costs one observation that never existed. Here the same gap would
        replace a publishable row with one the drain dead-letters — a real
        revision lost to a refresh. Unreachable today (a command is unsendable
        without a URI, and the consumer writes ``media_type`` alongside it), so
        this pins the invariant rather than a live path.
        """
        wi = await self._item(db_session)
        await self._baseline_then_change(db_session, wi)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        queued_id = queued.id

        typeless = BlobProvenance(
            command_id=_RENEWED_BLOB.command_id,
            blob_uri=_RENEWED_BLOB.blob_uri,
            source_media_type=None,
            blob_expires_at=_RENEWED_BLOB.blob_expires_at,
        )
        result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=typeless)
        await db_session.flush()

        assert result.cache_hit is True
        assert result.renewal_enqueued is False
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.id == queued_id
        assert row.source_media_type == "text/html"
        assert row.blob_expires_at == _FIRST_BLOB.blob_expires_at
        assert row.blob_fingerprint == _FIRST_BLOB.blob_fingerprint  # the pair stays whole

    async def test_a_digestless_reference_never_degrades_a_queued_row(self, db_session):
        """#408: the raw digest is wire-required since co-core 0.40.0 (cannobserv#494).

        A renewal without one would swap a publishable row for one the drain
        dead-letters, the vector CR 1 closed for the other required fields.
        """
        wi = await self._item(db_session)
        await self._baseline_then_change(db_session, wi)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        queued_id = queued.id

        digestless = BlobProvenance(
            command_id=_RENEWED_BLOB.command_id,
            blob_uri=_RENEWED_BLOB.blob_uri,
            source_media_type=_RENEWED_BLOB.source_media_type,
            blob_expires_at=_RENEWED_BLOB.blob_expires_at,
            blob_fingerprint=None,
        )
        result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=digestless)
        await db_session.flush()

        assert result.renewal_enqueued is False
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.id == queued_id
        assert row.blob_fingerprint == _FIRST_BLOB.blob_fingerprint
        assert row.blob_expires_at == _FIRST_BLOB.blob_expires_at  # the pair stays whole

    @pytest.mark.parametrize(
        "digest",
        [
            "sha256:" + "d" * 64,
            "d" * 12,
            "D" * 64,
            # co-core 0.53.3 anchored ``FINGERPRINT_RE`` at the end of input
            # (cannobserv#782, #486): ``$`` used to pass a trailing newline.
            "d" * 64 + "\n",
        ],
    )
    async def test_an_off_spec_digest_never_degrades_a_queued_row(self, digest, db_session):
        """#408: present is not publishable. The Emit refuses anything but bare
        lowercase hex, so an off-spec digest dead-letters exactly as a null does;
        the guard treats it as missing rather than swapping a publishable row out.
        Guard and Emit share ``validate_fingerprint``, so they move together.
        """
        wi = await self._item(db_session)
        await self._baseline_then_change(db_session, wi)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        queued_id = queued.id

        off_spec = BlobProvenance(
            command_id=_RENEWED_BLOB.command_id,
            blob_uri=_RENEWED_BLOB.blob_uri,
            source_media_type=_RENEWED_BLOB.source_media_type,
            blob_expires_at=_RENEWED_BLOB.blob_expires_at,
            blob_fingerprint=digest,
        )
        result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=off_spec)
        await db_session.flush()

        assert result.renewal_enqueued is False
        (row,) = await self._outbox_rows(db_session, wi)
        assert row.id == queued_id
        assert row.blob_fingerprint == _FIRST_BLOB.blob_fingerprint
        assert row.blob_expires_at == _FIRST_BLOB.blob_expires_at

    async def test_an_unpublishable_reference_enqueues_nothing_when_drained(self, db_session):
        """The same guard with no row to protect: a renewal that could only
        dead-letter is not worth queueing."""
        wi = await self._item(db_session)
        await self._baseline_then_change(db_session, wi)
        await db_session.flush()
        (queued,) = await self._outbox_rows(db_session, wi)
        await db_session.delete(queued)
        await db_session.flush()

        uriless = BlobProvenance(
            command_id=_RENEWED_BLOB.command_id,
            blob_uri=None,
            source_media_type="text/html",
            blob_expires_at=_RENEWED_BLOB.blob_expires_at,
        )
        result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=uriless)
        await db_session.flush()

        assert result.renewal_enqueued is False
        assert await self._outbox_rows(db_session, wi) == []


def _address(text: bytes) -> str:
    return f"sha256:{hashlib.sha256(text).hexdigest()}"


async def _stored(db_session, wi, text: bytes) -> str:
    """A completed answer naming where the processor stored ``text``."""
    fetch = await create_fetch_command(db_session, wi, now=datetime.now(UTC))
    fetch.blob_uri, fetch.content_fingerprint = _BLOB.blob_uri, "61" * 32
    await db_session.flush()
    answered = await create_process_command(db_session, fetch, wi, now=datetime.now(UTC))
    answered.status = ProcessCommandStatus.COMPLETED
    answered.output_digest = _address(text)
    answered.output_uri = f"gs://co-gcs-processor/blobs/{hashlib.sha256(text).hexdigest()}.bin"
    answered.output_size_bytes = len(text)
    await db_session.flush()
    return answered.output_uri


@pytest.mark.integration
class TestOptionA:
    """D6: a fingerprint move the extractor caused is not a content change (#326)
    — and since #569, only a comparison's verdict can say it was the cause.

    The outcome is applied as the processor reports it (``apply_extraction_
    outcome``), so these tests hand it the identity fields directly. Spec
    identity is compared against the previous *revision*; processor identity
    against ``WatchedItem.processor_version`` read before the outcome moves it
    — an equal digest under a new version refreshes the item, never the
    revision, so the revision's own version can be stale.
    """

    OTHER_SPEC_FP = "spec1:sha256:" + "22" * 32

    async def _baselined(self, db_session, **outcome_kwargs):
        wi = await make_watched_item(db_session, source_specs=[_SPEC_FULL_PAGE])
        await db_session.flush()
        await apply_extraction_outcome(
            db_session, wi, _outcome(BASE_FP, **outcome_kwargs), blob=_BLOB
        )
        await db_session.flush()
        return wi

    async def _revisions(self, db_session, wi):
        stmt = (
            select(ChangeRevision)
            .where(ChangeRevision.watched_item_id == wi.id)
            .order_by(ChangeRevision.captured_at)
        )
        return list((await db_session.execute(stmt)).scalars().all())

    async def _rebaselined_audits(self, db_session, wi):
        stmt = select(AuditLog).where(
            AuditLog.event_type == EventType.CHECK_REBASELINED,
            AuditLog.payload["watched_item_id"].astext == str(wi.id),
        )
        return list((await db_session.execute(stmt)).scalars().all())

    async def test_baseline_records_the_items_processor_version(self, db_session):
        wi = await self._baselined(db_session)
        assert wi.processor_version == "0.19.7+1"

    @pytest.mark.parametrize("verdict", [UpgradeVerdict.SAME_BYTES, UpgradeVerdict.EXTRACTOR_ONLY])
    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_a_move_the_extractor_caused_re_baselines_silently(
        self, dispatch, db_session, verdict
    ):
        wi = await self._baselined(db_session)
        before = wi.last_changed_at

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(NEXT_FP, version="0.20.0+1"), blob=_BLOB, upgrade=verdict
        )
        await db_session.flush()

        assert result.rebaselined is True
        assert result.changed is False
        dispatch.assert_not_called()
        _baseline, rebaseline = await self._revisions(db_session, wi)
        assert rebaseline.content_fingerprint == NEXT_FP
        assert rebaseline.processor_version == "0.20.0+1"
        assert wi.processor_version == "0.20.0+1"
        # Not a content change: the item's change clock does not move.
        assert wi.last_changed_at == before
        (event,) = await self._rebaselined_audits(db_session, wi)
        assert event.payload["previous_processor_version"] == "0.19.7+1"
        assert event.payload["processor_version"] == "0.20.0+1"
        assert event.payload["change_revision_id"] == str(rebaseline.id)
        assert event.payload["verdict"] == verdict.value
        assert result.upgrade_verdict is verdict

    @pytest.mark.parametrize(
        "verdict",
        [
            None,
            UpgradeVerdict.PAGE_CHANGED,
            UpgradeVerdict.BOTH_CHANGED,
            UpgradeVerdict.NO_PREVIOUS_RUN,
            UpgradeVerdict.PREVIOUS_BLOB_EXPIRED,
            UpgradeVerdict.COMPARISON_FAILED,
        ],
    )
    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_any_other_move_on_an_upgrade_notifies_unlabelled(
        self, dispatch, db_session, verdict
    ):
        """#569: a real change that lands on an upgrade is a change, and one
        nobody could compare is treated as one — a missed change is the defect."""
        wi = await self._baselined(db_session)

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(NEXT_FP, version="0.20.0+1"), blob=_BLOB, upgrade=verdict
        )
        await db_session.flush()

        assert result.changed is True
        assert result.rebaselined is False
        assert result.upgrade_verdict is verdict
        dispatch.assert_called_once()
        assert dispatch.call_args.kwargs["extraction_changed"] is None
        assert wi.last_changed_at is not None
        assert wi.processor_version == "0.20.0+1"
        assert await self._rebaselined_audits(db_session, wi) == []

    async def test_the_question_is_open_only_for_a_move_under_a_new_extractor(self, db_session):
        """Asked before anything is written, so it must leave the item as it was."""
        wi = await self._baselined(db_session)

        moved = await upgrade_in_question(db_session, wi, _outcome(NEXT_FP, version="0.20.0+1"))

        assert moved is not None and moved.content_fingerprint == BASE_FP
        assert wi.processor_version == VERSION
        for settled in (
            _outcome(NEXT_FP),  # an ordinary change
            _outcome(BASE_FP, version="0.20.0+1"),  # the text did not move
            _outcome(NEXT_FP, spec=self.OTHER_SPEC_FP, version="0.20.0+1"),  # the spec wins
            _outcome(NEXT_FP, version=None),  # unknown triggers nothing
        ):
            assert await upgrade_in_question(db_session, wi, settled) is None

    async def test_a_first_run_asks_nothing(self, db_session):
        wi = await make_watched_item(db_session, source_specs=[_SPEC_FULL_PAGE])
        wi.processor_version = VERSION
        assert await upgrade_in_question(db_session, wi, _outcome(version="0.20.0+1")) is None

    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_a_re_baseline_is_still_announced_to_archiver(self, _dispatch, db_session):
        # The derived text moved, so the registry's record of it must move too;
        # only the notification is withheld.
        wi = await self._baselined(db_session)
        await apply_extraction_outcome(
            db_session,
            wi,
            _outcome(NEXT_FP, version="0.20.0+1"),
            blob=_BLOB,
            upgrade=UpgradeVerdict.EXTRACTOR_ONLY,
        )
        await db_session.flush()
        _baseline, rebaseline = await self._revisions(db_session, wi)
        stmt = select(PendingArchiverSync).where(
            PendingArchiverSync.change_revision_id == rebaseline.id
        )
        assert (await db_session.execute(stmt)).scalar_one_or_none() is not None

    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_a_spec_change_notifies_with_a_label(self, dispatch, db_session):
        wi = await self._baselined(db_session)

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(NEXT_FP, spec=self.OTHER_SPEC_FP), blob=_BLOB
        )

        assert result.changed is True
        assert dispatch.call_args.kwargs["extraction_changed"] == "spec"

    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_a_spec_change_beside_a_processor_change_still_notifies(
        self, dispatch, db_session
    ):
        # Re-baselining here would let a spec edit mask a coincident page change.
        wi = await self._baselined(db_session)

        result = await apply_extraction_outcome(
            db_session,
            wi,
            _outcome(NEXT_FP, spec=self.OTHER_SPEC_FP, version="0.20.0+1"),
            blob=_BLOB,
        )

        assert result.changed is True
        assert dispatch.call_args.kwargs["extraction_changed"] == "spec"
        assert await self._rebaselined_audits(db_session, wi) == []

    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_a_content_change_carries_no_label(self, dispatch, db_session):
        wi = await self._baselined(db_session)

        result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=_BLOB)

        assert result.changed is True
        assert dispatch.call_args.kwargs["extraction_changed"] is None

    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_unknown_identity_triggers_neither(self, dispatch, db_session):
        # NULL on either side means unknown: notify as before Option A.
        wi = await self._baselined(db_session, spec=None)
        wi.processor_version = None

        result = await apply_extraction_outcome(
            db_session,
            wi,
            _outcome(NEXT_FP, spec=self.OTHER_SPEC_FP, version="0.20.0+1"),
            blob=_BLOB,
        )

        assert result.changed is True
        assert dispatch.call_args.kwargs["extraction_changed"] is None

    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_an_equal_digest_refreshes_the_items_version_only(self, dispatch, db_session):
        wi = await self._baselined(db_session)

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(BASE_FP, version="0.20.0+1"), blob=_BLOB
        )
        await db_session.flush()

        assert result.cache_hit is True
        assert wi.processor_version == "0.20.0+1"
        (baseline,) = await self._revisions(db_session, wi)
        # The revision records what wrote it; it is never rewritten.
        assert baseline.processor_version == "0.19.7+1"

    @patch("src.workers.pipeline.enqueue_change_detected", wraps=enqueue_change_detected)
    async def test_the_comparison_base_is_the_item_not_the_revision(self, dispatch, db_session):
        # After a refresh the revision still says 0.19.7+1. A change under the
        # version the item already knows is content, not the upgrade.
        wi = await self._baselined(db_session)
        await apply_extraction_outcome(
            db_session, wi, _outcome(BASE_FP, version="0.20.0+1"), blob=_BLOB
        )
        await db_session.flush()

        result = await apply_extraction_outcome(
            db_session, wi, _outcome(NEXT_FP, version="0.20.0+1"), blob=_BLOB
        )

        assert result.changed is True
        assert result.rebaselined is False
        dispatch.assert_called_once()


@pytest.mark.integration
class TestChangeFact:
    """#369: a detected change stages exactly one ``change_detected`` fact in
    the session that records it, and nothing else this function decides does —
    a baseline, a cache hit (#293 renewal) and an Option A re-baseline are not
    changes in the content (cannobserv ``docs/change_bus/watch.md``)."""

    CURRENT_URI = "gs://co-gcs-processor/blobs/current.bin"
    OTHER_SPEC_FP = "spec1:sha256:" + "22" * 32

    async def _baselined(self, db_session, **outcome_kwargs):
        wi = await make_watched_item(db_session, source_specs=[_SPEC_FULL_PAGE])
        await apply_extraction_outcome(
            db_session, wi, _outcome(BASE_FP, **outcome_kwargs), blob=_BLOB
        )
        await db_session.flush()
        return wi

    async def _facts(self, db_session) -> list[PendingWatchEvent]:
        await db_session.flush()
        stmt = select(PendingWatchEvent).order_by(PendingWatchEvent.id)
        return list((await db_session.execute(stmt)).scalars().all())

    def _changed(self, fingerprint=NEXT_FP, **kwargs) -> ExtractionOutcome:
        outcome = _outcome(fingerprint, **kwargs)
        outcome.text_uri = self.CURRENT_URI
        return outcome

    async def test_a_baseline_stages_nothing(self, db_session):
        await self._baselined(db_session)
        assert await self._facts(db_session) == []

    async def test_a_cache_hit_renewal_stages_nothing(self, db_session):
        wi = await self._baselined(db_session)

        result = await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)

        assert result.renewal_enqueued is True
        assert await self._facts(db_session) == []

    async def test_a_re_baseline_stages_nothing(self, db_session):
        wi = await self._baselined(db_session)

        result = await apply_extraction_outcome(
            db_session,
            wi,
            self._changed(version="0.20.0+1"),
            blob=_BLOB,
            upgrade=UpgradeVerdict.EXTRACTOR_ONLY,
        )

        assert result.rebaselined is True
        assert await self._facts(db_session) == []

    async def test_a_change_stages_one_fact_in_the_session(self, db_session):
        wi = await self._baselined(db_session)

        await apply_extraction_outcome(db_session, wi, self._changed(), blob=_BLOB)

        [row] = [r for r in db_session.new if isinstance(r, PendingWatchEvent)]
        emit = ChangeDetectedEmit.model_validate(row.payload)
        assert emit.info_item_id == str(wi.archiver_info_item_id)
        assert emit.info_source_id == str(wi.archiver_info_source_id)
        assert (emit.previous_fingerprint, emit.current_fingerprint) == (BASE_FP, NEXT_FP)
        assert emit.current_text_uri == self.CURRENT_URI
        assert emit.occurred_at == wi.last_changed_at
        assert emit.extraction_changed is None
        assert emit.previous_changed_at is None  # the item's first change

    async def test_the_previous_text_is_located_through_process_commands(self, db_session):
        previous = b"Hello world"
        wi = await make_watched_item(db_session, source_specs=[_SPEC_FULL_PAGE])
        await apply_extraction_outcome(db_session, wi, _outcome(_address(previous)), blob=_BLOB)
        stored_uri = await _stored(db_session, wi, previous)

        await apply_extraction_outcome(db_session, wi, self._changed(), blob=_BLOB)

        [row] = await self._facts(db_session)
        assert row.payload["previous_text_uri"] == stored_uri

    async def test_a_previous_text_never_stored_is_null(self, db_session):
        wi = await self._baselined(db_session)

        await apply_extraction_outcome(db_session, wi, self._changed(), blob=_BLOB)

        [row] = await self._facts(db_session)
        assert row.payload["previous_text_uri"] is None

    async def test_a_spec_change_is_labelled(self, db_session):
        wi = await self._baselined(db_session)

        await apply_extraction_outcome(
            db_session, wi, self._changed(spec=self.OTHER_SPEC_FP), blob=_BLOB
        )

        [row] = await self._facts(db_session)
        assert row.payload["extraction_changed"] == "spec"

    async def test_a_later_change_names_the_one_before_it(self, db_session):
        wi = await self._baselined(db_session)
        await apply_extraction_outcome(db_session, wi, self._changed(), blob=_BLOB)
        first_change = wi.last_changed_at

        await apply_extraction_outcome(
            db_session, wi, self._changed("sha256:" + "cc" * 32), blob=_BLOB
        )

        _first, second = await self._facts(db_session)
        assert ChangeDetectedEmit.model_validate(second.payload).previous_changed_at == (
            first_change
        )


@pytest.mark.integration
class TestNoDispatch:
    """#376 part 2: a detected change sends nothing. Archiver notifies from the
    ``change_detected`` fact staged beside the revision (#369), so the change
    writes its revision and its fact, and no ``notification.dispatched`` (the
    string spelled here: its constant went with #380)."""

    async def test_a_change_stages_its_fact_and_sends_nothing(self, db_session):
        wi = await make_watched_item(db_session, source_specs=[_SPEC_FULL_PAGE])
        await apply_extraction_outcome(db_session, wi, _outcome(BASE_FP), blob=_BLOB)
        await db_session.flush()

        result = await apply_extraction_outcome(db_session, wi, _outcome(NEXT_FP), blob=_BLOB)
        await db_session.flush()

        assert result.changed is True
        facts = (await db_session.execute(select(PendingWatchEvent))).scalars().all()
        assert [f.event_type for f in facts] == ["change_detected"]
        dispatched = select(AuditLog).where(AuditLog.event_type == "notification.dispatched")
        assert (await db_session.execute(dispatched)).scalars().all() == []

    def test_the_result_counts_no_notifications(self):
        assert not hasattr(WatchedItemResult(), "notifications_dispatched")
