"""Tests for the content.fetch issue path (#241, Phase 4 step 1).

Pins the issuer-contract MUSTs that live on this side of the wire:

* MUST-1 — a fresh ``command_id`` per fetch *occasion*: two issues for one item
  mint two ids (a resource-stable id would make every re-fetch inside
  Replicator's dedupe TTL a silent no-op — precisely Watcher's job).
* MUST-2 — persist-before-publish: the row commits ``pending_publish`` before
  any XADD; the sweep republishes a crashed publish **under the same id**
  (idempotent by Replicator's dedupe).
* replicator#11 — the command carries the pinned watcher User-Agent, so the
  cutover is UA-neutral and fingerprints stay byte-continuous.
"""

import logging
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest
from co_core.pure.adapters.bus import streams
from co_core.pure.adapters.bus.envelope import from_wire
from co_core.pure.models.changes import ContentFetchCommand

from src.core.fetch_commands import (
    DEFAULT_FETCH_COMMAND_TIMEOUT_SECONDS,
    DEFAULT_FETCH_MAX_REISSUES,
    FETCH_COMMAND_TIMEOUT_ENV,
    FETCH_MAX_REISSUES_ENV,
    WATCHER_USER_AGENT,
    UnsendableFetchPolicy,
    command_credential_headers,
    command_headers,
    create_fetch_command,
    fetch_command_timeout_seconds,
    fetch_max_reissues,
    fetch_policy_refusal,
    get_open_command,
    publish_fetch_command,
)
from src.core.models.fetch_command import OPEN_STATUSES, FetchCommand, FetchCommandStatus
from src.core.validators import CONDITIONAL_GET_ENV, validator_source_key
from tests.conftest import make_watched_item

# The mark sits on the classes that need PostgreSQL, not on the module: the
# env-knob tests below are pure reads and belong in the default suite (CR-14).
_integration = pytest.mark.integration

NOW = datetime(2026, 8, 6, 16, 0, 0, tzinfo=UTC)


async def _decode_commands(client):
    entries = await client.xrange(streams.CONTENT_FETCH)
    decoded = []
    for _message_id, fields in entries:
        frame = {
            k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
            for k, v in fields.items()
        }
        decoded.append(from_wire(frame, topic=streams.CONTENT_FETCH))
    return decoded


