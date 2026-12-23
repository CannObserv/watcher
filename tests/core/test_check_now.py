"""Check-now's pre-flight as a core service (#371).

Its caller is the ``info.watch-check`` consumer; the API route that shared
it went with ``/api/v1`` (#378). A check that could not run is refused up
front rather than accepted over a no-op. An inactive item's can run: a check is
one fetch, and ``is_active`` describes the schedule (#540).
"""

from datetime import UTC, datetime

import pytest

from src.core.check_now import CheckRefusal, preflight_check
from src.core.fetch_commands import create_fetch_command
from src.core.models.fetch_command import FetchCommandStatus
from tests.conftest import make_watched_item

pytestmark = pytest.mark.integration

NOW = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)


async def test_a_runnable_item_is_not_refused(db_session):
    wi = await make_watched_item(db_session)

    verdict = await preflight_check(db_session, wi)

    assert verdict.refusal is None
    assert verdict.open_command is None


async def test_an_inactive_item_is_not_refused(db_session):
    """#540: ``is_active`` gates the schedule, not one commanded fetch."""
    wi = await make_watched_item(db_session, is_active=False)

    assert (await preflight_check(db_session, wi)).refusal is None


@pytest.mark.parametrize("is_active", [True, False])
async def test_a_suspended_domain_is_refused(db_session, is_active):
    """The host's break-glass holds whatever the item's own state."""
    wi = await make_watched_item(db_session, is_active=is_active, domain_suspended=True)

    assert (await preflight_check(db_session, wi)).refusal is CheckRefusal.DOMAIN_SUSPENDED


async def test_no_url_is_refused(db_session):
    wi = await make_watched_item(db_session)
    wi.effective_url = ""

    assert (await preflight_check(db_session, wi)).refusal is CheckRefusal.NO_URL


@pytest.mark.parametrize(
    "status",
    [
        FetchCommandStatus.PENDING_PUBLISH,
        FetchCommandStatus.IN_FLIGHT,
        FetchCommandStatus.PROCESSING,
    ],
)
async def test_an_open_command_is_refused_and_returned(db_session, status):
    """The row comes back so the route can quote its age."""
    wi = await make_watched_item(db_session)
    row = await create_fetch_command(db_session, wi, now=NOW)
    row.status = status
    await db_session.commit()

    verdict = await preflight_check(db_session, wi)

    assert verdict.refusal is CheckRefusal.FETCH_OPEN
    assert verdict.open_command.command_id == row.command_id


async def test_a_settled_command_does_not_refuse(db_session):
    wi = await make_watched_item(db_session)
    row = await create_fetch_command(db_session, wi, now=NOW)
    row.status = FetchCommandStatus.SUCCEEDED
    await db_session.commit()

    assert (await preflight_check(db_session, wi)).refusal is None
