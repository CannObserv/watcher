"""wait on watched_items and fetch_commands (#486)

Revision ID: 4b6cbd8cbe08
Revises: 3f9a6c1e8b47
Create Date: 2026-12-06

The registry's wait condition for an item's source
(``RegistryAnnouncementState.wait``, cannobserv#820, co-core 0.54.2), mirrored
onto the item by the ``info.registry`` reconcile and snapshotted onto each
command, whose publish sends it as ``ContentFetchCommand.wait``.

Nullable JSONB, with no default and no back-fill: NULL is no condition, so
Replicator stores at the load event, which is the command Watcher sent before
this column existed. The models declare ``JSONB(none_as_null=True)`` so
``None`` stays SQL NULL (#198).

No CHECK: what makes a ``wait`` sendable is ``CaptureWaitEmit``'s shape plus
the item's render mode, which a migration cannot freeze. The issue path checks
it before any row exists (``src/core/fetch_commands.py``).

Additive: the running code never names the column. Ships with the co-core pin
move, so the host order is sync, migrate, restart. No grants step: ``watcher``
owns both tables, and ``watcher_app``'s table grants cover a new column (#259).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "4b6cbd8cbe08"
down_revision: str | None = "3f9a6c1e8b47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("watched_items", "fetch_commands")


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("wait", JSONB(), nullable=True))


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "wait")
