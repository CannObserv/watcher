"""Tests for the content.process worker tasks (#325, #326): sweep, apply, reaper.

The processor decides every check (#350): a lineage whose fetch row waits
``PROCESSING`` closes it; one whose check already closed decides nothing.
"""

import hashlib
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest
from co_core.pure.adapters.bus import streams
from co_core.pure.adapters.bus.envelope import from_wire, to_wire
from co_core.pure.extract import CANONICAL_TEXT_MEDIA_TYPE
from co_core.pure.models.changes import (
    ChangeDetectedEmit,
    ProcessingCompleteEmit,
    WatchErrorEmit,
    WatchRecoveredEmit,
)
from sqlalchemy import event, select

import src.workers.fetch_commands as fc_mod
import src.workers.pipeline as pipeline_mod
import src.workers.process_commands as pc_mod
from src.core.fetch_commands import (
    FETCH_MAX_REISSUES_ENV,
    create_fetch_command,
    get_open_command,
)
from src.core.models.audit_log import AuditLog, EventType
from src.core.models.change_revision import ChangeRevision
from src.core.models.fetch_command import FetchCommand, FetchCommandStatus
from src.core.models.pending_archiver_sync import PendingArchiverSync
from src.core.models.pending_watch_event import PendingWatchEvent
from src.core.models.process_command import ProcessCommand, ProcessCommandStatus
from src.core.models.watched_item import WatchedItem, WatchHealthStatus
from src.core.process_commands import (
    PROCESS_COMMAND_HARD_LIMIT_ENV,
    PROCESS_COMMAND_TIMEOUT_ENV,
    create_process_command,
)
from src.core.validators import (
    CONDITIONAL_GET_ENV,
    replayable_validators,
    validator_source_key,
)
from src.workers.derived_facts import process_derived_message
from src.workers.fetch_commands import apply_fetch_blob, reissue_fetch_command
from src.workers.process_commands import (
    apply_process_fact,
    publish_pending_process_commands,
    reap_process_commands,
)
from tests.conftest import make_watched_item

pytestmark = pytest.mark.integration

RAW_DIGEST = "61" * 32
DIGEST = "sha256:" + "ab" * 32
OTHER_DIGEST = "sha256:" + "ef" * 32
SPEC_A = {"extraction": {"selector": "div.content", "algorithm": "css"}, "schema_version": 1}
SPEC_B = {"extraction": {"selector": "main", "algorithm": "css"}, "schema_version": 1}


def _wire(db_session, monkeypatch):
    @asynccontextmanager
    async def _ctx():
        yield db_session

    factory = MagicMock(side_effect=lambda: _ctx())
    monkeypatch.setattr(pc_mod, "get_session_factory", lambda: factory)


async def _command(
    db_session,
    *,
    specs=(SPEC_A, SPEC_B),
    issued_at=None,
    status=ProcessCommandStatus.IN_FLIGHT,
    **fields,
) -> ProcessCommand:
    """An occasion whose check has already closed: the reaper's generic case."""
    issued_at = issued_at or datetime.now(UTC)
    wi = await make_watched_item(
        db_session, primary_url="https://lcb.wa.gov/boardmeetings", source_specs=list(specs)
    )
    fetch = await create_fetch_command(db_session, wi, now=issued_at)
    fetch.status = FetchCommandStatus.SUCCEEDED
    fetch.content_fingerprint = RAW_DIGEST
    fetch.blob_uri = f"gs://co-gcs-blobs/blobs/{RAW_DIGEST}.bin"
    await db_session.flush()
    row = await create_process_command(db_session, fetch, wi, now=issued_at)
    row.status = status
    if status != ProcessCommandStatus.PENDING_PUBLISH:
        row.published_at = issued_at
    for key, value in fields.items():
        setattr(row, key, value)
    await db_session.flush()
    return row


def _completed(**over):
    return {
        "status": ProcessCommandStatus.COMPLETED,
        "fact_at": datetime.now(UTC),
        "empty": False,
        "output_digest": DIGEST,
        "output_uri": f"gs://co-gcs-processor/blobs/{'ab' * 32}.bin",
        "output_size_bytes": 10,
        "processor_version": "0.19.7+1",
        **over,
    }


def _empty(**over):
    return _completed(empty=True, output_digest=None, output_uri=None, output_size_bytes=0, **over)


async def _rows(db_session, intent_id) -> list[ProcessCommand]:
    stmt = (
        select(ProcessCommand)
        .where(ProcessCommand.intent_id == intent_id)
        .order_by(ProcessCommand.issued_at, ProcessCommand.spec_index)
    )
    return list((await db_session.execute(stmt)).scalars().all())


class TestPublishPendingProcessCommands:
    async def test_republishes_under_the_same_id(self, db_session):
        row = await _command(db_session, status=ProcessCommandStatus.PENDING_PUBLISH)
        client = fakeredis.FakeAsyncRedis()

        result = await publish_pending_process_commands(session=db_session, bus_client=client)

        assert result == {"published": 1}
        assert row.status == ProcessCommandStatus.IN_FLIGHT
        assert await client.xlen("content.process") == 1

    async def test_idle_sweep_without_a_bus_is_quiet(self, db_session, monkeypatch, caplog):
        monkeypatch.setattr(pc_mod, "get_shared_bus_client", lambda: None)
        with caplog.at_level(logging.ERROR):
            result = await publish_pending_process_commands(session=db_session)
        assert result == {"published": 0}
        assert not caplog.records


