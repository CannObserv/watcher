"""The #486 migration: one nullable JSONB ``wait`` column on two tables.

Runs the migration's own ``upgrade()`` / ``downgrade()`` against the test
database through an Alembic ``Operations`` context, inside the ``db_session``
transaction, so the DDL rolls back with the test. The test schema is built from
the models, which already map the column, so each test starts upgraded.
"""

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, text
from sqlalchemy.dialects.postgresql import JSONB

from tests.conftest import make_watched_item

pytestmark = pytest.mark.integration

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_TABLES = ("watched_items", "fetch_commands")


def _migration():
    (path,) = _VERSIONS.glob("*_add_wait_486.py")
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run(db_session, step: str) -> None:
    def _apply(sync_conn) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            getattr(_migration(), step)()

    conn = await db_session.connection()
    await conn.run_sync(_apply)


async def _columns(db_session, table: str) -> dict:
    def _read(sync_conn):
        return {c["name"]: c for c in inspect(sync_conn).get_columns(table)}

    conn = await db_session.connection()
    return await conn.run_sync(_read)


def test_it_follows_the_head_it_was_written_on():
    assert _migration().down_revision == "3f9a6c1e8b47"


@pytest.mark.parametrize("table", _TABLES)
async def test_upgrade_adds_a_nullable_jsonb_column(db_session, table):
    await _run(db_session, "downgrade")
    await _run(db_session, "upgrade")

    column = (await _columns(db_session, table))["wait"]
    assert column["nullable"] is True
    assert isinstance(column["type"], JSONB)
    assert column["default"] is None


@pytest.mark.parametrize("table", _TABLES)
async def test_downgrade_drops_the_column(db_session, table):
    await _run(db_session, "downgrade")

    assert "wait" not in await _columns(db_session, table)


async def test_an_existing_row_reads_null_after_upgrade(db_session):
    """No back-fill: NULL is no condition, store at ``load``, today's frame."""
    wi = await make_watched_item(db_session)
    await db_session.flush()
    await _run(db_session, "downgrade")
    await _run(db_session, "upgrade")

    stored = (
        await db_session.execute(
            text("SELECT wait IS NULL FROM watched_items WHERE id = :id"), {"id": str(wi.id)}
        )
    ).scalar_one()
    assert stored is True