@_integration
class TestCreateFetchCommand:
    async def test_persists_pending_publish_row(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.status == FetchCommandStatus.PENDING_PUBLISH
        assert row.url == "https://lcb.wa.gov/notices"
        assert row.watched_item_id == wi.id
        assert row.issued_at == NOW
        assert row.published_at is None
        assert row.reissue_count == 0
        assert row.command_id and row.intent_id

    async def test_fresh_command_id_per_occasion(self, db_session):
        # MUST-1: never resource-stable, never per-run.
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        first = await create_fetch_command(db_session, wi, now=NOW)
        second = await create_fetch_command(db_session, wi, now=NOW)
        assert first.command_id != second.command_id
        assert first.intent_id != second.intent_id

    async def test_snapshots_the_info_source_id(self, db_session):
        # #252/cannobserv#300: the domain key rides on the row, so the sweep —
        # which holds no WatchedItem — can still publish a valid command.
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.info_source_id == wi.archiver_info_source_id

    async def test_reissue_keeps_intent_lineage(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        first = await create_fetch_command(db_session, wi, now=NOW)
        reissued = await create_fetch_command(
            db_session, wi, now=NOW, intent_id=first.intent_id, reissue_count=1
        )
        assert reissued.command_id != first.command_id
        assert reissued.intent_id == first.intent_id
        assert reissued.reissue_count == 1

    async def test_records_the_watch_check_it_answers(self, db_session):
        """#371: the commanding ``watch_check``'s id, ``None`` for any other check."""
        wi = await make_watched_item(db_session)
        commanded = await create_fetch_command(
            db_session, wi, now=NOW, force_full_fetch=True, check_command_id="01CHECK"
        )
        scheduled = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert commanded.check_command_id == "01CHECK"
        assert scheduled.check_command_id is None


@_integration
class TestPublishFetchCommand:
    async def test_frame_decodes_with_pinned_user_agent(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        command = message.payload
        assert isinstance(command, ContentFetchCommand)
        assert command.command_id == row.command_id
        assert command.url == row.url
        # replicator#11: UA-neutral cutover — fingerprint byte-continuity.
        assert command.headers == {"user-agent": WATCHER_USER_AGENT}
        # cannobserv#300: the fetch names the domain object it is for.
        assert command.info_source_id == wi.archiver_info_source_id

    async def test_publish_marks_in_flight(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        assert row.status == FetchCommandStatus.IN_FLIGHT
        assert row.published_at == NOW

    async def test_cascade_on_watched_item_delete(self, db_session):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        command_id = row.command_id

        await db_session.delete(wi)
        await db_session.flush()
        # The cascade happens DB-side; drop the identity-map copy before re-reading.
        db_session.expire_all()
        assert await db_session.get(FetchCommand, command_id) is None


@_integration
class TestValidatorReplay:
    """#269 part 3: the command replays the item's stored validators.

    Snapshotted onto the row at issue, not read from the item at publish: the
    pending-publish sweep holds only the row (the same argument that put
    ``info_source_id`` there, cannobserv#300), and the row is then an exact
    record of what each occasion asked.
    """

    async def _item_with_validators(self, db_session, **over):
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        wi.etag = over.pop("etag", 'W/"v2"')
        wi.last_modified = over.pop("last_modified", "Wed, 13 Aug 2026 10:00:00 GMT")
        wi.last_full_fetch_at = over.pop("last_full_fetch_at", NOW - timedelta(hours=1))
        wi.blob_expires_at = over.pop("blob_expires_at", wi.last_full_fetch_at + timedelta(days=7))
        wi.validator_source_key = over.pop(
            "validator_source_key",
            validator_source_key(
                effective_url=wi.effective_url,
                source_specs=wi.source_specs,
                generation=wi.processor_version,
            ),
        )
        await db_session.flush()
        return wi

    async def test_snapshots_the_pair_onto_the_row(self, db_session, monkeypatch):
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_validators(db_session)

        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.request_etag == 'W/"v2"'
        assert row.request_last_modified == "Wed, 13 Aug 2026 10:00:00 GMT"

    async def test_publishes_the_validator_headers_verbatim(self, db_session, monkeypatch):
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_validators(db_session)
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        command = message.payload
        assert command.headers == {
            "user-agent": WATCHER_USER_AGENT,
            "if-none-match": 'W/"v2"',
            "if-modified-since": "Wed, 13 Aug 2026 10:00:00 GMT",
        }

    async def test_the_gate_off_sends_only_the_user_agent(self, db_session, monkeypatch):
        # Default posture, and the canary's off-position: byte-for-byte the
        # pre-#269 command.
        monkeypatch.delenv(CONDITIONAL_GET_ENV, raising=False)
        wi = await self._item_with_validators(db_session)
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        command = message.payload
        assert command.headers == {"user-agent": WATCHER_USER_AGENT}
        assert row.request_etag is None

    async def test_force_full_fetch_snapshots_nothing(self, db_session, monkeypatch):
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_validators(db_session)

        row = await create_fetch_command(db_session, wi, now=NOW, force_full_fetch=True)
        await db_session.flush()

        assert row.request_etag is None
        assert row.request_last_modified is None

    async def test_an_unsendable_stored_value_is_never_snapshotted(self, db_session, monkeypatch):
        # Replicator refuses it BEFORE any request goes out, so minting the
        # command at all buys an ERROR health transition for nothing.
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_validators(db_session, etag='"v2"\r\nX-Evil: 1')

        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.request_etag is None
        assert row.request_last_modified == "Wed, 13 Aug 2026 10:00:00 GMT"

    async def test_a_stale_source_key_snapshots_nothing(self, db_session, monkeypatch):
        # The specs, the URL, or the extraction generation moved: the pair was
        # earned under a different meaning of the bytes.
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_validators(db_session, validator_source_key="sha256:stale")

        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.request_etag is None

    async def test_the_sweep_republishes_the_same_headers(self, db_session, monkeypatch):
        # The sweep holds only the row — the snapshot is what makes its
        # republish byte-identical to the original command.
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_validators(db_session)
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        monkeypatch.delenv(CONDITIONAL_GET_ENV, raising=False)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        command = message.payload
        assert command.headers["if-none-match"] == 'W/"v2"'


@_integration
class TestOpenCommandGate:
    async def test_a_command_awaiting_the_processor_is_open(self, db_session):
        # #326: in processor mode the blob fact no longer closes the row — the
        # derived fact does. Until then the item has a check in progress, and
        # a second fetch must not be issued behind it.
        assert FetchCommandStatus.PROCESSING in OPEN_STATUSES
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        row.status = FetchCommandStatus.PROCESSING
        await db_session.flush()

        assert await get_open_command(db_session, wi.id) is row


class TestFetchMaxReissues:
    def test_defaults_to_three(self, monkeypatch):
        monkeypatch.delenv(FETCH_MAX_REISSUES_ENV, raising=False)
        assert fetch_max_reissues() == DEFAULT_FETCH_MAX_REISSUES

    def test_reads_the_env_override(self, monkeypatch):
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "5")
        assert fetch_max_reissues() == 5

    def test_an_unparseable_value_falls_back_to_the_default(self, monkeypatch, caplog):
        # CR-1: this is read inside ``except BlobUnreadable`` in the blob apply.
        # Raising there escapes the handler, leaves the row IN_FLIGHT holding a
        # fact, and the reaper re-defers the same doomed apply every window —
        # the unbounded loop #275 removed, in env-var form.
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "three")
        with caplog.at_level(logging.WARNING, logger="src.core.fetch_commands"):
            assert fetch_max_reissues() == DEFAULT_FETCH_MAX_REISSUES
        assert any(FETCH_MAX_REISSUES_ENV in r.getMessage() for r in caplog.records)

    def test_zero_is_honoured_as_no_reissues(self, monkeypatch):
        # Safe direction — an unreadable blob fails on the first occasion — so
        # it passes through rather than being corrected to the default.
        monkeypatch.setenv(FETCH_MAX_REISSUES_ENV, "0")
        assert fetch_max_reissues() == 0


class TestFetchCommandTimeoutSeconds:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv(FETCH_COMMAND_TIMEOUT_ENV, raising=False)
        assert fetch_command_timeout_seconds() == DEFAULT_FETCH_COMMAND_TIMEOUT_SECONDS

    def test_a_non_positive_timeout_is_logged(self, monkeypatch, caplog):
        # CR-13: safe direction it is not — every in-flight command becomes
        # stale at once, so one reaper pass re-issues the fleet. Say it out loud.
        monkeypatch.setenv(FETCH_COMMAND_TIMEOUT_ENV, "0")
        with caplog.at_level(logging.INFO, logger="src.core.fetch_commands"):
            assert fetch_command_timeout_seconds() == 0.0
        assert any("not positive" in r.getMessage() for r in caplog.records)

    def test_reads_the_env_override(self, monkeypatch):
        monkeypatch.setenv(FETCH_COMMAND_TIMEOUT_ENV, "60")
        assert fetch_command_timeout_seconds() == 60.0

    def test_an_unparseable_value_falls_back_to_the_default(self, monkeypatch, caplog):
        # CR-3: worse blast radius than the cap — this one is read once per
        # reaper pass, so a typo takes out the whole sweep, not one item.
        monkeypatch.setenv(FETCH_COMMAND_TIMEOUT_ENV, "half an hour")
        with caplog.at_level(logging.WARNING, logger="src.core.fetch_commands"):
            assert fetch_command_timeout_seconds() == DEFAULT_FETCH_COMMAND_TIMEOUT_SECONDS
        assert any(FETCH_COMMAND_TIMEOUT_ENV in r.getMessage() for r in caplog.records)


async def _raw_payloads(client) -> list[str]:
    """The ``payload`` field of every ``content.fetch`` entry, as written."""
    entries = await client.xrange(streams.CONTENT_FETCH)
    return [fields[b"payload"].decode() for _message_id, fields in entries]


@_integration
class TestRenderMode:
    """#414: the item's render mode, snapshotted on the row and sent on the Emit.

    A browser fetch may carry ``user-agent`` and nothing else: the Emit raises
    for anything more (cannobserv#602, #635), and it raises inside
    ``publish_fetch_command`` on every sweep — the row would never publish and
    its open status would hold the item's scheduling forever.
    """

    async def _item_with_fresh_pair(self, db_session, *, render):
        wi = await make_watched_item(
            db_session, primary_url="https://lcb.wa.gov/notices", render=render
        )
        wi.etag = 'W/"v2"'
        wi.last_modified = "Wed, 13 Aug 2026 10:00:00 GMT"
        wi.last_full_fetch_at = NOW - timedelta(hours=1)
        wi.blob_expires_at = wi.last_full_fetch_at + timedelta(days=7)
        wi.validator_source_key = validator_source_key(
            effective_url=wi.effective_url,
            source_specs=wi.source_specs,
            generation=wi.processor_version,
        )
        await db_session.flush()
        return wi

    async def test_a_browser_item_with_a_replayable_pair_publishes_user_agent_alone(
        self, db_session, monkeypatch
    ):
        # Hazard 1: the pair was stored under "http" and its key still matches.
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_fresh_pair(db_session, render="browser")
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        assert row.render == "browser"
        assert row.request_etag is None
        assert row.request_last_modified is None
        assert row.status == FetchCommandStatus.IN_FLIGHT
        (message,) = await _decode_commands(client)
        assert message.payload.render == "browser"
        assert message.payload.headers == {"user-agent": WATCHER_USER_AGENT}

    @pytest.mark.parametrize("render", [None, "http", "browser"])
    async def test_the_mode_is_snapshotted_on_the_row(self, db_session, render):
        wi = await make_watched_item(db_session, render=render)
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.render == render

    async def test_an_http_item_still_replays_its_pair(self, db_session, monkeypatch):
        monkeypatch.setenv(CONDITIONAL_GET_ENV, "true")
        wi = await self._item_with_fresh_pair(db_session, render="http")
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        assert message.payload.render == "http"
        assert message.payload.headers["if-none-match"] == 'W/"v2"'

    async def test_a_command_minted_before_a_flip_keeps_its_own_mode(self, db_session):
        # The sweep republishes what was minted, not what the item says now.
        wi = await make_watched_item(db_session, render="browser")
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        wi.render = "http"
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        assert message.payload.render == "browser"

    async def test_a_null_row_frame_is_unchanged(self, db_session):
        # Wire continuity: every item is NULL at the deploy, and its frame is
        # what was sent before #414, plus the three nulls co-core added since:
        # ``render`` (#414), ``credential_headers`` (co-core 0.51.1, #457) and
        # ``wait`` (co-core 0.54.2, #486). All decode on every consumer
        # (``extra="ignore"``).
        wi = await make_watched_item(db_session, primary_url="https://lcb.wa.gov/notices")
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        assert row.render is None
        (payload,) = await _raw_payloads(client)
        assert payload == (
            '{"schema_version":1,"event_type":"content_fetch",'
            '"occurred_at":"2026-08-06T16:00:00+00:00",'
            f'"command_id":"{row.command_id}","url":"https://lcb.wa.gov/notices",'
            f'"info_source_id":"{wi.archiver_info_source_id}",'
            '"headers":{"user-agent":"watcher/0.1.0"},'
            '"timeout_seconds":null,"render":null,"credential_headers":null,'
            '"wait":null}'
        )

    async def test_a_browser_row_frame(self, db_session):
        wi = await make_watched_item(
            db_session, primary_url="https://lcb.wa.gov/notices", render="browser"
        )
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (payload,) = await _raw_payloads(client)
        assert payload == (
            '{"schema_version":1,"event_type":"content_fetch",'
            '"occurred_at":"2026-08-06T16:00:00+00:00",'
            f'"command_id":"{row.command_id}","url":"https://lcb.wa.gov/notices",'
            f'"info_source_id":"{wi.archiver_info_source_id}",'
            '"headers":{"user-agent":"watcher/0.1.0"},'
            '"timeout_seconds":null,"render":"browser","credential_headers":null,'
            '"wait":null}'
        )


# ---------------------------------------------------------------------------
# #457: Archiver's fetch-header policy (``RegistryAnnouncementState.fetch_headers``
# / ``fetch_credential_headers``, co-core 0.53.2) carried onto the command.
# ---------------------------------------------------------------------------

SECRET = "sk-live-0123456789abcdef"  # a value pasted where a reference belongs


class TestCommandHeadersMerge:
    """Archiver's D3, Watcher's half: pinned UA < announced plain map < validators.

    Every name goes on the wire lower-cased, one field line per name — the rule
    ``_command_headers`` already held for the UA and the validators.
    """

    def test_no_policy_is_the_pinned_user_agent_alone(self):
        assert command_headers(
            fetch_headers=None, request_etag=None, request_last_modified=None
        ) == {"user-agent": WATCHER_USER_AGENT}

    def test_an_empty_map_is_no_policy(self):
        assert command_headers(fetch_headers={}, request_etag=None, request_last_modified=None) == {
            "user-agent": WATCHER_USER_AGENT
        }

    @pytest.mark.parametrize("spelling", ["user-agent", "User-Agent", "USER-AGENT"])
    def test_a_policy_user_agent_replaces_the_pin_in_any_case(self, spelling):
        headers = command_headers(
            fetch_headers={spelling: "co-archiver/1 (+ops@example.org)"},
            request_etag=None,
            request_last_modified=None,
        )
        assert headers == {"user-agent": "co-archiver/1 (+ops@example.org)"}

    def test_plain_policy_and_validators_together_lower_cased(self):
        headers = command_headers(
            fetch_headers={"Accept": "application/json", "X-Client": "co"},
            request_etag='W/"v2"',
            request_last_modified="Wed, 13 Aug 2026 10:00:00 GMT",
        )
        assert headers == {
            "user-agent": WATCHER_USER_AGENT,
            "accept": "application/json",
            "x-client": "co",
            "if-none-match": 'W/"v2"',
            "if-modified-since": "Wed, 13 Aug 2026 10:00:00 GMT",
        }

    def test_values_are_sent_verbatim(self):
        headers = command_headers(
            fetch_headers={"Accept": "Text/HTML; q=0.9"},
            request_etag=None,
            request_last_modified=None,
        )
        assert headers["accept"] == "Text/HTML; q=0.9"

    def test_credentials_are_copied_with_lower_cased_names(self):
        assert command_credential_headers({"X-Api-Key": "fetch-wa-leg-api"}) == {
            "x-api-key": "fetch-wa-leg-api"
        }

    @pytest.mark.parametrize("empty", [None, {}])
    def test_no_credential_policy_sends_none(self, empty):
        assert command_credential_headers(empty) is None


class TestFetchPolicyRefusal:
    """Decision 2 + C3: a set Watcher cannot send blocks the fetch.

    ``ContentFetchCommandEmit`` decides most of it; Watcher adds the two checks
    the Emit cannot see once names are folded (a name twice by case in the
    plain map) or does not make under ``http`` (a validator in the policy).
    The refusal names headers, never a value.
    """

    def _refusal(self, fetch_headers=None, fetch_credential_headers=None, render=None):
        return fetch_policy_refusal(
            fetch_headers=fetch_headers,
            fetch_credential_headers=fetch_credential_headers,
            render=render,
            wait=None,
        )

    @pytest.mark.parametrize("render", [None, "http", "browser"])
    def test_no_policy_is_sendable(self, render):
        assert self._refusal(render=render) is None
        assert self._refusal({}, {}, render=render) is None

    def test_plain_and_credential_under_http_are_sendable(self):
        assert (
            self._refusal(
                {"Accept": "application/json", "User-Agent": "co/1"},
                {"X-Api-Key": "fetch-wa-leg-api"},
                render="http",
            )
            is None
        )

    def test_browser_with_user_agent_alone_is_sendable(self):
        assert self._refusal({"User-Agent": "co/1"}, None, render="browser") is None

    @pytest.mark.parametrize(
        ("plain", "credentials", "render", "names"),
        [
            # A non-str value: the decode is untyped by design (cannobserv#780).
            ({"X-Count": 3}, None, None, ["X-Count"]),
            (None, {"X-Api-Key": 7}, None, ["X-Api-Key"]),
            # C3: lower-casing would keep one of the two values silently.
            ({"Accept": "a", "accept": "b"}, None, None, ["Accept", "accept"]),
            (None, {"X-Key": "fetch-a", "x-key": "fetch-b"}, None, ["X-Key", "x-key"]),
            # C3: a policy validator would be sent on every unconditional occasion.
            ({"If-None-Match": '"v1"'}, None, "http", ["If-None-Match"]),
            ({"if-modified-since": "x"}, None, None, ["if-modified-since"]),
            # The Emit's own refusals.
            ({"Accept": "a"}, None, "browser", ["accept"]),
            (None, {"X-Api-Key": "fetch-wa-leg-api"}, "browser", ["X-Api-Key"]),
            (None, {"User-Agent": "fetch-ua"}, None, ["User-Agent"]),
            (None, {"If-None-Match": "fetch-etag"}, None, ["If-None-Match"]),
            ({"X-Api-Key": "plain"}, {"x-api-key": "fetch-wa-leg-api"}, None, ["X-Api-Key"]),
            (None, {"X-Api-Key": SECRET}, None, ["X-Api-Key"]),
        ],
    )
    def test_an_unsendable_set_is_refused_naming_headers_only(
        self, plain, credentials, render, names
    ):
        refusal = self._refusal(plain, credentials, render=render)

        assert refusal is not None
        for name in names:
            assert name.lower() in refusal.lower()
        for value in [*(plain or {}).values(), *(credentials or {}).values()]:
            if isinstance(value, str) and len(value) > 2:
                assert value not in refusal


@_integration
class TestFetchPolicyOnTheCommand:
    """The maps are snapshotted on the row at issue (decision 1), merged at
    publish, and an unsendable set raises before any row exists (C1)."""

    async def _item(self, db_session, **kwargs):
        return await make_watched_item(
            db_session, primary_url="https://lcb.wa.gov/notices", **kwargs
        )

    async def test_the_maps_are_snapshotted_verbatim(self, db_session):
        wi = await self._item(
            db_session,
            fetch_headers={"Accept": "application/json"},
            fetch_credential_headers={"X-Api-Key": "fetch-wa-leg-api"},
        )
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.fetch_headers == {"Accept": "application/json"}
        assert row.fetch_credential_headers == {"X-Api-Key": "fetch-wa-leg-api"}

    async def test_the_frame_carries_the_merge_and_the_credentials(self, db_session):
        wi = await self._item(
            db_session,
            fetch_headers={"User-Agent": "co-archiver/1", "Accept": "application/json"},
            fetch_credential_headers={"X-Api-Key": "fetch-wa-leg-api"},
        )
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        assert message.payload.headers == {
            "user-agent": "co-archiver/1",
            "accept": "application/json",
        }
        assert message.payload.credential_headers == {"x-api-key": "fetch-wa-leg-api"}

    async def test_a_republish_is_byte_identical_after_the_policy_moves(self, db_session):
        wi = await self._item(
            db_session,
            fetch_headers={"Accept": "application/json"},
            fetch_credential_headers={"X-Api-Key": "fetch-wa-leg-api"},
        )
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        client = fakeredis.FakeAsyncRedis()
        await publish_fetch_command(client, row, now=NOW)

        wi.fetch_headers = {"Accept": "text/html"}
        wi.fetch_credential_headers = None
        await db_session.flush()
        await publish_fetch_command(client, row, now=NOW)

        first, second = await _raw_payloads(client)
        assert first == second

    async def test_an_unsendable_set_raises_and_mints_no_row(self, db_session):
        wi = await self._item(db_session, fetch_credential_headers={"X-Api-Key": SECRET})

        with pytest.raises(UnsendableFetchPolicy) as excinfo:
            await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert SECRET not in str(excinfo.value)
        assert "X-Api-Key" in str(excinfo.value)
        assert await get_open_command(db_session, wi.id) is None

    async def test_a_browser_item_with_a_plain_header_raises(self, db_session):
        wi = await self._item(db_session, render="browser", fetch_headers={"Accept": "text/html"})
        with pytest.raises(UnsendableFetchPolicy):
            await create_fetch_command(db_session, wi, now=NOW)


# ---------------------------------------------------------------------------
# #486: the source's wait condition (``RegistryAnnouncementState.wait``,
# cannobserv#820, co-core 0.54.2) carried onto ``ContentFetchCommand.wait``.
# ---------------------------------------------------------------------------

NETWORKIDLE = {"kind": "networkidle"}


class TestWaitRefusal:
    """``wait`` goes through the probe: the Emit's ``CaptureWaitEmit`` shape and
    its browser-only rule. **The early return** (#457's wedge): a ``wait``-only
    policy, with no header map, must still be probed."""

    def _refusal(self, wait, render, fetch_headers=None):
        return fetch_policy_refusal(
            fetch_headers=fetch_headers,
            fetch_credential_headers=None,
            render=render,
            wait=wait,
        )

    @pytest.mark.parametrize(
        "wait",
        [
            NETWORKIDLE,
            {"kind": "selector", "selector": "#bills table"},
            {"kind": "delay", "seconds": 2.5},
        ],
    )
    def test_each_kind_under_browser_is_sendable(self, wait):
        assert self._refusal(wait, "browser") is None

    def test_browser_with_its_user_agent_and_a_wait_is_sendable(self):
        assert self._refusal(NETWORKIDLE, "browser", fetch_headers={"User-Agent": "co/1"}) is None

    @pytest.mark.parametrize("render", [None, "http"])
    def test_a_wait_off_browser_is_refused(self, render):
        # The early return would have passed this: no header map at all.
        refusal = self._refusal(NETWORKIDLE, render)

        assert refusal is not None
        assert "wait" in refusal

    @pytest.mark.parametrize(
        "wait",
        [
            {"kind": "domcontentloaded"},  # an unknown kind
            {"kind": "selector"},  # no selector
            {"kind": "selector", "selector": "   "},  # a blank selector
            {"kind": "delay"},  # no seconds
            {"kind": "delay", "seconds": 0},
            {"kind": "delay", "seconds": -1},
            {"kind": "delay", "seconds": float("inf")},
            {"kind": "delay", "seconds": "x"},
            {"kind": "networkidle", "seconds": 3},  # a field the kind does not use
            {"kind": "networkidle", "timeout_seconds": 3},  # an unknown key
            {},
        ],
    )
    def test_a_malformed_wait_is_refused(self, wait):
        assert self._refusal(wait, "browser") is not None

    def test_a_header_refusal_still_names_the_headers_first(self):
        # co-core runs the wait rule after every header rule.
        refusal = self._refusal(NETWORKIDLE, "browser", fetch_headers={"Accept": "a"})

        assert refusal is not None
        assert "accept" in refusal.lower()


@_integration
class TestWaitOnTheCommand:
    """Snapshotted on the row at issue, sent from the row, refused before a row."""

    async def _item(self, db_session, **kwargs):
        return await make_watched_item(
            db_session, primary_url="https://app.leg.wa.gov/billinfo/prefiled.aspx", **kwargs
        )

    async def test_the_wait_is_snapshotted_as_a_copy(self, db_session):
        announced = {"kind": "selector", "selector": "#bills"}
        wi = await self._item(db_session, render="browser", wait=announced)
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert row.wait == announced
        assert row.wait is not wi.wait

    async def test_the_frame_carries_the_wait(self, db_session):
        wi = await self._item(db_session, render="browser", wait=NETWORKIDLE)
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        (message,) = await _decode_commands(client)
        assert message.payload.render == "browser"
        assert message.payload.wait is not None
        assert message.payload.wait.kind == "networkidle"
        (payload,) = await _raw_payloads(client)
        # The Emit canonicalizes the map: every field, unused ones null.
        assert payload.endswith(
            '"render":"browser","credential_headers":null,'
            '"wait":{"kind":"networkidle","selector":null,"seconds":null}}'
        )

    async def test_no_wait_sends_null(self, db_session):
        wi = await self._item(db_session, render="browser")
        row = await create_fetch_command(db_session, wi, now=NOW)
        client = fakeredis.FakeAsyncRedis()

        await publish_fetch_command(client, row, now=NOW)

        assert row.wait is None
        (message,) = await _decode_commands(client)
        assert message.payload.wait is None

    async def test_a_republish_is_byte_identical_after_the_wait_moves(self, db_session):
        wi = await self._item(db_session, render="browser", wait={"kind": "delay", "seconds": 4})
        row = await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()
        client = fakeredis.FakeAsyncRedis()
        await publish_fetch_command(client, row, now=NOW)

        wi.wait = NETWORKIDLE
        await db_session.flush()
        await publish_fetch_command(client, row, now=NOW)

        first, second = await _raw_payloads(client)
        assert first == second
        assert '"wait":{"kind":"delay","selector":null,"seconds":4.0}' in first

    @pytest.mark.parametrize(
        ("render", "wait"),
        [
            (None, NETWORKIDLE),
            ("http", NETWORKIDLE),
            ("browser", {"kind": "domcontentloaded"}),
            ("browser", {"kind": "delay", "seconds": -1}),
        ],
    )
    async def test_an_unsendable_wait_raises_and_mints_no_row(self, db_session, render, wait):
        # #457's wedge: a row minted with it would raise at every publish and
        # hold the open-command gate shut.
        wi = await self._item(db_session, render=render, wait=wait)

        with pytest.raises(UnsendableFetchPolicy):
            await create_fetch_command(db_session, wi, now=NOW)
        await db_session.flush()

        assert await get_open_command(db_session, wi.id) is None