class TestApplyProcessFact:
    async def test_empty_with_a_spec_left_chains_the_next_spec(self, db_session, monkeypatch):
        row = await _decisive(db_session, **_empty())
        _wire(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        result = await apply_process_fact(row.command_id, bus_client=client)

        assert result["spec_index"] == 1
        first, nxt = await _rows(db_session, row.intent_id)
        assert first.command_id == row.command_id
        assert first.applied_at is not None
        assert nxt.command_id == result["chained"]
        assert nxt.spec_index == 1
        assert nxt.source_spec == SPEC_B
        assert nxt.status == ProcessCommandStatus.IN_FLIGHT
        assert await client.xlen("content.process") == 1
        # The check stays open for the chain's answer.
        fetch = await db_session.get(FetchCommand, row.fetch_command_id)
        assert fetch.status == FetchCommandStatus.PROCESSING

    @pytest.mark.parametrize(
        "fact",
        [
            _completed(),
            _empty(),
            _empty(spec_index=1),
            {
                "status": ProcessCommandStatus.FAILED,
                "fact_at": datetime.now(UTC),
                "failure_reason": "input_unreadable",
            },
        ],
        ids=["derived", "empty-with-a-spec-left", "empty-on-the-last-spec", "failed"],
    )
    async def test_an_answer_for_a_closed_check_decides_nothing(
        self, db_session, monkeypatch, fact
    ):
        """The reaper gave up, or a newer occasion closed it: a late answer is
        recorded as applied, touches neither the fetch row nor the item, and
        chains no further spec — nobody is waiting on it."""
        row = await _command(db_session, **fact)
        fetch = await db_session.get(FetchCommand, row.fetch_command_id)
        item = await db_session.get(WatchedItem, row.watched_item_id)
        before = (fetch.status, fetch.applied_at, item.health_status, item.last_checked_at)
        _wire(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        result = await apply_process_fact(row.command_id, bus_client=client)

        assert result == {"skipped": True, "reason": "check_closed"}
        assert row.applied_at is not None
        after = (fetch.status, fetch.applied_at, item.health_status, item.last_checked_at)
        assert after == before
        assert await _revisions(db_session, item.id) == []
        assert await client.xlen("content.fetch") == 0
        assert await client.xlen("content.process") == 0

    async def test_runs_at_most_once(self, db_session, monkeypatch):
        row = await _command(db_session, **_completed())
        _wire(db_session, monkeypatch)

        await apply_process_fact(row.command_id)
        again = await apply_process_fact(row.command_id)

        assert again == {"skipped": True, "reason": "already_applied"}

    async def test_unsettled_row_is_skipped(self, db_session, monkeypatch):
        row = await _command(db_session)
        _wire(db_session, monkeypatch)

        assert await apply_process_fact(row.command_id) == {
            "skipped": True,
            "reason": "status_in_flight",
        }
        assert row.applied_at is None


class TestReapProcessCommands:
    """#325's downtime rule: delayed, never failed — and never duplicated."""

    def _stale(self):
        return datetime.now(UTC) - timedelta(hours=1)

    async def _fresh_fact_elsewhere(self, db_session):
        """A command published *after* the stale one was answered: the processor
        read past it, so the stale one is stuck rather than queued."""
        return await _command(db_session, **_completed(fact_at=datetime.now(UTC)))

    async def test_stuck_command_is_reissued_while_the_processor_consumes(self, db_session):
        await self._fresh_fact_elsewhere(db_session)
        row = await _command(db_session, issued_at=self._stale())
        client = fakeredis.FakeAsyncRedis()

        result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["reissued"] == 1
        assert row.status == ProcessCommandStatus.EXPIRED
        old, new = await _rows(db_session, row.intent_id)
        assert new.reissue_count == 1
        assert new.spec_index == row.spec_index
        assert new.status == ProcessCommandStatus.IN_FLIGHT
        assert await client.xlen("content.process") == 1

    async def test_a_backlog_draining_in_order_is_not_reissued(self, db_session, caplog):
        # CR 1. The processor is back and has answered the first of two commands
        # that queued during its outage; the second is stale but still queued
        # behind it. A fact for an *earlier* command says nothing about this one.
        two_hours_ago = datetime.now(UTC) - timedelta(hours=2)
        await _command(db_session, issued_at=two_hours_ago, **_completed(fact_at=datetime.now(UTC)))
        queued = await _command(db_session, issued_at=two_hours_ago + timedelta(minutes=1))
        client = fakeredis.FakeAsyncRedis()

        with caplog.at_level(logging.WARNING):
            result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["reissued"] == 0
        assert result["held"] == 1
        assert queued.status == ProcessCommandStatus.IN_FLIGHT
        assert await client.xlen("content.process") == 0

    async def test_nothing_is_reissued_while_the_processor_is_down(self, db_session, caplog):
        # No fact for any command inside the window: the command waits in the
        # processor's group, and a re-issue would only add a duplicate.
        row = await _command(db_session, issued_at=self._stale())
        client = fakeredis.FakeAsyncRedis()

        with caplog.at_level(logging.WARNING):
            result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["held"] == 1
        assert result["reissued"] == 0
        assert row.status == ProcessCommandStatus.IN_FLIGHT
        assert await client.xlen("content.process") == 0
        # Down or still draining its backlog in order, the processor has not
        # reached it — the one line says that much and no more (CR 10).
        assert "processor has not reached" in caplog.text
        (held_line,) = [r for r in caplog.records if "has not reached" in r.getMessage()]
        # AGENTS.md: ISO 8601 with a Z, never +00:00 (CR 6).
        assert held_line.oldest_issued_at.endswith("Z")

    async def test_cap_ends_the_lineage(self, db_session, monkeypatch):
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "2")
        await self._fresh_fact_elsewhere(db_session)
        row = await _command(db_session, issued_at=self._stale(), reissue_count=2)
        client = fakeredis.FakeAsyncRedis()

        result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["capped"] == 1
        assert row.status == ProcessCommandStatus.EXPIRED
        assert row.applied_at is not None
        assert await client.xlen("content.process") == 0

    async def test_hard_limit_ends_a_lineage_even_while_the_processor_is_down(
        self, db_session, monkeypatch
    ):
        # The processor#17 residual: a refused failure fact leaves one command
        # with no reply, and a quiet period offers no other fact to go on.
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        row = await _command(db_session, issued_at=datetime.now(UTC) - timedelta(hours=3))

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        assert result["hard_limited"] == 1
        assert row.status == ProcessCommandStatus.EXPIRED
        assert row.applied_at is not None

    async def test_fresh_commands_are_left_alone(self, db_session):
        await self._fresh_fact_elsewhere(db_session)
        row = await _command(db_session)

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        assert result["reissued"] == result["held"] == 0
        assert row.status == ProcessCommandStatus.IN_FLIGHT

    async def test_a_lost_apply_is_redeferred_without_faking_liveness(
        self, db_session, monkeypatch
    ):
        monkeypatch.setenv(PROCESS_COMMAND_TIMEOUT_ENV, "60")
        old_fact = datetime.now(UTC) - timedelta(hours=1)
        row = await _command(db_session, **_completed(fact_at=old_fact))
        row.updated_at = old_fact
        await db_session.flush()
        defer = AsyncMock()
        monkeypatch.setattr(pc_mod, "_defer_reapply", defer)

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        assert result["reapplied"] == 1
        defer.assert_awaited_once_with(row.command_id)
        # fact_at is the consuming signal; the reaper must not refresh it.
        assert row.fact_at == old_fact


class TestReaperLocksWhatItReaps:
    """CR 2: the reaper and the consumer must not both act on one in-flight row.

    Unlocked, a reaper that loaded the row before the consumer settled it would
    commit EXPIRED over COMPLETED — the answer lost, a duplicate re-issued.
    ``FOR UPDATE`` on both sides lets Postgres re-check ``status = in_flight``
    after the wait, so whichever runs second sees the first one's outcome.
    """

    def _stale(self):
        return datetime.now(UTC) - timedelta(hours=1)

    async def test_each_stale_row_is_reread_locked(self, db_session):
        await _command(db_session, issued_at=self._stale())
        statements: list[str] = []

        def _capture(conn, cursor, statement, *args):
            statements.append(statement)

        engine = db_session.bind.engine.sync_engine
        event.listen(engine, "before_cursor_execute", _capture)
        try:
            await reap_process_commands(session=db_session, bus_client=fakeredis.FakeAsyncRedis())
        finally:
            event.remove(engine, "before_cursor_execute", _capture)

        locked = [
            sql for sql in statements if "FROM process_commands" in sql and "FOR UPDATE" in sql
        ]
        assert locked, statements

    async def test_a_row_settled_meanwhile_is_left_alone(self, db_session, monkeypatch):
        await _command(db_session, issued_at=datetime.now(UTC), **_completed())  # read past it
        row = await _command(db_session, issued_at=self._stale())
        real_refresh = db_session.refresh

        async def _settled_by_the_consumer(obj, **kwargs):
            await real_refresh(obj, **kwargs)
            if obj is row:
                obj.status = ProcessCommandStatus.COMPLETED  # what the locked read would see

        monkeypatch.setattr(db_session, "refresh", _settled_by_the_consumer)
        client = fakeredis.FakeAsyncRedis()

        result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["reissued"] == 0
        assert row.status == ProcessCommandStatus.COMPLETED
        assert await client.xlen("content.process") == 0


async def _decisive(
    db_session,
    *,
    specs=(SPEC_A, SPEC_B),
    issued_at=None,
    fetch_over=None,
    item_over=None,
    status=ProcessCommandStatus.IN_FLIGHT,
    **fields,
) -> ProcessCommand:
    """A processor-mode occasion: the fetch row PROCESSING, its command in flight."""
    issued_at = issued_at or datetime.now(UTC)
    wi = await make_watched_item(
        db_session,
        primary_url="https://lcb.wa.gov/boardmeetings",
        source_specs=list(specs),
        **(item_over or {}),
    )
    fetch = await create_fetch_command(db_session, wi, now=issued_at)
    fetch.status = FetchCommandStatus.PROCESSING
    fetch.published_at = fetch.fact_at = issued_at
    fetch.content_fingerprint = RAW_DIGEST
    fetch.blob_uri = f"gs://co-gcs-blobs/blobs/{RAW_DIGEST}.bin"
    fetch.media_type = "text/html"
    for key, value in (fetch_over or {}).items():
        setattr(fetch, key, value)
    await db_session.flush()
    row = await create_process_command(
        db_session, fetch, wi, now=issued_at, reissue_count=fetch.reissue_count
    )
    row.status = status
    if status != ProcessCommandStatus.PENDING_PUBLISH:
        row.published_at = issued_at
    for key, value in fields.items():
        setattr(row, key, value)
    await db_session.flush()
    return row


OLD_VERSION = "0.19.7+1"
NEW_VERSION = "0.20.0+1"


def _answer(**over):
    """A comparison's answer, from the version that asked for it (#569)."""
    return _completed(**{"processor_version": NEW_VERSION, **over})


PREVIOUS_RAW = "62" * 32
THIRD_DIGEST = "sha256:" + "cd" * 32


async def _previous_check(
    db_session,
    item,
    *,
    raw_digest=PREVIOUS_RAW,
    output_digest=DIGEST,
    age_days=1,
    input_digest=None,
    **fetch_over,
) -> ProcessCommand:
    """An applied check of ``item`` whose text was ``output_digest``."""
    issued_at = datetime.now(UTC) - timedelta(days=age_days)
    fetch = await create_fetch_command(db_session, item, now=issued_at)
    fetch.status = FetchCommandStatus.SUCCEEDED
    fetch.fact_at = fetch.applied_at = issued_at
    fetch.content_fingerprint = raw_digest
    fetch.blob_uri = f"gs://co-gcs-blobs/blobs/{raw_digest}.bin"
    fetch.blob_expires_at = issued_at + timedelta(days=7)
    for key, value in fetch_over.items():
        setattr(fetch, key, value)
    await db_session.flush()
    run = await create_process_command(db_session, fetch, item, now=issued_at)
    run.published_at = run.applied_at = issued_at
    run.input_digest = input_digest or raw_digest
    for key, value in _completed(output_digest=output_digest, fact_at=issued_at).items():
        setattr(run, key, value)
    await db_session.flush()
    return run


async def _upgraded(db_session, *, previous=True, previous_over=None, **over):
    """A check whose text moved (DIGEST -> OTHER_DIGEST) under a new Processor
    version (#569). Returns the settled command, its item and the previous run."""
    row = await _decisive(
        db_session,
        **_completed(output_digest=OTHER_DIGEST, processor_version=NEW_VERSION),
        **over,
    )
    item = await db_session.get(WatchedItem, row.watched_item_id)
    db_session.add(
        ChangeRevision(
            watched_item_id=item.id,
            content_fingerprint=DIGEST,
            captured_at=datetime.now(UTC) - timedelta(days=1),
            content_size_bytes=10,
            schema_version=1,
            processor_version=OLD_VERSION,
        )
    )
    item.processor_version = OLD_VERSION
    run = await _previous_check(db_session, item, **(previous_over or {})) if previous else None
    await db_session.flush()
    return row, item, run


def _spy_change_fact(monkeypatch) -> MagicMock:
    """Spy on the ``change_detected`` fact the decisive path stages (#369).

    Watcher sends nothing since F3 (#376): a detected change is the fact
    Archiver notifies from, so the fact is what these tests count.
    """
    change = MagicMock(wraps=pipeline_mod.enqueue_change_detected)
    monkeypatch.setattr(pipeline_mod, "enqueue_change_detected", change)
    return change


async def _audits(db_session, event_type) -> list[AuditLog]:
    stmt = select(AuditLog).where(AuditLog.event_type == event_type)
    return list((await db_session.execute(stmt)).scalars().all())


async def _revisions(db_session, watched_item_id) -> list[ChangeRevision]:
    stmt = (
        select(ChangeRevision)
        .where(ChangeRevision.watched_item_id == watched_item_id)
        .order_by(ChangeRevision.captured_at)
    )
    return list((await db_session.execute(stmt)).scalars().all())


async def _seed_replayable_pair(db_session, monkeypatch, row) -> WatchedItem:
    """The blob leg stamped ``row``'s item as fetched, and the pair from the
    last success still matches its key; the gate is on for this item alone
    (#361, #362, #363)."""
    item = await db_session.get(WatchedItem, row.watched_item_id)
    fetch = await db_session.get(FetchCommand, row.fetch_command_id)
    item.etag = 'W/"old"'
    item.last_modified = "Wed, 13 Aug 2026 10:00:00 GMT"
    item.processor_version = "0.19.7+1"
    item.validator_source_key = validator_source_key(
        effective_url=item.effective_url, source_specs=item.source_specs, generation="0.19.7+1"
    )
    # Stamped when the blob fact arrived, as the blob leg does — before the
    # process command was issued. Replay is judged against datetime.now.
    item.last_full_fetch_at = fetch.fact_at
    item.blob_expires_at = item.last_full_fetch_at + timedelta(days=7)
    await db_session.flush()
    monkeypatch.setenv(CONDITIONAL_GET_ENV, str(item.id))
    # Not vacuous: an unforced occasion would replay this pair.
    assert replayable_validators(item, now=datetime.now(UTC)) == (
        'W/"old"',
        "Wed, 13 Aug 2026 10:00:00 GMT",
    )
    return item


class TestDecisiveApply:
    """The derived fact decides and closes the check (#326).

    A lineage is decisive when its fetch row is ``PROCESSING`` — the blob apply
    leaves it so, and nothing else does.
    """

    async def _fetch(self, db_session, row) -> FetchCommand:
        return await db_session.get(FetchCommand, row.fetch_command_id)

    async def _item(self, db_session, row) -> WatchedItem:
        return await db_session.get(WatchedItem, row.watched_item_id)

    async def test_a_first_answer_baselines_and_closes_the_check(self, db_session, monkeypatch):
        row = await _decisive(
            db_session, fetch_over={"etag": '"v1"'}, **_completed(spec_fingerprint="spec1:x")
        )
        _wire(db_session, monkeypatch)
        change = _spy_change_fact(monkeypatch)

        result = await apply_process_fact(row.command_id)

        fetch, item = await self._fetch(db_session, row), await self._item(db_session, row)
        assert result["applied"] is True and result["baseline_established"] is True
        assert fetch.status == FetchCommandStatus.SUCCEEDED
        assert fetch.applied_at is not None
        assert item.health_status == WatchHealthStatus.OK
        assert item.last_checked_at is not None
        assert item.last_observed_at is not None  # verified current (#264)
        assert item.processor_version == "0.19.7+1"
        # The pair is stored with the outcome it vouches for, keyed to the
        # processor version that produced it (#269 — a silent change in this
        # key is the wedge the issue exists to prevent).
        assert item.etag == '"v1"'
        assert item.validator_source_key == validator_source_key(
            effective_url=item.effective_url,
            source_specs=item.source_specs,
            generation="0.19.7+1",
        )
        (baseline,) = await _revisions(db_session, item.id)
        assert baseline.content_fingerprint == DIGEST
        assert baseline.spec_fingerprint == "spec1:x"
        assert baseline.processor_version == "0.19.7+1"
        # #367: the baseline is announced, carrying the fetch fact's provenance.
        sync = (
            await db_session.execute(
                select(PendingArchiverSync).where(PendingArchiverSync.watched_item_id == item.id)
            )
        ).scalar_one()
        assert sync.change_revision_id == baseline.id
        assert sync.blob_uri == fetch.blob_uri
        assert sync.blob_fingerprint == RAW_DIGEST
        assert sync.source_media_type == "text/html"
        assert sync.spec_fingerprint == "spec1:x"
        change.assert_not_called()
        (event,) = await _audits(db_session, EventType.CHECK_SNAPSHOT_CREATED)
        assert event.payload["source"] == "processor"

    async def test_a_200_without_validators_clears_the_stored_pair(self, db_session, monkeypatch):
        # Always an overwrite: the pair must describe the latest 200, so an
        # origin that stopped sending one must not leave the old one replayable.
        row = await _decisive(
            db_session,
            item_over={"etag": 'W/"stale"', "last_modified": "Mon, 11 Aug 2026 10:00:00 GMT"},
            **_completed(),
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        await apply_process_fact(row.command_id)

        item = await self._item(db_session, row)
        assert item.etag is None
        assert item.last_modified is None

    async def test_a_browser_200_stores_no_pair_even_if_the_fact_carries_one(
        self, db_session, monkeypatch
    ):
        # #414: a rendered page has no upstream validator. Stored, a pair from a
        # browser fact keeps a matching key across a flip back to http, so the
        # first http command would replay it, take a 304, and keep the rendered
        # bytes as the baseline until the age ceiling forced a full fetch.
        row = await _decisive(
            db_session,
            item_over={"render": "browser"},
            fetch_over={"etag": '"rendered"', "last_modified": "Mon, 11 Aug 2026 10:00:00 GMT"},
            **_completed(),
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        await apply_process_fact(row.command_id)

        item = await self._item(db_session, row)
        assert (await self._fetch(db_session, row)).render == "browser"
        assert item.etag is None
        assert item.last_modified is None

    async def test_the_first_success_republishes_status_once(self, db_session, monkeypatch):
        # #264: a health transition defers a watch-status republish.
        row = await _decisive(db_session, **_completed())
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)

        await apply_process_fact(row.command_id)

        assert (await self._item(db_session, row)).health_status == WatchHealthStatus.OK
        republish.assert_awaited_once()

    async def test_an_unchanged_answer_names_a_renewal_in_its_audit(self, db_session, monkeypatch):
        """#293: the audit is the operator-visible surface, so a renewal is
        legible there; an unchanged check that renewed nothing leaves the key
        absent. Since #367 every full fetch of an unchanged page renews, a lone
        baseline included, so the one that does not is a declined renewal: a
        reference missing a wire-required field (CR 1)."""
        renewed = await _decisive(db_session, **_completed())
        plain = await _decisive(db_session, fetch_over={"media_type": None}, **_completed())
        for row in (renewed, plain):
            item = await self._item(db_session, row)
            item.processor_version = "0.19.7+1"
            db_session.add(
                ChangeRevision(
                    watched_item_id=item.id,
                    content_fingerprint=DIGEST,
                    captured_at=datetime.now(UTC) - timedelta(days=1),
                    content_size_bytes=10,
                    schema_version=1,
                )
            )
        await db_session.flush()
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        assert (await apply_process_fact(renewed.command_id))["renewal_enqueued"] is True
        assert (await apply_process_fact(plain.command_id))["renewal_enqueued"] is False

        events = {
            e.payload["watched_item_id"]: e.payload
            for e in await _audits(db_session, EventType.CHECK_NO_CHANGE)
        }
        assert events[str(renewed.watched_item_id)]["renewal_enqueued"] is True
        assert "renewal_enqueued" not in events[str(plain.watched_item_id)]

    async def test_a_new_digest_is_a_change(self, db_session, monkeypatch):
        row = await _decisive(db_session, **_completed(output_digest=OTHER_DIGEST))
        item = await self._item(db_session, row)
        db_session.add(
            ChangeRevision(
                watched_item_id=item.id,
                content_fingerprint=DIGEST,
                captured_at=datetime.now(UTC) - timedelta(days=1),
                content_size_bytes=10,
                schema_version=1,
                processor_version="0.19.7+1",
            )
        )
        item.processor_version = "0.19.7+1"
        await db_session.flush()
        _wire(db_session, monkeypatch)
        change = _spy_change_fact(monkeypatch)

        result = await apply_process_fact(row.command_id)

        assert result["changed"] is True
        change.assert_called_once()
        sync = (
            await db_session.execute(
                select(PendingArchiverSync).where(PendingArchiverSync.watched_item_id == item.id)
            )
        ).scalar_one()
        # Raw-blob provenance still comes from the fetch fact.
        assert sync.blob_uri == (await self._fetch(db_session, row)).blob_uri
        assert sync.blob_fingerprint == RAW_DIGEST
        assert sync.source_media_type == "text/html"

    async def test_empty_on_the_last_spec_is_an_extraction_failure(self, db_session, monkeypatch):
        row = await _decisive(
            db_session,
            specs=(SPEC_A,),
            item_over={"etag": '"old"', "validator_source_key": "sha256:k"},
            **_empty(),
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        result = await apply_process_fact(row.command_id)

        fetch, item = await self._fetch(db_session, row), await self._item(db_session, row)
        assert result == {"error": "extraction_failed"}
        assert fetch.status == FetchCommandStatus.FAILED
        assert fetch.failure_reason == "processing_failed"
        assert "empty" in fetch.failure_detail
        assert item.health_status == WatchHealthStatus.ERROR
        assert item.last_observed_at is None  # #258: nothing was verified
        assert item.etag is None  # #269: the next fetch is in full
        assert await _revisions(db_session, item.id) == []
        assert len(await _audits(db_session, EventType.CHECK_EXTRACTION_FAILED)) == 1

    @pytest.mark.parametrize(
        "reason",
        ["extraction_error", "attempts_exhausted", "unsupported_media_type", "invalid_input"],
    )
    async def test_a_terminal_failure_is_an_extraction_failure(
        self, db_session, monkeypatch, reason
    ):
        # invalid_input included: the processor refused the reference itself,
        # and a re-fetch would mint the same kind of reference again.
        row = await _decisive(
            db_session,
            status=ProcessCommandStatus.FAILED,
            fact_at=datetime.now(UTC),
            failure_reason=reason,
            failure_detail="dead-lettered: parser blew up",
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        result = await apply_process_fact(row.command_id, bus_client=client)

        fetch = await self._fetch(db_session, row)
        assert result == {"error": "extraction_failed"}
        assert fetch.status == FetchCommandStatus.FAILED
        assert fetch.failure_reason == "processing_failed"
        (event,) = await _audits(db_session, EventType.CHECK_EXTRACTION_FAILED)
        assert event.payload["detail"] == f"{reason}: dead-lettered: parser blew up"
        assert await client.xlen("content.fetch") == 0

    async def test_input_unreadable_re_fetches_under_the_same_intent(self, db_session, monkeypatch):
        row = await _decisive(
            db_session,
            status=ProcessCommandStatus.FAILED,
            fact_at=datetime.now(UTC),
            failure_reason="input_unreadable",
            failure_detail="blob gone",
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        result = await apply_process_fact(row.command_id, bus_client=client)

        fetch = await self._fetch(db_session, row)
        assert fetch.status == FetchCommandStatus.EXPIRED
        reissued = await db_session.get(FetchCommand, result["reissued"])
        assert reissued.intent_id == fetch.intent_id
        assert reissued.reissue_count == 1
        assert await client.xlen("content.fetch") == 1
        item = await self._item(db_session, row)
        assert item.health_status != WatchHealthStatus.ERROR

    async def _unreadable_with_a_replayable_pair(
        self, db_session, monkeypatch, **fields
    ) -> ProcessCommand:
        """#361: a replayable pair (``_seed_replayable_pair``), and the
        processor could not read the bytes behind its stamp. ``fields`` go to
        the process row — the #362 cap test sets its ``reissue_count``."""
        row = await _decisive(
            db_session,
            status=ProcessCommandStatus.FAILED,
            fact_at=datetime.now(UTC),
            failure_reason="input_unreadable",
            failure_detail="blob gone",
            **fields,
        )
        await _seed_replayable_pair(db_session, monkeypatch, row)
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        return row

    async def test_input_unreadable_re_fetches_without_validators(self, db_session, monkeypatch):
        # The stamp vouches for bytes nobody could read: a 304 would close the
        # check with no bytes and no #293 renewal.
        row = await self._unreadable_with_a_replayable_pair(db_session, monkeypatch)

        result = await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        reissued = await db_session.get(FetchCommand, result["reissued"])
        assert reissued.forced_full_fetch is True
        assert reissued.request_etag is None
        assert reissued.request_last_modified is None

    async def test_the_forced_re_fetch_stays_forced_down_its_lineage(self, db_session, monkeypatch):
        # A lineage that has already lost its bytes: the reaper's re-issue of
        # the forced re-fetch inherits the intent (CR-1) rather than replaying.
        row = await self._unreadable_with_a_replayable_pair(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()
        result = await apply_process_fact(row.command_id, bus_client=client)
        reissued = await db_session.get(FetchCommand, result["reissued"])
        reissued.status = FetchCommandStatus.EXPIRED

        again_id = await reissue_fetch_command(
            db_session, await self._item(db_session, row), reissued, client
        )

        again = await db_session.get(FetchCommand, again_id)
        assert again.forced_full_fetch is True
        assert again.request_etag is None

    async def test_input_unreadable_at_the_cap_fails_the_check(self, db_session, monkeypatch):
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "2")
        # The process leg re-issued past the fetch leg: the lineage counts both.
        row = await _decisive(
            db_session,
            fetch_over={"reissue_count": 1},
            status=ProcessCommandStatus.FAILED,
            fact_at=datetime.now(UTC),
            failure_reason="input_unreadable",
            reissue_count=2,
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        client = fakeredis.FakeAsyncRedis()

        result = await apply_process_fact(row.command_id, bus_client=client)

        fetch = await self._fetch(db_session, row)
        assert result["error"] == "blob_unreadable"
        assert fetch.status == FetchCommandStatus.FAILED
        assert fetch.failure_reason == "blob_unreadable"
        assert (await self._item(db_session, row)).health_status == WatchHealthStatus.ERROR
        assert await client.xlen("content.fetch") == 0

    async def test_input_unreadable_at_the_cap_forgets_the_pair(self, db_session, monkeypatch):
        # #362: the item re-enters normal scheduling unforced, and the stamp
        # names bytes nobody could read — a replayed pair's 304 would flip
        # ERROR to OK with no bytes and no #293 renewal.
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "1")
        row = await self._unreadable_with_a_replayable_pair(
            db_session, monkeypatch, reissue_count=1
        )

        result = await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert result["error"] == "blob_unreadable"
        item = await self._item(db_session, row)
        # What committed, not the identity map: the clear must precede
        # record_check_failure's commit, and nothing on this path commits after.
        await db_session.refresh(item)
        assert (item.etag, item.last_modified, item.validator_source_key) == (None, None, None)
        nxt = await create_fetch_command(db_session, item, now=datetime.now(UTC))
        assert (nxt.request_etag, nxt.request_last_modified) == (None, None)

    async def test_a_superseded_occasion_writes_nothing(self, db_session, monkeypatch):
        row = await _decisive(db_session, **_completed())
        item = await self._item(db_session, row)
        fetch = await self._fetch(db_session, row)
        newer = await create_fetch_command(
            db_session, item, now=fetch.issued_at + timedelta(minutes=5)
        )
        newer.status = FetchCommandStatus.SUCCEEDED
        newer.applied_at = newer.issued_at
        await db_session.flush()
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        result = await apply_process_fact(row.command_id)

        assert result == {"skipped": True, "reason": "superseded"}
        assert fetch.status == FetchCommandStatus.SUPERSEDED
        assert await _revisions(db_session, item.id) == []


class TestDecisiveReaper:
    """The reaper's give-ups close a decisive check (#326's downtime rule).

    Held, an item waits — *processing delayed*, never ERROR. Past the hard
    limit or the re-issue cap, the fetch row fails ``processing_timeout`` and
    the item goes ERROR, so the one-open-command gate lifts.
    """

    def _stale(self):
        return datetime.now(UTC) - timedelta(hours=1)

    async def _fetch(self, db_session, row) -> FetchCommand:
        return await db_session.get(FetchCommand, row.fetch_command_id)

    async def test_held_items_wait_without_error(self, db_session, monkeypatch, caplog):
        row = await _decisive(db_session, issued_at=self._stale())
        _spy_change_fact(monkeypatch)

        with caplog.at_level(logging.WARNING):
            result = await reap_process_commands(
                session=db_session, bus_client=fakeredis.FakeAsyncRedis()
            )

        assert result["held"] == 1
        item = await db_session.get(WatchedItem, row.watched_item_id)
        assert item.health_status != WatchHealthStatus.ERROR
        assert (await self._fetch(db_session, row)).status == FetchCommandStatus.PROCESSING
        (line,) = [r for r in caplog.records if "processing delayed" in r.getMessage()]
        assert line.watched_item_ids == [str(row.watched_item_id)]

    async def test_the_hard_limit_fails_the_check(self, db_session, monkeypatch):
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        row = await _decisive(db_session, issued_at=datetime.now(UTC) - timedelta(hours=3))
        _spy_change_fact(monkeypatch)

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        fetch = await self._fetch(db_session, row)
        assert result["hard_limited"] == 1
        assert row.status == ProcessCommandStatus.EXPIRED
        assert fetch.status == FetchCommandStatus.FAILED
        assert fetch.failure_reason == "processing_timeout"
        assert fetch.applied_at is not None
        item = await db_session.get(WatchedItem, row.watched_item_id)
        assert item.health_status == WatchHealthStatus.ERROR
        # The processor's fault, not the spec's: its own event (#386).
        (event,) = await _audits(db_session, EventType.CHECK_PROCESSING_FAILED)
        assert event.payload["reason"] == "processing_timeout"
        assert await _audits(db_session, EventType.CHECK_EXTRACTION_FAILED) == []

    async def test_the_hard_limit_forgets_the_pair(self, db_session, monkeypatch):
        # #363: the blob leg stamped the item and the processor never judged
        # the bytes — a replayed pair's 304 would flip ERROR to OK with no
        # #293 renewal. One branch is enough: all three share _end_lineage.
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        row = await _decisive(db_session, issued_at=datetime.now(UTC) - timedelta(hours=3))
        item = await _seed_replayable_pair(db_session, monkeypatch, row)
        _spy_change_fact(monkeypatch)

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        assert result["hard_limited"] == 1
        # What committed: the clear must precede record_check_failure's commit.
        await db_session.refresh(item)
        assert (item.etag, item.last_modified, item.validator_source_key) == (None, None, None)
        nxt = await create_fetch_command(db_session, item, now=datetime.now(UTC))
        assert (nxt.request_etag, nxt.request_last_modified) == (None, None)

    async def test_the_re_issue_cap_fails_the_check(self, db_session, monkeypatch):
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "2")
        await _command(db_session, issued_at=datetime.now(UTC), **_completed())  # read past
        row = await _decisive(db_session, issued_at=self._stale(), reissue_count=2)
        _spy_change_fact(monkeypatch)

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        assert result["capped"] == 1
        assert (await self._fetch(db_session, row)).failure_reason == "processing_timeout"


def _failed(reason: str, detail: str = "boom") -> dict:
    return {
        "status": ProcessCommandStatus.FAILED,
        "fact_at": datetime.now(UTC),
        "failure_reason": reason,
        "failure_detail": detail,
    }


class TestHealthReasons:
    """#370: each derived-leg ending writes its Watcher-owned
    ``WatchHealthReason`` (cannobserv#565) — never a status code, which only a
    fetch failure carries — and a success clears both levels."""

    async def _item(self, db_session, row) -> WatchedItem:
        item = await db_session.get(WatchedItem, row.watched_item_id)
        await db_session.refresh(item)  # what committed
        return item

    @pytest.mark.parametrize(
        "fields",
        [_empty(), _failed("extraction_error"), _failed("invalid_input")],
        ids=["empty", "extraction_error", "invalid_input"],
    )
    async def test_an_extraction_failure_is_processing_failed(
        self, db_session, monkeypatch, fields
    ):
        row = await _decisive(
            db_session,
            specs=(SPEC_A,),
            item_over={"health_reason": "http_status", "health_status_code": 503},
            **fields,
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        item = await self._item(db_session, row)
        assert (item.health_reason, item.health_status_code) == ("processing_failed", None)

    async def test_input_unreadable_at_the_cap_is_blob_unreadable(self, db_session, monkeypatch):
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "1")
        row = await _decisive(db_session, reissue_count=1, **_failed("input_unreadable"))
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert (await self._item(db_session, row)).health_reason == "blob_unreadable"

    async def test_a_give_up_is_processing_timeout(self, db_session, monkeypatch):
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        row = await _decisive(db_session, issued_at=datetime.now(UTC) - timedelta(hours=3))
        _spy_change_fact(monkeypatch)

        await reap_process_commands(session=db_session, bus_client=fakeredis.FakeAsyncRedis())

        assert (await self._item(db_session, row)).health_reason == "processing_timeout"

    async def test_a_success_clears_both(self, db_session, monkeypatch):
        row = await _decisive(
            db_session,
            item_over={
                "health_status": WatchHealthStatus.ERROR,
                "health_reason": "http_status",
                "health_status_code": 503,
            },
            **_completed(),
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)

        await apply_process_fact(row.command_id)

        item = await self._item(db_session, row)
        assert item.health_status == WatchHealthStatus.OK
        assert (item.health_reason, item.health_status_code) == (None, None)


class TestDeadLettered:
    """#386: Processor's two caps blame different parties (cannobserv#536).

    The **strike cap** — every attempt timed out, crashed or raised outside the
    parser, caught by the handler — sends ``attempts_exhausted``
    (cannobserv#887), or ``extraction_error`` from a Processor before
    processor#224. Either way it is the extraction-failure path: a timeout or
    crash can't be told from a document that defeats the parser, which the
    token now names instead of sharing ``extraction_error``. The **escape
    cap** — the attempt at the cap raised past the handler, and the command
    goes to ``content.process.dlq`` — sends
    ``dead_lettered``. That one judged nothing and is the processor's fault: a
    processor-fault failure that clears the validators and never re-fetches,
    the shape a processing timeout already takes, audited
    ``CHECK_PROCESSING_FAILED`` rather than ``CHECK_EXTRACTION_FAILED``.
    """

    async def _decide(self, db_session, monkeypatch, fields):
        row = await _decisive(
            db_session,
            item_over={"etag": '"old"', "validator_source_key": "sha256:k"},
            **fields,
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        self.client = fakeredis.FakeAsyncRedis()
        result = await apply_process_fact(row.command_id, bus_client=self.client)
        fetch = await db_session.get(FetchCommand, row.fetch_command_id)
        item = await db_session.get(WatchedItem, row.watched_item_id)
        await db_session.refresh(item)
        return result, fetch, item

    @pytest.mark.parametrize("reason", ["attempts_exhausted", "extraction_error"])
    async def test_the_strike_cap_is_an_extraction_failure(self, db_session, monkeypatch, reason):
        # extraction_error: the strike cap from a Processor before processor#224.
        result, fetch, item = await self._decide(
            db_session, monkeypatch, _failed(reason, "gave up on attempt 3: timed out")
        )

        assert result == {"error": "extraction_failed"}
        assert fetch.failure_reason == "processing_failed"
        assert item.health_reason == "processing_failed"
        assert item.etag is None
        (event,) = await _audits(db_session, EventType.CHECK_EXTRACTION_FAILED)
        assert event.payload["reason"] == "processing_failed"
        assert await _audits(db_session, EventType.CHECK_PROCESSING_FAILED) == []

    async def test_the_escape_cap_blames_the_processor(self, db_session, monkeypatch):
        detail = "dead-lettered: gave up on attempt 3: KeyError('x')"
        result, fetch, item = await self._decide(
            db_session, monkeypatch, _failed("dead_lettered", detail)
        )

        assert result == {"error": "dead_lettered"}
        assert fetch.status == FetchCommandStatus.FAILED
        assert fetch.failure_reason == "dead_lettered"
        assert fetch.failure_detail == detail
        assert fetch.applied_at is not None
        assert item.health_status == WatchHealthStatus.ERROR
        assert (item.health_reason, item.health_status_code) == ("dead_lettered", None)
        assert item.last_observed_at is None  # nothing was verified
        # A dead-letter judged nothing: the pair can't vouch for the bytes.
        assert (item.etag, item.validator_source_key) == (None, None)
        # Terminal, no re-fetch (only input_unreadable re-fetches).
        assert await self.client.xlen("content.fetch") == 0
        (event,) = await _audits(db_session, EventType.CHECK_PROCESSING_FAILED)
        assert (event.payload["reason"], event.payload["detail"]) == ("dead_lettered", detail)
        assert await _audits(db_session, EventType.CHECK_EXTRACTION_FAILED) == []
        # The edge Archiver notifies from carries the processor's reason (#376).
        (fact,) = (await db_session.execute(select(PendingWatchEvent))).scalars().all()
        assert fact.event_type == "watch_error"
        assert WatchErrorEmit.model_validate(fact.payload).reason == "dead_lettered"


class TestUnpublishedPastTheHardLimit:
    """CR 6: a command the bus never accepted still ends at the hard limit.

    The sweep retries a refused publish every minute (a broker ACL
    ``NoPermissionError`` is transient by policy), so without this a decisive
    check would sit ``PROCESSING`` forever: never re-checked, never ERROR.
    """

    async def test_a_decisive_check_fails(self, db_session, monkeypatch):
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        row = await _decisive(
            db_session,
            issued_at=datetime.now(UTC) - timedelta(hours=3),
            status=ProcessCommandStatus.PENDING_PUBLISH,
        )
        _spy_change_fact(monkeypatch)

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        fetch = await db_session.get(FetchCommand, row.fetch_command_id)
        assert result["hard_limited"] == 1
        assert row.status == ProcessCommandStatus.EXPIRED
        assert fetch.status == FetchCommandStatus.FAILED
        assert fetch.failure_reason == "processing_timeout"
        item = await db_session.get(WatchedItem, row.watched_item_id)
        assert item.health_status == WatchHealthStatus.ERROR

    async def test_a_closed_checks_lineage_just_expires(self, db_session, monkeypatch):
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        row = await _command(
            db_session,
            issued_at=datetime.now(UTC) - timedelta(hours=3),
            status=ProcessCommandStatus.PENDING_PUBLISH,
        )

        await reap_process_commands(session=db_session, bus_client=fakeredis.FakeAsyncRedis())

        assert row.status == ProcessCommandStatus.EXPIRED
        fetch = await db_session.get(FetchCommand, row.fetch_command_id)
        assert fetch.status == FetchCommandStatus.SUCCEEDED

    async def test_a_recent_unpublished_command_is_left_to_the_sweep(self, db_session, monkeypatch):
        row = await _decisive(db_session, status=ProcessCommandStatus.PENDING_PUBLISH)

        result = await reap_process_commands(
            session=db_session, bus_client=fakeredis.FakeAsyncRedis()
        )

        assert result["hard_limited"] == 0
        assert row.status == ProcessCommandStatus.PENDING_PUBLISH


class TestProcessorEndToEnd:
    """Blob applied → command → fake processor → fact → the check decided (#326).

    The fake answers with a digest of its own choosing: Watcher never computes
    one, so the only claim is that the reported digest becomes the fingerprint.
    """

    SPECS = [{"extraction": {"algorithm": "css", "selector": "main"}, "schema_version": 1}]

    async def _occasion(self, db_session, wi, client, **fact):
        fetch = await create_fetch_command(db_session, wi, now=datetime.now(UTC))
        fetch.status = FetchCommandStatus.IN_FLIGHT
        fetch.published_at = fetch.fact_at = datetime.now(UTC)
        fetch.blob_uri = "gs://co-gcs-blobs/blobs/never-read.bin"
        fetch.content_fingerprint = RAW_DIGEST
        fetch.media_type = "text/html"
        for key, value in fact.items():
            setattr(fetch, key, value)
        await db_session.flush()
        result = await apply_fetch_blob(fetch.command_id, bus_client=client)
        assert "processing" in result
        return fetch

    def _answer(self, command, text: bytes):
        event = ProcessingCompleteEmit(
            occurred_at=datetime.now(UTC),
            command_id=command.command_id,
            info_source_id=command.info_source_id,
            empty=False,
            output_digest=f"sha256:{hashlib.sha256(text).hexdigest()}",
            output_uri="gs://co-gcs-processor/blobs/x.bin",
            output_size_bytes=len(text),
            output_media_type=CANONICAL_TEXT_MEDIA_TYPE,
            spec_schema_version=1,
            processor_version="0.19.7+1",
            spec_fingerprint="spec1:sha256:" + "cd" * 32,
        )
        return from_wire(to_wire(event), topic=streams.CONTENT_DERIVED, message_id="1-1")

    async def _latest_command(self, client):
        ((_, fields),) = (await client.xrevrange(streams.CONTENT_PROCESS, count=1))[:1]
        frame = {k.decode(): v.decode() for k, v in fields.items()}
        return from_wire(frame, topic=streams.CONTENT_PROCESS).payload

    async def _decide(self, db_session, client, text: bytes):
        async def _apply_now(command_id):
            await apply_process_fact(command_id, bus_client=client)

        command = await self._latest_command(client)
        await process_derived_message(db_session, self._answer(command, text), defer=_apply_now)

    def _wired(self, db_session, monkeypatch):
        _wire(db_session, monkeypatch)
        monkeypatch.setattr(fc_mod, "get_session_factory", pc_mod.get_session_factory)
        return _spy_change_fact(monkeypatch)

    async def test_baseline_then_a_change(self, db_session, monkeypatch):
        change = self._wired(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()
        wi = await make_watched_item(
            db_session, primary_url="https://lcb.wa.gov/boardmeetings", source_specs=self.SPECS
        )

        for text in (b"Board meets Tuesday", b"Board meets Thursday"):
            fetch = await self._occasion(db_session, wi, client)
            await self._decide(db_session, client, text)
            assert fetch.status == FetchCommandStatus.SUCCEEDED

        _baseline, changed = await _revisions(db_session, wi.id)
        # The processor's digest is the stored fingerprint, byte for byte.
        assert changed.content_fingerprint == (
            f"sha256:{hashlib.sha256(b'Board meets Thursday').hexdigest()}"
        )
        assert wi.health_status == WatchHealthStatus.OK
        change.assert_called_once()
        assert await get_open_command(db_session, wi.id) is None

    async def test_a_redirect_keys_the_pair_to_the_items_own_url(self, db_session, monkeypatch):
        """Both legs, through a redirect: Archiver is authoritative for
        ``effective_url``, so the blob leg leaves it alone and the derived leg
        keys the pair to it. Until #380 a PROBING item's first fact moved the
        URL to ``final_url`` instead (CR-4)."""
        self._wired(db_session, monkeypatch)
        client = fakeredis.FakeAsyncRedis()
        wi = await make_watched_item(
            db_session, primary_url="https://lcb.wa.gov/notices", source_specs=self.SPECS
        )

        await self._occasion(
            db_session, wi, client, etag='W/"v2"', final_url="https://www.lcb.wa.gov/notices"
        )
        await self._decide(db_session, client, b"Notices")

        assert wi.effective_url == "https://lcb.wa.gov/notices"
        assert wi.health_status == WatchHealthStatus.OK
        assert wi.etag == 'W/"v2"'
        assert wi.validator_source_key == validator_source_key(
            effective_url="https://lcb.wa.gov/notices",
            source_specs=self.SPECS,
            generation="0.19.7+1",
        )


class TestWatchEventFacts:
    """#369 on the derived leg, end to end through ``apply_process_fact``:
    every way a check ends here either commits the one fact its edge owes —
    with the reason the item's health records — or commits none."""

    async def _decide(self, db_session, monkeypatch, *, item_over=None, prior=None, **fields):
        row = await _decisive(db_session, specs=(SPEC_A,), item_over=item_over, **fields)
        item = await db_session.get(WatchedItem, row.watched_item_id)
        if prior is not None:
            db_session.add(
                ChangeRevision(
                    watched_item_id=item.id,
                    content_fingerprint=prior,
                    captured_at=datetime.now(UTC) - timedelta(days=1),
                    content_size_bytes=10,
                    schema_version=1,
                    processor_version="0.19.7+1",
                )
            )
            item.processor_version = "0.19.7+1"
            await db_session.flush()
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())
        await db_session.refresh(item)
        return row, item

    async def _facts(self, db_session) -> list[PendingWatchEvent]:
        stmt = select(PendingWatchEvent).order_by(PendingWatchEvent.id)
        return list((await db_session.execute(stmt)).scalars().all())

    async def test_a_change_commits_its_fact_with_the_stored_text(self, db_session, monkeypatch):
        row, item = await self._decide(
            db_session, monkeypatch, prior=DIGEST, **_completed(output_digest=OTHER_DIGEST)
        )

        [fact] = await self._facts(db_session)
        emit = ChangeDetectedEmit.model_validate(fact.payload)
        assert (emit.previous_fingerprint, emit.current_fingerprint) == (DIGEST, OTHER_DIGEST)
        assert emit.current_text_uri == row.output_uri

    @pytest.mark.parametrize(
        ("fields", "prior"),
        [
            pytest.param(_completed(), None, id="baseline"),
            pytest.param(_completed(), DIGEST, id="renewal"),
        ],
    )
    async def test_no_content_change_commits_no_fact(self, db_session, monkeypatch, fields, prior):
        await self._decide(db_session, monkeypatch, prior=prior, **fields)

        assert await self._facts(db_session) == []

    @pytest.mark.parametrize(
        ("fields", "reason"),
        [
            pytest.param(_empty(), "processing_failed", id="empty"),
            pytest.param(_failed("extraction_error"), "processing_failed", id="extraction_error"),
            pytest.param(_failed("dead_lettered"), "dead_lettered", id="dead_lettered"),
        ],
    )
    async def test_a_failed_check_sends_the_items_health_reason(
        self, db_session, monkeypatch, fields, reason
    ):
        """The extraction-failure path sends ``processing_failed``, whatever
        the notification's metadata calls it (``extraction_failed``)."""
        _row, item = await self._decide(db_session, monkeypatch, **fields)

        [fact] = await self._facts(db_session)
        emit = WatchErrorEmit.model_validate(fact.payload)
        assert emit.reason == item.health_reason == reason
        assert emit.status_code is None

    async def test_input_unreadable_at_the_cap_is_blob_unreadable(self, db_session, monkeypatch):
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "1")

        await self._decide(db_session, monkeypatch, reissue_count=1, **_failed("input_unreadable"))

        [fact] = await self._facts(db_session)
        assert fact.payload["reason"] == "blob_unreadable"

    async def test_a_give_up_is_processing_timeout(self, db_session, monkeypatch):
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        await _decisive(db_session, issued_at=datetime.now(UTC) - timedelta(hours=3))
        _spy_change_fact(monkeypatch)

        await reap_process_commands(session=db_session, bus_client=fakeredis.FakeAsyncRedis())

        [fact] = await self._facts(db_session)
        assert fact.payload["reason"] == "processing_timeout"

    async def test_a_processor_success_out_of_error_recovers(self, db_session, monkeypatch):
        started = datetime.now(UTC) - timedelta(hours=2)
        _row, item = await self._decide(
            db_session,
            monkeypatch,
            item_over={"health_status": WatchHealthStatus.ERROR, "error_since": started},
            **_completed(),
        )

        [fact] = await self._facts(db_session)
        assert fact.event_type == "watch_recovered"
        assert WatchRecoveredEmit.model_validate(fact.payload).error_since == started
        assert item.error_since is None


class TestCommandedCheckRepublish:
    """#371: a ``watch_check``'s completion republishes ``info.watch-status``,
    whatever the outcome. The outcome is a level there (``last_full_fetch_at``
    past ``requested_at``, plus ``health``), and the stream otherwise publishes
    only on a health transition, so a steady item's check would show at the
    next periodic tick. Each test holds the item steady, so a republish is the
    command's and not a transition's."""

    async def _run(self, db_session, monkeypatch, *, commanded, health, **fields) -> AsyncMock:
        row = await _decisive(
            db_session,
            fetch_over={"check_command_id": "01CHECK" if commanded else None},
            item_over={"health_status": health},
            **fields,
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)
        await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())
        return republish

    async def test_a_commanded_success_republishes(self, db_session, monkeypatch):
        republish = await self._run(
            db_session, monkeypatch, commanded=True, health=WatchHealthStatus.OK, **_completed()
        )
        republish.assert_awaited_once()

    @pytest.mark.parametrize(
        ("fields", "health"),
        [
            pytest.param(_completed(), WatchHealthStatus.OK, id="success"),
            pytest.param(
                _failed("extraction_error"), WatchHealthStatus.ERROR, id="extraction-failure"
            ),
        ],
    )
    async def test_an_inactive_items_check_completes_like_any_other(
        self, db_session, monkeypatch, fields, health
    ):
        """#540: a check on an unwatched item is applied and announced too. A
        gate on ``is_active`` here would leave Archiver's command unanswered."""
        row = await _decisive(
            db_session,
            fetch_over={"check_command_id": "01CHECK"},
            item_over={"health_status": health, "is_active": False, "last_checked_at": None},
            **fields,
        )
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)

        await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        republish.assert_awaited_once()
        item = (await db_session.execute(select(WatchedItem))).scalar_one()
        await db_session.refresh(item)
        assert item.health_status == health
        assert item.last_checked_at is not None
        assert item.is_active is False

    async def test_a_scheduled_success_still_does_not(self, db_session, monkeypatch):
        republish = await self._run(
            db_session, monkeypatch, commanded=False, health=WatchHealthStatus.OK, **_completed()
        )
        republish.assert_not_awaited()

    async def test_a_commanded_extraction_failure_republishes(self, db_session, monkeypatch):
        republish = await self._run(
            db_session,
            monkeypatch,
            commanded=True,
            health=WatchHealthStatus.ERROR,
            **_failed("extraction_error"),
        )
        republish.assert_awaited_once()

    async def test_a_commanded_unreadable_blob_at_the_cap_republishes(
        self, db_session, monkeypatch
    ):
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "0")
        republish = await self._run(
            db_session,
            monkeypatch,
            commanded=True,
            health=WatchHealthStatus.ERROR,
            **_failed("input_unreadable"),
        )
        republish.assert_awaited_once()

    async def test_a_commanded_processor_timeout_republishes(self, db_session, monkeypatch):
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        row = await _decisive(
            db_session,
            issued_at=datetime.now(UTC) - timedelta(hours=3),
            fetch_over={"check_command_id": "01CHECK"},
            item_over={"health_status": WatchHealthStatus.ERROR},
        )
        _spy_change_fact(monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)

        await reap_process_commands(session=db_session, bus_client=fakeredis.FakeAsyncRedis())

        assert (await db_session.get(FetchCommand, row.fetch_command_id)).applied_at is not None
        republish.assert_awaited_once()

    async def test_a_superseded_commanded_check_republishes(self, db_session, monkeypatch):
        """CR 2: the newer check that superseded it may not republish itself."""
        row = await _decisive(
            db_session, fetch_over={"check_command_id": "01CHECK"}, **_completed()
        )
        item = await db_session.get(WatchedItem, row.watched_item_id)
        fetch = await db_session.get(FetchCommand, row.fetch_command_id)
        newer = await create_fetch_command(
            db_session, item, now=fetch.issued_at + timedelta(minutes=5)
        )
        newer.status = FetchCommandStatus.SUCCEEDED
        newer.applied_at = newer.issued_at
        await db_session.flush()
        _wire(db_session, monkeypatch)
        _spy_change_fact(monkeypatch)
        republish = AsyncMock()
        monkeypatch.setattr(fc_mod, "defer_status_republish", republish)

        result = await apply_process_fact(row.command_id)

        assert result["reason"] == "superseded"
        republish.assert_awaited_once()


class TestExtractorUpgrade:
    """#569: a text that moved under a new Processor version is compared, not
    assumed. The previous bytes go through the new Processor, and only the same
    new text — or the same bytes to begin with — says the extractor did it.
    """

    async def _comparison(self, db_session, row) -> ProcessCommand:
        stmt = select(ProcessCommand).where(ProcessCommand.compares_command_id == row.command_id)
        return (await db_session.execute(stmt)).scalar_one()

    async def _fetch(self, db_session, row) -> FetchCommand:
        return await db_session.get(FetchCommand, row.fetch_command_id)

    async def _asked(self, db_session, monkeypatch, **over):
        """The check up to the point where its comparison is on the bus."""
        row, item, run = await _upgraded(db_session, **over)
        _wire(db_session, monkeypatch)
        change = _spy_change_fact(monkeypatch)
        client = fakeredis.FakeAsyncRedis()
        await apply_process_fact(row.command_id, bus_client=client)
        return row, item, run, await self._comparison(db_session, row), change, client

    async def _settle(self, db_session, command, **fields):
        for key, value in fields.items():
            setattr(command, key, value)
        await db_session.flush()

    async def _notified(self, db_session, item, change, verdict):
        change.assert_called_once()
        assert change.call_args.kwargs["extraction_changed"] is None
        assert item.last_changed_at is not None
        assert item.processor_version == NEW_VERSION
        assert await _audits(db_session, EventType.CHECK_REBASELINED) == []
        (event,) = await _audits(db_session, EventType.CHECK_SNAPSHOT_CREATED)
        assert event.payload["changed"] is True
        assert event.payload["upgrade_verdict"] == verdict

    async def _silent(self, db_session, item, change, verdict):
        change.assert_not_called()
        assert item.last_changed_at is None
        assert item.processor_version == NEW_VERSION
        (event,) = await _audits(db_session, EventType.CHECK_REBASELINED)
        assert event.payload["verdict"] == verdict
        (event,) = await _audits(db_session, EventType.CHECK_SNAPSHOT_CREATED)
        assert event.payload["rebaselined"] is True
        assert event.payload["upgrade_verdict"] == verdict

    async def test_different_bytes_are_re_extracted_before_anything_is_decided(
        self, db_session, monkeypatch
    ):
        row, item, run, asked, change, client = await self._asked(db_session, monkeypatch)

        # The previous bytes, as they were dispatched then, under the spec that
        # bound now.
        assert (asked.input_uri, asked.input_digest) == (run.input_uri, PREVIOUS_RAW)
        assert asked.media_type == run.media_type
        assert (asked.source_spec, asked.spec_index) == (row.source_spec, row.spec_index)
        assert asked.fetch_command_id == row.fetch_command_id
        assert asked.command_id != row.command_id
        assert asked.status == ProcessCommandStatus.IN_FLIGHT
        assert await client.xlen("content.process") == 1
        # Nothing is decided: the check is open and the history untouched.
        assert row.applied_at is not None
        assert (await self._fetch(db_session, row)).status == FetchCommandStatus.PROCESSING
        assert len(await _revisions(db_session, item.id)) == 1
        assert item.processor_version == OLD_VERSION
        assert await _audits(db_session, EventType.CHECK_SNAPSHOT_CREATED) == []
        change.assert_not_called()

    @pytest.mark.parametrize(
        ("answer", "verdict"),
        [
            pytest.param(_answer(output_digest=DIGEST), "page_changed", id="previous-text"),
            pytest.param(_answer(output_digest=THIRD_DIGEST), "both_changed", id="neither"),
            pytest.param(_empty(processor_version=NEW_VERSION), "both_changed", id="no-text"),
            pytest.param(_failed("input_unreadable"), "comparison_failed", id="blob-gone"),
            pytest.param(_failed("extraction_error"), "comparison_failed", id="refused"),
            pytest.param(_failed("dead_lettered"), "comparison_failed", id="dead-lettered"),
        ],
    )
    async def test_an_answer_that_is_not_the_new_text_notifies(
        self, db_session, monkeypatch, answer, verdict
    ):
        row, item, _run, asked, change, client = await self._asked(db_session, monkeypatch)
        await self._settle(db_session, asked, **answer)

        result = await apply_process_fact(asked.command_id, bus_client=client)

        assert result["changed"] is True
        await self._notified(db_session, item, change, verdict)
        fetch = await self._fetch(db_session, row)
        assert fetch.status == FetchCommandStatus.SUCCEEDED
        # A failed comparison is never the check's failure, and it neither
        # chains a spec nor re-fetches.
        assert item.health_status == WatchHealthStatus.OK
        assert await client.xlen("content.process") == 1
        assert await client.xlen("content.fetch") == 0
        # What is recorded is this check's text and bytes, not the comparison's.
        *_, latest = await _revisions(db_session, item.id)
        assert latest.content_fingerprint == OTHER_DIGEST
        sync = (
            await db_session.execute(
                select(PendingArchiverSync).where(PendingArchiverSync.watched_item_id == item.id)
            )
        ).scalar_one()
        assert sync.blob_fingerprint == RAW_DIGEST

    async def test_a_failed_comparison_says_why(self, db_session, monkeypatch, caplog):
        """CR 4: one verdict covers every failure, so the journal names it."""
        *_, asked, _change, client = await self._asked(db_session, monkeypatch)
        await self._settle(db_session, asked, **_failed("input_unreadable", "404"))

        with caplog.at_level(logging.WARNING):
            await apply_process_fact(asked.command_id, bus_client=client)

        (line,) = [r for r in caplog.records if "gave no verdict" in r.getMessage()]
        assert (line.command_id, line.status) == (asked.command_id, "failed")
        assert (line.failure_reason, line.failure_detail) == ("input_unreadable", "404")

    async def test_the_new_text_from_the_previous_bytes_re_baselines(self, db_session, monkeypatch):
        row, item, _run, asked, change, client = await self._asked(db_session, monkeypatch)
        await self._settle(db_session, asked, **_answer(output_digest=OTHER_DIGEST))

        result = await apply_process_fact(asked.command_id, bus_client=client)

        assert result["rebaselined"] is True
        await self._silent(db_session, item, change, "extractor_only")
        assert (await self._fetch(db_session, row)).status == FetchCommandStatus.SUCCEEDED

    @pytest.mark.parametrize("digest", [OTHER_DIGEST, DIGEST], ids=["new-text", "previous-text"])
    async def test_an_answer_from_another_version_proves_nothing(
        self, db_session, monkeypatch, caplog, digest
    ):
        """CR 6: a second deploy, or a rollback, while the comparison waited.
        Two things differ again, so even the new text cannot buy silence."""
        *_, item, _run, asked, change, client = await self._asked(db_session, monkeypatch)
        await self._settle(
            db_session, asked, **_answer(output_digest=digest, processor_version="0.21.0+1")
        )

        with caplog.at_level(logging.WARNING):
            await apply_process_fact(asked.command_id, bus_client=client)

        await self._notified(db_session, item, change, "comparison_failed")
        (line,) = [r for r in caplog.records if "another processor version" in r.getMessage()]
        assert line.command_id == asked.command_id
        assert (line.processor_version, line.comparison_processor_version) == (
            NEW_VERSION,
            "0.21.0+1",
        )

    async def _decided_at_once(self, db_session, monkeypatch, **over):
        row, item, _run = await _upgraded(db_session, **over)
        _wire(db_session, monkeypatch)
        change = _spy_change_fact(monkeypatch)
        client = fakeredis.FakeAsyncRedis()
        await apply_process_fact(row.command_id, bus_client=client)
        assert await client.xlen("content.process") == 0
        assert (await self._fetch(db_session, row)).status == FetchCommandStatus.SUCCEEDED
        return item, change

    async def test_identical_bytes_re_baseline_without_asking(self, db_session, monkeypatch):
        item, change = await self._decided_at_once(
            db_session, monkeypatch, previous_over={"raw_digest": RAW_DIGEST}
        )
        await self._silent(db_session, item, change, "same_bytes")

    async def test_no_stored_run_notifies(self, db_session, monkeypatch):
        item, change = await self._decided_at_once(db_session, monkeypatch, previous=False)
        await self._notified(db_session, item, change, "no_previous_run")

    async def test_an_expired_previous_blob_notifies(self, db_session, monkeypatch):
        expired = datetime.now(UTC) - timedelta(minutes=1)
        item, change = await self._decided_at_once(
            db_session, monkeypatch, previous_over={"blob_expires_at": expired}
        )
        await self._notified(db_session, item, change, "previous_blob_expired")

    async def test_an_unsendable_comparison_notifies(self, db_session, monkeypatch):
        """CR 5: a stored input a stricter co-core refuses. Raising here would
        retry the apply for ever instead of closing the check."""
        item, change = await self._decided_at_once(
            db_session, monkeypatch, previous_over={"input_digest": "sha256:" + PREVIOUS_RAW}
        )
        await self._notified(db_session, item, change, "comparison_failed")

    async def test_an_unknown_horizon_is_tried(self, db_session, monkeypatch):
        """NULL is unknown, not expired: the processor says if the blob is gone."""
        *_, asked, _change, _client = await self._asked(
            db_session, monkeypatch, previous_over={"blob_expires_at": None}
        )
        assert asked.status == ProcessCommandStatus.IN_FLIGHT

    async def test_the_newest_run_of_the_previous_text_is_the_one_compared(
        self, db_session, monkeypatch
    ):
        """The bytes can change while the text does not: the run that first
        recorded the revision may hold bytes several fetches old. A superseded
        run, another text's, and an earlier comparison are not candidates."""
        row, item, run = await _upgraded(db_session)
        await _previous_check(db_session, item, raw_digest="63" * 32, age_days=5)
        await _previous_check(
            db_session, item, raw_digest="64" * 32, output_digest=THIRD_DIGEST, age_days=0.5
        )
        await _previous_check(
            db_session,
            item,
            raw_digest="65" * 32,
            age_days=0.4,
            status=FetchCommandStatus.SUPERSEDED,
        )
        earlier = await _previous_check(db_session, item, raw_digest="66" * 32, age_days=0.3)
        earlier.compares_command_id = run.command_id
        await db_session.flush()
        _wire(db_session, monkeypatch)

        await apply_process_fact(row.command_id, bus_client=fakeredis.FakeAsyncRedis())

        assert (await self._comparison(db_session, row)).input_digest == PREVIOUS_RAW

    async def test_a_comparison_of_a_superseded_check_decides_nothing(
        self, db_session, monkeypatch
    ):
        """The newer check compared against the same previous text, so no change
        is lost by dropping this one."""
        row, item, _run, asked, change, client = await self._asked(db_session, monkeypatch)
        newer = await create_fetch_command(
            db_session, item, now=datetime.now(UTC) + timedelta(minutes=1)
        )
        newer.status = FetchCommandStatus.SUCCEEDED
        newer.applied_at = datetime.now(UTC)
        await self._settle(db_session, asked, **_answer(output_digest=DIGEST))

        result = await apply_process_fact(asked.command_id, bus_client=client)

        assert result == {"skipped": True, "reason": "superseded"}
        change.assert_not_called()
        assert len(await _revisions(db_session, item.id)) == 1

    @pytest.mark.parametrize(
        "status", [ProcessCommandStatus.IN_FLIGHT, ProcessCommandStatus.PENDING_PUBLISH]
    )
    async def test_an_unanswered_comparison_notifies_at_the_timeout(
        self, db_session, monkeypatch, status
    ):
        """No re-issue and no hold, processor up or down: this check's text is
        already known, so waiting could only delay the notice."""
        row, item, _run, asked, change, client = await self._asked(db_session, monkeypatch)
        await self._settle(
            db_session, asked, status=status, issued_at=datetime.now(UTC) - timedelta(hours=1)
        )

        result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["comparisons_expired"] == 1
        assert result["reissued"] == result["held"] == result["hard_limited"] == 0
        assert asked.status == ProcessCommandStatus.EXPIRED
        assert asked.applied_at is not None
        assert item.health_status == WatchHealthStatus.OK
        assert (await self._fetch(db_session, row)).status == FetchCommandStatus.SUCCEEDED
        assert await client.xlen("content.process") == 1
        await self._notified(db_session, item, change, "comparison_failed")

    async def test_one_comparison_that_cannot_close_does_not_stop_the_pass(
        self, db_session, monkeypatch, caplog
    ):
        """CR 1: its close raises on every pass, so aborting there would leave
        every other item's stalled commands unreaped for as long as it lasts."""
        *_, stuck, _change, client = await self._asked(db_session, monkeypatch)
        await self._settle(db_session, stuck, issued_at=datetime.now(UTC) - timedelta(hours=2))
        monkeypatch.setenv(PROCESS_COMMAND_HARD_LIMIT_ENV, "7200")
        other = await _command(db_session, issued_at=datetime.now(UTC) - timedelta(hours=3))
        await db_session.commit()
        monkeypatch.setattr(pc_mod, "_decide", AsyncMock(side_effect=RuntimeError("boom")))

        with caplog.at_level(logging.ERROR):
            result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["comparisons_expired"] == 0
        assert result["hard_limited"] == 1
        await db_session.refresh(stuck)
        await db_session.refresh(other)
        assert stuck.status == ProcessCommandStatus.IN_FLIGHT  # the next pass retries it
        assert other.status == ProcessCommandStatus.EXPIRED
        (line,) = [r for r in caplog.records if "could not close" in r.getMessage()]
        assert line.command_id == stuck.command_id

    async def test_a_fresh_comparison_is_left_alone(self, db_session, monkeypatch):
        *_, asked, change, client = await self._asked(db_session, monkeypatch)

        result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["comparisons_expired"] == 0
        assert asked.status == ProcessCommandStatus.IN_FLIGHT
        change.assert_not_called()

    async def test_an_expired_comparison_of_a_closed_check_just_closes(
        self, db_session, monkeypatch
    ):
        row, _item, _run, asked, change, client = await self._asked(db_session, monkeypatch)
        (await self._fetch(db_session, row)).status = FetchCommandStatus.SUPERSEDED
        await self._settle(db_session, asked, issued_at=datetime.now(UTC) - timedelta(hours=1))

        result = await reap_process_commands(session=db_session, bus_client=client)

        assert result["comparisons_expired"] == 1
        assert asked.status == ProcessCommandStatus.EXPIRED
        change.assert_not_called()

    async def test_the_next_upgrade_compares_the_check_not_its_comparison(
        self, db_session, monkeypatch
    ):
        """End to end across two upgrades: the first re-baselines, and the
        second compares against the first's own bytes, though the comparison
        produced the same text from older ones."""
        _row, item, _run, asked, _change, client = await self._asked(db_session, monkeypatch)
        await self._settle(db_session, asked, **_answer(output_digest=OTHER_DIGEST))
        await apply_process_fact(asked.command_id, bus_client=client)

        now = datetime.now(UTC)
        fetch = await create_fetch_command(db_session, item, now=now)
        fetch.status = FetchCommandStatus.PROCESSING
        fetch.content_fingerprint = "67" * 32
        fetch.blob_uri = f"gs://co-gcs-blobs/blobs/{'67' * 32}.bin"
        await db_session.flush()
        second = await create_process_command(db_session, fetch, item, now=now)
        await self._settle(
            db_session,
            second,
            **_completed(output_digest=THIRD_DIGEST, processor_version="0.21.0+1"),
        )
        await apply_process_fact(second.command_id, bus_client=client)

        assert (await self._comparison(db_session, second)).input_digest == RAW_DIGEST
