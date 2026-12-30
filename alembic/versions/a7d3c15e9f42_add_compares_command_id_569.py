"""compares_command_id on process_commands (#569)

Revision ID: a7d3c15e9f42
Revises: 4b6cbd8cbe08
Create Date: 2026-12-30

A text that moved under a new Processor version is decided by re-extracting the
previous check's bytes. That comparison is a ``content.process`` command like
any other, so its row has to say it is one, and which command's answer it
decides: the apply path must not read it as the check's own text, nor the
reaper hold or re-issue it.

Nullable, with no default and no back-fill: NULL is every other command, which
is every row that exists. No FK: a comparison and its subject name the same
fetch row and are deleted with it.

Additive: the running code never names the column. Standard order, migrate then
restart; the new code fails every load of a ``ProcessCommand`` without it. No
grants step: ``watcher`` owns the table, and ``watcher_app``'s table grants
cover a new column (#259).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7d3c15e9f42"
down_revision: str | None = "4b6cbd8cbe08"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "process_commands", sa.Column("compares_command_id", sa.String(26), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("process_commands", "compares_command_id")
