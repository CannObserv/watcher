"""Tests for apply_fetch_blob / apply_fetch_failure / reap_fetch_commands (#241 step 2).

The apply path must leave the SAME bookkeeping the retired local fetch path
left — health, ``last_checked_at``, check audits, error surfacing — and must be
safe under the bus's actual delivery semantics: duplicates (status guard), no
ordering (supersession guard). A blob fact never decides a check: it hands the
check to the processor, whose derived fact closes it (#326, #350).
"""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from co_core.pure.models.changes import WatchErrorEmit, WatchRecoveredEmit
from sqlalchemy import select

import src.workers.fetch_commands as fc_mod
import src.workers.process_issue as pi_mod
from src.core.fetch_commands import create_fetch_command, get_open_command
from src.core.models.audit_log import AuditLog, EventType
from src.core.models.change_revision import ChangeRevision
from src.core.models.fetch_command import (
    FETCH_POLICY_UNSENDABLE_REASON,
    OPEN_STATUSES,
    FetchCommand,
    FetchCommandStatus,
)
from src.core.models.pending_archiver_sync import PendingArchiverSync
from src.core.models.pending_watch_event import PendingWatchEvent
from src.core.models.process_command import ProcessCommand, ProcessCommandStatus
from src.core.models.watched_item import WatchedItem, WatchHealthStatus
from src.core.validators import CONDITIONAL_GET_ENV, validator_source_key
from src.workers.fetch_commands import (
    apply_fetch_blob,
    apply_fetch_failure,
    apply_fetch_not_modified,
    reap_fetch_commands,
    reissue_fetch_command,
)
from tests.conftest import make_watched_item
from tests.workers.watch_event_helpers import log_commits

pytestmark = pytest.mark.integration

NOW = datetime(2026, 8, 6, 17, 30, 0, tzinfo=UTC)
SPECS = [{"extraction": {"algorithm": "full_page"}, "schema_version": 1}]


def _mock_session_factory(db_session):
    @asynccontextmanager
    async def _ctx():
        yield db_session

    factory = MagicMock()
    factory.return_value = _ctx()
    return factory


def _wire(db_session, monkeypatch) -> None:
    monkeypatch.setattr(fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session))


async def _row_with_fact(db_session, *, specs=SPECS, **fact_over):
    """An in-flight command whose blob fact has landed. Nothing exists at the
    URI: Watcher never reads a raw blob, and a read would raise."""
    wi = await make_watched_item(
        db_session, primary_url="https://lcb.wa.gov/notices", source_specs=specs
    )
    row = await create_fetch_command(db_session, wi, now=NOW)
    row.status = FetchCommandStatus.IN_FLIGHT
    row.published_at = NOW
    row.blob_uri = "gs://co-gcs-blobs/blobs/never-read.bin"
    row.fact_at = NOW
    row.content_fingerprint = "ab" * 32
    for key, value in fact_over.items():
        setattr(row, key, value)
    await db_session.flush()
    return wi, row


async def _audit_events(db_session, event_type) -> list[AuditLog]:
    stmt = select(AuditLog).where(AuditLog.event_type == event_type)
    return list((await db_session.execute(stmt)).scalars().all())


async def _process_rows(db_session, fetch_row) -> list[ProcessCommand]:
    stmt = select(ProcessCommand).where(ProcessCommand.fetch_command_id == fetch_row.command_id)
    return list((await db_session.execute(stmt)).scalars().all())


