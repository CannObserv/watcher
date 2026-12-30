"""The #569 migration: one nullable ``compares_command_id`` on ``process_commands``.

Runs the migration's own ``upgrade()`` / ``downgrade()`` against the test
database through an Alembic ``Operations`` context, inside the ``db_session``
transaction, so the DDL rolls back with the test. The test schema is built from
the models, which already map the column, so each test starts upgraded.
"""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import String, inspect, text

from src.core.fetch_commands import create_fetch_command
from src.core.process_commands import create_process_command
from tests.conftest import make_watched_item

pytestmark = pytest.mark.integration

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_SPEC = {"extraction": {"selector": "main", "algorithm": "css"}, "schema_version": 1}


def _migration():
    (path,) = _VERSIONS.glob("*_add_compares_command_id_569.py")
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


async def _columns(db_session) -> dict:
    def _read(sync_conn):
        return {c["name"]: c for c in inspect(sync_conn).get_columns("process_commands")}

    conn = await db_session.connection()
    return await conn.run_sync(_read)


def test_it_follows_the_head_it_was_written_on():
    assert _migration().down_revision == "4b6cbd8cbe08"


async def test_upgrade_adds_a_nullable_ulid_width_column(db_session):
    await _run(db_session, "downgrade")
    assert "compares_command_id" not in await _columns(db_session)
    await _run(db_session, "upgrade")

    column = (await _columns(db_session))["compares_command_id"]
    assert column["nullable"] is True
    assert isinstance(column["type"], String) and column["type"].length == 26
    assert column["default"] is None


async def test_an_existing_command_is_no_comparison_after_upgrade(db_session):
    wi = await make_watched_item(db_session, source_specs=[_SPEC])
    now = datetime.now(UTC)
    fetch = await create_fetch_command(db_session, wi, now=now)
    fetch.content_fingerprint = "61" * 32
    fetch.blob_uri = f"gs://co-gcs-blobs/blobs/{'61' * 32}.bin"
    await db_session.flush()
    row = await create_process_command(db_session, fetch, wi, now=now)
    await db_session.flush()
    await _run(db_session, "downgrade")
    await _run(db_session, "upgrade")

    stored = await db_session.execute(
        text("SELECT compares_command_id IS NULL FROM process_commands WHERE command_id = :id"),
        {"id": row.command_id},
    )
    assert stored.scalar_one() is True