class TestApplyFetchBlob:
    """The blob fact no longer decides (#326): Watcher reads no raw blob and
    extracts nothing. The apply records what the fetch fact itself says, moves
    the row to ``PROCESSING`` — still open, so nothing is issued behind it — and
    hands spec[0] to the processor. The derived fact closes the check
    (``apply_process_fact``).
    """

    async def test_hands_spec_zero_to_the_processor(self, db_session, monkeypatch):
        wi, row = await _row_with_fact(db_session, reissue_count=1)
        _wire(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        result = await apply_fetch_blob(row.command_id, bus_client=client)

        (command,) = await _process_rows(db_session, row)
        assert result == {"processing": command.command_id}
        assert row.status == FetchCommandStatus.PROCESSING
        assert row.applied_at is None
        assert command.status == ProcessCommandStatus.IN_FLIGHT
        assert command.spec_index == 0
        assert command.input_digest == row.content_fingerprint
        assert command.reissue_count == 1  # the lineage spans both legs
        assert await client.xlen("content.process") == 1

    async def test_the_check_stays_open_until_the_derived_fact(self, db_session, monkeypatch):
        wi, row = await _row_with_fact(db_session)
        _wire(db_session, monkeypatch)

        await apply_fetch_blob(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert await get_open_command(db_session, wi.id) is row
        # Health and the check clock belong to the outcome, which is not in yet.
        assert wi.health_status == WatchHealthStatus.UNKNOWN
        assert wi.last_checked_at is None
        assert wi.last_observed_at is None
        assert await _audit_events(db_session, EventType.CHECK_SNAPSHOT_CREATED) == []

    async def test_records_the_fetch_but_not_yet_the_validators(self, db_session, monkeypatch):
        # Bytes arrived — that is the fetch fact's to say. The pair is stored
        # with the outcome it vouches for, keyed to the extractor that produced
        # it, when the derived fact closes the row.
        wi, row = await _row_with_fact(
            db_session, etag='"v2"', blob_expires_at=NOW + timedelta(days=7)
        )
        _wire(db_session, monkeypatch)

        await apply_fetch_blob(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert wi.last_full_fetch_at is not None
        assert wi.blob_expires_at == NOW + timedelta(days=7)
        assert wi.etag is None
        assert wi.validator_source_key is None

    async def test_a_duplicate_defer_is_a_no_op(self, db_session, monkeypatch):
        _, row = await _row_with_fact(db_session)
        _wire(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        await apply_fetch_blob(row.command_id, bus_client=client)
        second = await apply_fetch_blob(row.command_id, bus_client=client)

        assert second == {"skipped": True, "reason": "status_processing"}
        assert len(await _process_rows(db_session, row)) == 1

    async def test_out_of_order_apply_is_superseded(self, db_session, monkeypatch):
        # A reaper re-issue racing a recovered original: the newer command
        # applied first; the older must not flap the fingerprint A→B→A, nor
        # overwrite the validators the newer one stored (MUST-5).
        wi, older = await _row_with_fact(db_session, etag='W/"old"')
        newer = await create_fetch_command(
            db_session, wi, now=NOW + timedelta(minutes=5), intent_id=older.intent_id
        )
        newer.status = FetchCommandStatus.SUCCEEDED
        newer.applied_at = NOW + timedelta(minutes=6)
        wi.etag = 'W/"new"'
        await db_session.flush()
        _wire(db_session, monkeypatch)

        result = await apply_fetch_blob(older.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert result == {"skipped": True, "reason": "superseded"}
        assert older.status == FetchCommandStatus.SUPERSEDED
        assert await _process_rows(db_session, older) == []
        assert wi.etag == 'W/"new"'

    async def test_seeds_media_type_from_raw_header_once(self, db_session, monkeypatch):
        wi, row = await _row_with_fact(
            db_session, content_type_raw="application/pdf; charset=binary"
        )
        assert wi.content_media_type is None
        _wire(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        await apply_fetch_blob(row.command_id, bus_client=client)
        assert wi.content_media_type == "application/pdf; charset=binary"
        # The command dispatches on the seeded essence.
        (command,) = await _process_rows(db_session, row)
        assert command.media_type == "application/pdf"

        # Never clobbered on a later apply.
        wi.content_media_type = "operator/override"
        another = await create_fetch_command(db_session, wi, now=NOW + timedelta(minutes=9))
        another.status = FetchCommandStatus.IN_FLIGHT
        another.blob_uri = row.blob_uri
        another.content_fingerprint = "cd" * 32
        another.content_type_raw = "text/html"
        await db_session.flush()
        await apply_fetch_blob(another.command_id, bus_client=client)
        assert wi.content_media_type == "operator/override"

    async def test_absent_raw_header_leaves_media_type_unset(self, db_session, monkeypatch):
        """A fact with no ``content_type_raw`` must not write an empty seed (#168)."""
        wi, row = await _row_with_fact(db_session, content_type_raw=None)
        _wire(db_session, monkeypatch)

        await apply_fetch_blob(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert wi.content_media_type is None

    async def test_a_specless_item_fails_at_once(self, db_session, monkeypatch):
        # Nothing to send (#260): the extraction-failure path, without a
        # round trip — and the row closes, so the gate lifts.
        wi, row = await _row_with_fact(db_session, specs=[])
        _wire(db_session, monkeypatch)

        result = await apply_fetch_blob(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert result == {"error": "extraction_failed"}
        assert row.status == FetchCommandStatus.FAILED
        assert row.failure_reason == "processing_failed"
        assert "source_specs" in row.failure_detail
        assert wi.health_status == WatchHealthStatus.ERROR
        assert wi.last_observed_at is None  # #258: nothing was verified
        assert await _process_rows(db_session, row) == []
        (event,) = await _audit_events(db_session, EventType.CHECK_EXTRACTION_FAILED)
        assert event.payload["reason"] == "processing_failed"

    async def test_a_publish_failure_leaves_both_rows_for_the_sweep(self, db_session, monkeypatch):
        _, row = await _row_with_fact(db_session)
        _wire(db_session, monkeypatch)

        async def _down(*args, **kwargs):
            raise ConnectionError("broker down")

        monkeypatch.setattr(pi_mod, "publish_process_command", _down)

        await apply_fetch_blob(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        (command,) = await _process_rows(db_session, row)
        assert command.status == ProcessCommandStatus.PENDING_PUBLISH
        assert row.status == FetchCommandStatus.PROCESSING

    async def test_redirect_divergence_is_audited_only(self, db_session, monkeypatch):
        wi, row = await _row_with_fact(db_session, final_url="https://lcb.wa.gov/moved-here")
        original_url = wi.effective_url
        _wire(db_session, monkeypatch)

        await apply_fetch_blob(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        events = await _audit_events(db_session, EventType.CHECK_REDIRECT_OBSERVED)
        assert len(events) == 1
        assert events[0].payload["final_url"] == "https://lcb.wa.gov/moved-here"
        # Audit only, whatever the item's health: Archiver is authoritative
        # for effective_url (the PROBING exception went with #380).
        assert wi.effective_url == original_url

    async def test_a_first_fact_redirect_moves_nothing(self, db_session, monkeypatch):
        """An item's first fact (UNKNOWN health) is no longer its probe: the
        redirect is audited and the item keeps its URL and domain (#380)."""
        wi, row = await _row_with_fact(db_session, final_url="https://www.lcb.wa.gov/notices")
        wi.health_status = WatchHealthStatus.UNKNOWN
        original = (wi.effective_url, wi.domain_name)
        await db_session.flush()
        _wire(db_session, monkeypatch)

        await apply_fetch_blob(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert (wi.effective_url, wi.domain_name) == original
        events = await _audit_events(db_session, EventType.CHECK_REDIRECT_OBSERVED)
        assert len(events) == 1


class TestApplyFetchFailure:
    async def test_surfaces_error_health_and_audit(self, db_session, monkeypatch):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = "http_status"
        row.status_code = 404
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        result = await apply_fetch_failure(row.command_id)

        assert result == {"applied": True, "reason": "http_status"}
        assert wi.health_status == WatchHealthStatus.ERROR
        assert wi.last_checked_at is not None
        assert row.applied_at is not None
        events = await _audit_events(db_session, EventType.CHECK_FETCH_FAILED)
        assert len(events) == 1
        assert events[0].payload["reason"] == "http_status"
        assert events[0].payload["status_code"] == 404

    async def test_idempotent_once_applied(self, db_session, monkeypatch):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = "http_status"
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_failure(row.command_id)
        second = await apply_fetch_failure(row.command_id)

        assert second == {"skipped": True, "reason": "already_applied"}
        assert len(await _audit_events(db_session, EventType.CHECK_FETCH_FAILED)) == 1

    async def test_an_unrecognised_reason_journals_generically(self, db_session, monkeypatch):
        """A token this code has never heard of takes the plain failure path.

        The apply branches on exactly one token (``invalid_request_options``,
        which clears validators). Everything else is journalled verbatim, so a
        producer adding a reason — CannObserv/replicator#95's destination guard
        is the live one (watcher#304) — needs no change here. Pinned because the
        failure mode is silent: a token accidentally routed through the
        validator-clearing branch would buy a full re-fetch on every occurrence.
        """
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.etag = 'W/"v7"'
        wi.last_modified = "Wed, 13 Aug 2026 10:00:00 GMT"
        wi.validator_source_key = "sha256:whatever"
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = "token_from_a_newer_producer"
        row.failure_detail = "refused before the request was issued"
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        result = await apply_fetch_failure(row.command_id)

        assert result == {"applied": True, "reason": "token_from_a_newer_producer"}
        assert wi.health_status == WatchHealthStatus.ERROR
        assert wi.last_checked_at is not None
        events = await _audit_events(db_session, EventType.CHECK_FETCH_FAILED)
        assert len(events) == 1
        assert events[0].payload["reason"] == "token_from_a_newer_producer"
        # Absent status_code stays absent rather than arriving as a null key:
        # the guard-style refusals never reach an origin, so there is none.
        assert "status_code" not in events[0].payload
        # Says nothing about our validators — only the one token may clear them.
        assert wi.etag == 'W/"v7"'
        assert wi.last_modified == "Wed, 13 Aug 2026 10:00:00 GMT"
        assert wi.validator_source_key == "sha256:whatever"


class TestApplyFetchNotModified:
    """#249 part 1: a 304 is a successful check that found no change.

    The trap this closes: routed to ``apply_fetch_failure`` it would set ERROR
    health, write ``CHECK_FETCH_FAILED``, and fire one ``WATCH_ERROR`` — on
    *every* successful no-change check, for the most useful answer an origin
    can give.
    """

    async def _not_modified_row(self, db_session, **wi_kwargs):
        wi = await make_watched_item(
            db_session, primary_url="https://lcb.wa.gov/notices", **wi_kwargs
        )
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.NOT_MODIFIED
        row.status_code = 304
        row.fact_at = NOW
        await db_session.flush()
        return wi, row

    async def _facts(self, db_session) -> list[str]:
        stmt = select(PendingWatchEvent).order_by(PendingWatchEvent.id)
        return [r.event_type for r in (await db_session.execute(stmt)).scalars().all()]

    async def test_records_an_unchanged_check_with_ok_health(self, db_session, monkeypatch):
        wi, row = await self._not_modified_row(db_session)
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        result = await apply_fetch_not_modified(row.command_id)

        assert result == {"applied": True, "not_modified": True}
        assert wi.health_status == WatchHealthStatus.OK
        assert wi.last_checked_at is not None
        # A 304 IS an observation: the origin asserted its bytes are current.
        assert wi.last_observed_at is not None
        assert row.applied_at is not None
        assert row.status == FetchCommandStatus.NOT_MODIFIED
        # No bytes → nothing goes to the processor.
        assert (await db_session.execute(select(ProcessCommand))).scalars().all() == []
        # …and nothing reached the outbox. Trivial before #293, when "unchanged"
        # meant "no row" everywhere; now a full-fetch cache hit CAN enqueue one,
        # so this is a live distinction rather than a restatement of the line
        # above (CR 5). Pinned on the outcome, not on the stub.
        queued = (await db_session.execute(select(PendingArchiverSync))).scalars().all()
        assert queued == []
        # No watch_error fact, and no edge at all on a steady OK item.
        assert await self._facts(db_session) == []

    async def test_audits_as_checked_unchanged_never_as_a_fetch_failure(
        self, db_session, monkeypatch
    ):
        _, row = await self._not_modified_row(db_session)
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_not_modified(row.command_id)

        assert await _audit_events(db_session, EventType.CHECK_FETCH_FAILED) == []
        assert await _audit_events(db_session, EventType.CHECK_SNAPSHOT_CREATED) == []
        events = await _audit_events(db_session, EventType.CHECK_NO_CHANGE)
        assert len(events) == 1
        assert events[0].payload["changed"] is False
        assert events[0].payload["baseline"] is False
        # Distinguishable from an unchanged *extraction* in the audit trail.
        assert events[0].payload["source"] == "not_modified"

    async def test_error_item_recovers(self, db_session, monkeypatch):
        wi, row = await self._not_modified_row(db_session)
        wi.health_status = WatchHealthStatus.ERROR
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_not_modified(row.command_id)

        assert wi.health_status == WatchHealthStatus.OK
        assert await self._facts(db_session) == ["watch_recovered"]

    async def test_idempotent_once_applied(self, db_session, monkeypatch):
        _, row = await self._not_modified_row(db_session)
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_not_modified(row.command_id)
        second = await apply_fetch_not_modified(row.command_id)

        assert second == {"skipped": True, "reason": "already_applied"}
        assert len(await _audit_events(db_session, EventType.CHECK_NO_CHANGE)) == 1

    async def test_unknown_command_is_a_noop(self, db_session, monkeypatch):
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )
        result = await apply_fetch_not_modified("01UNKNOWNCOMMANDIDXXXXXXXX")
        assert result == {"skipped": True, "reason": "unknown_command"}

    async def test_deleted_watched_item_is_a_noop(self, db_session, monkeypatch):
        wi, row = await self._not_modified_row(db_session)
        await db_session.delete(wi)
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )
        result = await apply_fetch_not_modified(row.command_id)
        assert result == {"skipped": True, "reason": "watched_item_gone"}


class TestNotModifiedStatusContract:
    """The two status readers the new member has to satisfy (#249)."""

    async def test_not_modified_is_not_an_open_command(self, db_session):
        # The scheduling gate: a 304 closes the command, so the item must be
        # free to be checked again on its next tick.
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.NOT_MODIFIED
        await db_session.flush()

        assert FetchCommandStatus.NOT_MODIFIED not in OPEN_STATUSES
        assert await get_open_command(db_session, wi.id) is None

    async def test_reaper_leaves_a_not_modified_row_alone(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.NOT_MODIFIED
        row.published_at = datetime.now(UTC) - timedelta(minutes=60)
        await db_session.flush()

        client = fakeredis.FakeAsyncRedis()
        result = await reap_fetch_commands(session=db_session, bus_client=client)

        assert result == {"reissued": 0, "capped": 0, "reapplied": 0}
        assert row.status == FetchCommandStatus.NOT_MODIFIED


class TestReapFetchCommands:
    async def _stalled_row(self, db_session, *, age_minutes=60, reissue_count=0):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW, reissue_count=reissue_count)
        row.status = FetchCommandStatus.IN_FLIGHT
        row.published_at = datetime.now(UTC) - timedelta(minutes=age_minutes)
        await db_session.flush()
        return wi, row

    async def test_stalled_command_is_expired_and_reissued(self, db_session):
        wi, row = await self._stalled_row(db_session)
        client = fakeredis.FakeAsyncRedis()

        result = await reap_fetch_commands(session=db_session, bus_client=client)

        assert result == {"reissued": 1, "capped": 0, "reapplied": 0}
        assert row.status == FetchCommandStatus.EXPIRED
        rows = list(
            (
                await db_session.execute(
                    select(FetchCommand).where(FetchCommand.intent_id == row.intent_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2
        new_row = next(r for r in rows if r.command_id != row.command_id)
        assert new_row.reissue_count == 1
        assert new_row.status == FetchCommandStatus.IN_FLIGHT

    async def test_reissue_cap_fails_the_intent_with_error_health(self, db_session):
        wi, row = await self._stalled_row(db_session, reissue_count=3)
        client = fakeredis.FakeAsyncRedis()

        result = await reap_fetch_commands(session=db_session, bus_client=client)

        assert result == {"reissued": 0, "capped": 1, "reapplied": 0}
        assert row.status == FetchCommandStatus.FAILED
        assert row.failure_reason == "fetch_timeout"
        assert wi.health_status == WatchHealthStatus.ERROR
        events = await _audit_events(db_session, EventType.CHECK_FETCH_FAILED)
        assert events and events[0].payload["reason"] == "fetch_timeout"
        # The gate lifts: no open command remains, so scheduling resumes.
        assert await client.xlen("content.fetch") == 0

    async def test_fresh_rows_and_fresh_facts_are_left_alone(self, db_session):
        _, fresh = await self._stalled_row(db_session, age_minutes=1)
        _, facted = await self._stalled_row(db_session, age_minutes=60)
        facted.fact_at = datetime.now(UTC)  # recent fact — apply presumably queued
        await db_session.flush()
        client = fakeredis.FakeAsyncRedis()

        result = await reap_fetch_commands(session=db_session, bus_client=client)

        assert result == {"reissued": 0, "capped": 0, "reapplied": 0}
        assert fresh.status == FetchCommandStatus.IN_FLIGHT
        assert facted.status == FetchCommandStatus.IN_FLIGHT

    async def test_stale_fact_with_blob_resurrects_the_apply(self, db_session, monkeypatch):
        # CR-2: a fact whose apply job died must not shield the row forever —
        # the reaper re-defers the apply (bytes exist; refetching would waste
        # an origin request) instead of re-issuing.
        _, row = await self._stalled_row(db_session, age_minutes=60)
        row.fact_at = datetime.now(UTC) - timedelta(minutes=60)
        row.blob_uri = "file:///var/lib/replicator/blobs/ab/cd/abcd.bin"
        await db_session.flush()
        deferred: list[str] = []

        async def _spy(command_id: str) -> None:
            deferred.append(command_id)

        monkeypatch.setattr(fc_mod, "_defer_reapply", _spy)
        client = fakeredis.FakeAsyncRedis()

        result = await reap_fetch_commands(session=db_session, bus_client=client)

        assert result == {"reissued": 0, "capped": 0, "reapplied": 1}
        assert deferred == [row.command_id]
        assert row.status == FetchCommandStatus.IN_FLIGHT  # still open; gate holds
        assert row.fact_at is not None and row.fact_at > NOW - timedelta(days=1)
        assert await client.xlen("content.fetch") == 0  # no wasteful refetch


class TestObservationFreshness:
    """#264: ``last_observed_at`` is provenance — "content was verified
    current" — distinct from ``last_checked_at``, the anti-thrash stamp that
    advances on every outcome (#168). The success side is the derived leg's
    (``tests/workers/test_process_commands.py``)."""

    async def test_failure_advances_last_checked_at_but_not_last_observed_at(
        self, db_session, monkeypatch
    ):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = "http_status"
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_failure(row.command_id)

        assert wi.last_checked_at is not None
        assert wi.last_observed_at is None


class TestHealthLevels:
    """#370: why the item is in ERROR, as levels for info.watch-status.

    Written on every failed check, the latest one winning; cleared on the way
    out of ERROR. A reason change inside an episode republishes nothing — it
    rides the next periodic tick (cannobserv#565). The derived leg's reasons are
    ``tests/workers/test_process_commands.py``'s.
    """

    @pytest.fixture(autouse=True)
    def _wired(self, db_session, monkeypatch):
        _wire(db_session, monkeypatch)
        self.republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", self.republish)

    async def _fail(self, db_session, wi, *, reason, status_code=None):
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = reason
        row.status_code = status_code
        await db_session.flush()
        await apply_fetch_failure(row.command_id)

    async def test_a_fetch_failure_records_replicators_reason_and_the_status(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")

        await self._fail(db_session, wi, reason="http_status", status_code=503)

        await db_session.refresh(wi)  # what committed
        assert (wi.health_reason, wi.health_status_code) == ("http_status", 503)

    async def test_the_latest_failure_wins_without_a_republish(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        await self._fail(db_session, wi, reason="http_status", status_code=503)

        await self._fail(db_session, wi, reason="not_fetchable")

        # The code went with its reason: a stale 503 must not qualify the new one.
        assert (wi.health_reason, wi.health_status_code) == ("not_fetchable", None)
        assert self.republish.await_count == 1  # the transition only

    async def test_the_reapers_cap_records_fetch_timeout(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.health_status = WatchHealthStatus.ERROR
        wi.health_reason, wi.health_status_code = "http_status", 503
        row = await create_fetch_command(db_session, wi, now=NOW, reissue_count=3)
        row.status = FetchCommandStatus.IN_FLIGHT
        row.published_at = datetime.now(UTC) - timedelta(hours=1)
        await db_session.flush()

        await reap_fetch_commands(session=db_session, bus_client=fakeredis.FakeAsyncRedis())

        assert (wi.health_reason, wi.health_status_code) == ("fetch_timeout", None)

    async def test_recovery_clears_both(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        await self._fail(db_session, wi, reason="http_status", status_code=503)
        ok = await create_fetch_command(db_session, wi, now=NOW)
        ok.status = FetchCommandStatus.NOT_MODIFIED
        ok.status_code = 304
        ok.fact_at = NOW
        await db_session.flush()

        await apply_fetch_not_modified(ok.command_id)

        await db_session.refresh(wi)
        assert wi.health_status == WatchHealthStatus.OK
        assert (wi.health_reason, wi.health_status_code) == (None, None)


class TestStatusRepublishOnTransition:
    """#264: level-not-edge publishing — a health transition defers a
    watch-status republish; a steady state never does (the periodic tick
    carries it), keeping the stream off the activity-rate cost curve. The
    success transition is the derived leg's."""

    def _spy(self, monkeypatch) -> AsyncMock:
        spy = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", spy)
        return spy

    async def test_failure_transition_defers_once(self, db_session, monkeypatch):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.health_status = WatchHealthStatus.OK
        first = await create_fetch_command(db_session, wi, now=NOW)
        first.status = FetchCommandStatus.FAILED
        first.failure_reason = "http_status"
        second = await create_fetch_command(db_session, wi, now=NOW)
        second.status = FetchCommandStatus.FAILED
        second.failure_reason = "http_status"
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )
        spy = self._spy(monkeypatch)

        await apply_fetch_failure(first.command_id)
        await apply_fetch_failure(second.command_id)

        assert wi.health_status == WatchHealthStatus.ERROR
        assert spy.await_count == 1  # only the OK -> ERROR transition


class TestCommandedCheckRepublish:
    """#371: a ``watch_check``'s completion republishes watch-status whatever
    the outcome, a 304 included; the item is held steady so the republish is
    the command's, not a transition's. The success leg is the derived one's
    (``tests/workers/test_process_commands.py``)."""

    async def _commanded(self, db_session, monkeypatch, *, health, **row_fields):
        wi = await make_watched_item(
            db_session, primary_url="https://lcb.wa.gov/notices", health_status=health
        )
        row = await create_fetch_command(
            db_session, wi, now=NOW, force_full_fetch=True, check_command_id="01CHECK"
        )
        for key, value in row_fields.items():
            setattr(row, key, value)
        await db_session.flush()
        _wire(db_session, monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)
        return row, republish

    async def test_a_fetch_failure_republishes(self, db_session, monkeypatch):
        row, republish = await self._commanded(
            db_session,
            monkeypatch,
            health=WatchHealthStatus.ERROR,
            status=FetchCommandStatus.FAILED,
            failure_reason="http_status",
            status_code=503,
        )

        await apply_fetch_failure(row.command_id)

        republish.assert_awaited_once()

    async def test_a_not_modified_republishes(self, db_session, monkeypatch):
        row, republish = await self._commanded(
            db_session,
            monkeypatch,
            health=WatchHealthStatus.OK,
            status=FetchCommandStatus.NOT_MODIFIED,
            status_code=304,
        )

        await apply_fetch_not_modified(row.command_id)

        republish.assert_awaited_once()

    async def test_the_reaper_cap_republishes(self, db_session, monkeypatch):
        row, republish = await self._commanded(
            db_session,
            monkeypatch,
            health=WatchHealthStatus.ERROR,
            status=FetchCommandStatus.IN_FLIGHT,
            reissue_count=3,
            published_at=datetime.now(UTC) - timedelta(hours=1),
        )

        result = await reap_fetch_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        assert result["capped"] == 1
        republish.assert_awaited_once()

    async def test_a_superseded_commanded_blob_republishes(self, db_session, monkeypatch):
        """CR 2: the newer check that superseded it may not republish itself."""
        wi, older = await _row_with_fact(db_session, check_command_id="01CHECK")
        newer = await create_fetch_command(db_session, wi, now=NOW + timedelta(minutes=5))
        newer.status = FetchCommandStatus.SUCCEEDED
        newer.applied_at = NOW + timedelta(minutes=6)
        await db_session.flush()
        _wire(db_session, monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)

        result = await apply_fetch_blob(older.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert result["reason"] == "superseded"
        republish.assert_awaited_once()

    async def test_a_scheduled_failure_inside_an_episode_still_does_not(
        self, db_session, monkeypatch
    ):
        row, republish = await self._commanded(
            db_session,
            monkeypatch,
            health=WatchHealthStatus.ERROR,
            status=FetchCommandStatus.FAILED,
            failure_reason="http_status",
            check_command_id=None,
        )

        await apply_fetch_failure(row.command_id)

        republish.assert_not_awaited()


class TestNoDispatch:
    """#376 part 2: Watcher sends nothing on a health edge. Archiver notifies
    from the ``watch_error`` / ``watch_recovered`` facts (#369), its reminder
    cadence included, so an error, a long episode and a recovery each leave
    their bookkeeping and no ``notification.dispatched``. The template table
    went with #380, so the event's string is spelled here, not imported."""

    @pytest.fixture(autouse=True)
    async def _wired(self, db_session, monkeypatch):
        _wire(db_session, monkeypatch)
        self.republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", self.republish)

    async def _item(self, db_session, health=WatchHealthStatus.OK):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.health_status = health
        await db_session.flush()
        return wi

    async def _fail(self, db_session, wi):
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = "http_status"
        row.status_code = 503
        await db_session.flush()
        await apply_fetch_failure(row.command_id)

    async def _recover(self, db_session, wi):
        ok = await create_fetch_command(db_session, wi, now=NOW)
        ok.status = FetchCommandStatus.NOT_MODIFIED
        ok.status_code = 304
        ok.fact_at = NOW
        await db_session.flush()
        await apply_fetch_not_modified(ok.command_id)

    async def test_the_edge_into_error_sends_nothing(self, db_session):
        wi = await self._item(db_session)

        await self._fail(db_session, wi)

        assert wi.health_status == WatchHealthStatus.ERROR
        assert await _audit_events(db_session, "notification.dispatched") == []

    async def test_a_long_episode_sends_no_reminder(self, db_session):
        """#71's reminder is Archiver's: an episode older than a day still
        stages nothing and sends nothing on its next failure."""
        wi = await self._item(db_session)
        await self._fail(db_session, wi)
        wi.error_since = datetime.now(UTC) - timedelta(days=3)
        await db_session.flush()

        await self._fail(db_session, wi)

        assert await _audit_events(db_session, "notification.dispatched") == []
        assert self.republish.await_count == 1  # the edge only

    async def test_recovery_sends_nothing(self, db_session):
        wi = await self._item(db_session, WatchHealthStatus.ERROR)

        await self._recover(db_session, wi)

        assert wi.health_status == WatchHealthStatus.OK
        assert await _audit_events(db_session, "notification.dispatched") == []

    def test_the_reminder_stamp_is_gone(self):
        """``last_error_notified_at`` was #71's clock; nothing reads it now."""
        assert not hasattr(WatchedItem, "last_error_notified_at")


class TestForcedFetchLineage:
    """CR-1: a forced full fetch must survive a re-issue.

    Check-now promises a real re-read. Before this, a forced command that was
    re-issued re-resolved validators from the item and could send
    ``If-None-Match``, so the operator's forced check could be answered 304 and
    produce no bytes at all, with nothing saying the request had been downgraded.
    ``reissue_fetch_command`` serves the reaper and the processor's
    ``input_unreadable`` alike; the latter also forces an unforced lineage (#361).
    """

    async def _reissued(self, db_session, monkeypatch, *, forced: bool, **kwargs) -> FetchCommand:
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi, row = await _row_with_fact(db_session)
        wi.etag = 'W/"v2"'
        # Real clock: the re-issue resolves validators against datetime.now, so
        # a fixture-era stamp would age the pair out and pass for the wrong reason.
        wi.last_full_fetch_at = datetime.now(UTC) - timedelta(hours=1)
        wi.blob_expires_at = wi.last_full_fetch_at + timedelta(days=7)
        wi.processor_version = "0.19.7+1"
        wi.validator_source_key = validator_source_key(
            effective_url=wi.effective_url, source_specs=wi.source_specs, generation="0.19.7+1"
        )
        row.forced_full_fetch = forced
        row.status = FetchCommandStatus.EXPIRED
        await db_session.flush()

        new_id = await reissue_fetch_command(db_session, wi, row, AsyncMock(), **kwargs)
        return await db_session.get(FetchCommand, new_id)

    async def test_a_reissue_keeps_the_forced_intent(self, db_session, monkeypatch):
        # The reaper's call: no keyword, which never un-forces (#361).
        reissued = await self._reissued(db_session, monkeypatch, forced=True)
        assert reissued.forced_full_fetch is True
        assert reissued.request_etag is None

    async def test_an_ordinary_reissue_still_replays(self, db_session, monkeypatch):
        reissued = await self._reissued(db_session, monkeypatch, forced=False)
        assert reissued.forced_full_fetch is False
        assert reissued.request_etag == 'W/"v2"'

    async def test_the_caller_can_force_an_ordinary_lineage(self, db_session, monkeypatch):
        # #361: input_unreadable forces, OR-ed with the inherited intent.
        reissued = await self._reissued(
            db_session, monkeypatch, forced=False, force_full_fetch=True
        )
        assert reissued.forced_full_fetch is True
        assert reissued.request_etag is None


class TestRenderOnReissue:
    """#414: a re-issue is a new occasion, so it takes the item's *current*
    mode — unlike the forced intent and the watch_check, which are lineage."""

    async def test_a_reissue_takes_the_items_current_mode(self, db_session):
        wi, row = await _row_with_fact(db_session)
        assert row.render is None
        wi.render = "browser"
        row.status = FetchCommandStatus.EXPIRED
        await db_session.flush()

        new_id = await reissue_fetch_command(db_session, wi, row, AsyncMock())

        reissued = await db_session.get(FetchCommand, new_id)
        assert reissued.render == "browser"


class TestWatchCheckLineage:
    """#371: the commanding ``watch_check`` is lineage, like the forced intent.
    A reaped commanded fetch that came back unmarked would complete with no
    republish, and Archiver would wait for the periodic tick to see it."""

    async def test_a_reissue_keeps_the_watch_check(self, db_session):
        wi, row = await _row_with_fact(db_session)
        row.check_command_id = "01CHECK"
        row.status = FetchCommandStatus.EXPIRED
        await db_session.flush()

        new_id = await reissue_fetch_command(db_session, wi, row, AsyncMock())

        assert (await db_session.get(FetchCommand, new_id)).check_command_id == "01CHECK"


class TestUnsendablePolicyOnReissue:
    """#457 C1: a re-issue mints through ``create_fetch_command`` too, so a
    policy that became unsendable since the issue must end the lineage as a
    recorded failure, not a ``pending_publish`` row whose Emit raises at every
    sweep (the reaper reads only ``in_flight``, so nothing would expire it)."""

    async def _refusing(self, db_session, monkeypatch):
        monkeypatch.setattr(fc_mod, "defer_status_republish", AsyncMock())
        wi, row = await _row_with_fact(db_session)
        row.check_command_id = "01CHECK"
        wi.fetch_headers = {"Accept": "a", "accept": "b"}
        row.status = FetchCommandStatus.EXPIRED
        await db_session.flush()
        return wi, row

    async def test_the_lineage_fails_and_no_row_is_minted(self, db_session, monkeypatch):
        wi, row = await self._refusing(db_session, monkeypatch)

        new_id = await reissue_fetch_command(db_session, wi, row, AsyncMock())

        assert new_id is None
        assert row.status == FetchCommandStatus.FAILED
        assert row.failure_reason == FETCH_POLICY_UNSENDABLE_REASON
        assert row.applied_at is not None
        assert await get_open_command(db_session, wi.id) is None
        assert wi.health_status == WatchHealthStatus.ERROR
        assert wi.health_reason == FETCH_POLICY_UNSENDABLE_REASON

    async def test_the_watch_check_still_republishes(self, db_session, monkeypatch):
        wi, row = await self._refusing(db_session, monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)

        await reissue_fetch_command(db_session, wi, row, AsyncMock())

        republish.assert_awaited()

    async def test_the_reaper_counts_it_as_no_reissue(self, db_session, monkeypatch):
        monkeypatch.setattr(fc_mod, "defer_status_republish", AsyncMock())
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.IN_FLIGHT
        row.published_at = datetime.now(UTC) - timedelta(minutes=60)
        wi.fetch_credential_headers = {"User-Agent": "fetch-ua"}
        await db_session.flush()

        result = await reap_fetch_commands(session=db_session, bus_client=AsyncMock())

        assert result == {"reissued": 0, "capped": 0, "reapplied": 0}
        assert row.status == FetchCommandStatus.FAILED


class TestValidatorStorage:
    """#269 part 2: the item's replayable pair, written from the closing fact.

    Item-level, never fingerprint-level (issuer contract MUST-5), and only from
    the fact that closed the item's *latest* command — which is what the existing
    supersession guard already establishes. What a 200 stores is the derived
    leg's (``tests/workers/test_process_commands.py``); these are the paths
    that close a check without one.
    """

    async def test_not_modified_apply_keeps_the_pair_and_its_age(self, db_session, monkeypatch):
        # A 304 brings no validators and no bytes: the stored pair is still
        # current, and the age ceiling must keep running toward a full re-fetch.
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.etag = 'W/"v2"'
        wi.last_modified = "Wed, 13 Aug 2026 10:00:00 GMT"
        wi.last_full_fetch_at = NOW - timedelta(hours=6)
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.NOT_MODIFIED
        row.status_code = 304
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_not_modified(row.command_id)

        assert wi.etag == 'W/"v2"'
        assert wi.last_modified == "Wed, 13 Aug 2026 10:00:00 GMT"
        assert wi.last_full_fetch_at == NOW - timedelta(hours=6)

    async def test_not_modified_apply_keeps_the_blob_horizon(self, db_session, monkeypatch):
        # A 304 brings no blob, so nothing renewed and the half-life keeps running.
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.last_full_fetch_at = NOW - timedelta(hours=6)
        wi.blob_expires_at = NOW - timedelta(hours=6) + timedelta(days=7)
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.NOT_MODIFIED
        row.status_code = 304
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_not_modified(row.command_id)

        assert wi.blob_expires_at == NOW - timedelta(hours=6) + timedelta(days=7)

    async def test_invalid_request_options_clears_the_pair(self, db_session, monkeypatch):
        # The one loop hazard: the refusal happens BEFORE any request, so a bad
        # stored validator would be re-snapshotted and refused every cycle,
        # forever, each time costing ERROR health and a WATCH_ERROR.
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.etag = 'W/"unsendable"'
        wi.last_modified = "Wed, 13 Aug 2026 10:00:00 GMT"
        wi.validator_source_key = "sha256:whatever"
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = "invalid_request_options"
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_failure(row.command_id)

        assert wi.etag is None
        assert wi.last_modified is None
        assert wi.validator_source_key is None

    async def test_an_ordinary_failure_leaves_the_pair_alone(self, db_session, monkeypatch):
        # A 503 says nothing about our validators; forgetting them would buy a
        # full re-fetch for every transient outage.
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.etag = 'W/"v2"'
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = "http_status"
        row.status_code = 503
        await db_session.flush()
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )

        await apply_fetch_failure(row.command_id)

        assert wi.etag == 'W/"v2"'


class TestWaitFailures:
    """#486: the two ways a ``wait`` fails a browser fetch (cannobserv#820)."""

    async def _failed(self, db_session, monkeypatch, *, reason, wait):
        wi = await make_watched_item(
            db_session,
            primary_url="https://app.leg.wa.gov/billinfo/prefiled.aspx",
            render="browser",
            wait=wait,
            source_specs=SPECS,
        )
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = reason
        await db_session.flush()
        _wire(db_session, monkeypatch)
        return wi, row

    async def test_a_wait_timeout_fails_the_check_and_stores_no_revision(
        self, db_session, monkeypatch
    ):
        # Replicator's MUST, Watcher's half: the page as it stood is never a revision.
        wi, row = await self._failed(
            db_session, monkeypatch, reason="wait_timeout", wait={"kind": "networkidle"}
        )

        await apply_fetch_failure(row.command_id)

        assert wi.health_status == WatchHealthStatus.ERROR
        (event,) = await _audit_events(db_session, EventType.CHECK_FETCH_FAILED)
        assert event.payload["reason"] == "wait_timeout"
        assert await _process_rows(db_session, row) == []
        revisions = (
            await db_session.execute(
                select(ChangeRevision).where(ChangeRevision.watched_item_id == wi.id)
            )
        ).all()
        assert revisions == []

    async def test_a_wait_refused_for_its_options_is_named_by_kind(
        self, db_session, monkeypatch, caplog
    ):
        # A ``delay`` over Replicator's bound, or a selector its browser cannot
        # parse: the probe cannot see either, so the refusal is attributable
        # only from the warning.
        _, row = await self._failed(
            db_session,
            monkeypatch,
            reason="invalid_request_options",
            wait={"kind": "delay", "seconds": 600},
        )

        with caplog.at_level(logging.WARNING, logger="src.workers.fetch_commands"):
            await apply_fetch_failure(row.command_id)

        (record,) = [r for r in caplog.records if "request options" in r.getMessage()]
        assert record.wait_kind == "delay"

    async def test_a_refusal_without_a_wait_names_none(self, db_session, monkeypatch, caplog):
        _, row = await self._failed(
            db_session, monkeypatch, reason="invalid_request_options", wait=None
        )

        with caplog.at_level(logging.WARNING, logger="src.workers.fetch_commands"):
            await apply_fetch_failure(row.command_id)

        (record,) = [r for r in caplog.records if "request options" in r.getMessage()]
        assert record.wait_kind is None


class TestWatchEventFacts:
    """#369: the error edge and the recovery stage their ``info.watch-events``
    fact in the commit that records the health change — never a commit later,
    and never on a failure inside an episode (reminder cadence is Archiver's)."""

    @pytest.fixture(autouse=True)
    def _wired(self, db_session, monkeypatch):
        monkeypatch.setattr(
            fc_mod, "get_session_factory", lambda: _mock_session_factory(db_session)
        )
        monkeypatch.setattr(fc_mod, "defer_status_republish", AsyncMock())

    async def _item(self, db_session, health=WatchHealthStatus.OK, **over):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices", **over)
        wi.health_status = health
        await db_session.flush()
        return wi

    async def _fail(self, db_session, wi, *, reason="http_status", status_code=503):
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.FAILED
        row.failure_reason = reason
        row.status_code = status_code
        await db_session.flush()
        await apply_fetch_failure(row.command_id)

    async def _recover(self, db_session, wi):
        ok = await create_fetch_command(db_session, wi, now=NOW)
        ok.status = FetchCommandStatus.NOT_MODIFIED
        ok.status_code = 304
        ok.fact_at = NOW
        await db_session.flush()
        await apply_fetch_not_modified(ok.command_id)

    async def _facts(self, db_session) -> list[PendingWatchEvent]:
        stmt = select(PendingWatchEvent).order_by(PendingWatchEvent.id)
        return list((await db_session.execute(stmt)).scalars().all())

    @pytest.mark.parametrize(
        "previous",
        [WatchHealthStatus.OK, WatchHealthStatus.UNKNOWN],
    )
    async def test_the_edge_into_error_commits_its_fact(self, db_session, previous):
        """From any other health, ``unknown`` included: a new item whose first
        check fails is reported."""
        wi = await self._item(db_session, previous)
        commits = log_commits(db_session, wi)

        await self._fail(db_session, wi)

        assert commits.first_commit_with(WatchHealthStatus.ERROR) == ["watch_error"]
        [row] = await self._facts(db_session)
        emit = WatchErrorEmit.model_validate(row.payload)
        assert (emit.reason, emit.status_code) == ("http_status", 503)
        assert emit.occurred_at == wi.last_checked_at
        assert wi.error_since == wi.last_checked_at

    async def test_a_failure_inside_the_episode_stages_nothing(self, db_session):
        wi = await self._item(db_session)
        await self._fail(db_session, wi)
        started = wi.error_since

        await self._fail(db_session, wi, reason="not_fetchable", status_code=None)

        assert [r.event_type for r in await self._facts(db_session)] == ["watch_error"]
        assert wi.error_since == started  # the episode's start, not the latest failure

    async def test_recovery_commits_its_fact_with_the_episode_start(self, db_session):
        wi = await self._item(db_session)
        await self._fail(db_session, wi)
        started = wi.error_since
        commits = log_commits(db_session, wi)

        await self._recover(db_session, wi)

        assert commits.first_commit_with(WatchHealthStatus.OK) == ["watch_recovered"]
        _error, recovered = await self._facts(db_session)
        assert WatchRecoveredEmit.model_validate(recovered.payload).error_since == started
        assert wi.error_since is None

    async def test_an_episode_opened_before_the_column_recovers_with_null(self, db_session):
        """No backfill: an item already in ERROR at deploy has no recorded
        start, and the fact states that rather than omitting it."""
        wi = await self._item(db_session, WatchHealthStatus.ERROR)
        assert wi.error_since is None

        await self._recover(db_session, wi)

        [row] = await self._facts(db_session)
        assert row.event_type == "watch_recovered"
        assert row.payload["error_since"] is None

    async def test_a_steady_success_stages_nothing(self, db_session):
        wi = await self._item(db_session, WatchHealthStatus.OK)

        await self._recover(db_session, wi)

        assert await self._facts(db_session) == []

    async def test_unknown_to_ok_is_not_a_recovery(self, db_session):
        wi = await self._item(db_session, WatchHealthStatus.UNKNOWN)

        await self._recover(db_session, wi)

        assert await self._facts(db_session) == []

    async def test_the_reapers_cap_is_a_fetch_timeout_edge(self, db_session):
        wi = await self._item(db_session)
        row = await create_fetch_command(db_session, wi, now=NOW, reissue_count=3)
        row.status = FetchCommandStatus.IN_FLIGHT
        row.published_at = datetime.now(UTC) - timedelta(hours=1)
        await db_session.flush()

        await reap_fetch_commands(session=db_session, bus_client=fakeredis.FakeAsyncRedis())

        [fact] = await self._facts(db_session)
        assert (fact.payload["reason"], fact.payload["status_code"]) == ("fetch_timeout", None)
