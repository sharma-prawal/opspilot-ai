"""background worker and OIDC requester (v0.17)

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-09 12:00:00+00:00

Worker mode (``EXECUTION_MODE=worker``) moves execution out of the API process. Two additions let the API record
work that only the execution owner may carry out:

- ``ops.investigations.resume_requested_at``: an operator resume accepted by the API, picked up by the worker.
- ``ops.checkpoint_cleanup``: checkpoint threads of deleted incidents. Checkpoint writes (including deletes) are fenced
  to the execution owner, so the API queues them and the worker deletes them.

OIDC sign-in records who started an investigation (``requested_by``, ``requested_by_sub``) so that the same person
cannot approve its actions. Both stay NULL for investigations started with the shared operator token or by an alert.

Additive: nothing existing changes. Investigations are still queued as ``queued`` rows without a lease and decisions
still go through ``ops.workflow_commands``.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("investigations", sa.Column("resume_requested_at", sa.DateTime(timezone=True)), schema="ops")
    op.add_column("investigations", sa.Column("requested_by", sa.String(100)), schema="ops")
    op.add_column("investigations", sa.Column("requested_by_sub", sa.String(255)), schema="ops")
    op.create_table(
        "checkpoint_cleanup",
        sa.Column("thread_id", sa.String(64), primary_key=True),
        sa.Column("incident_id", UUID(as_uuid=True)),
        sa.Column("dataset_id", UUID(as_uuid=True)),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema="ops",
    )


def downgrade() -> None:
    op.drop_table("checkpoint_cleanup", schema="ops")
    op.drop_column("investigations", "requested_by_sub", schema="ops")
    op.drop_column("investigations", "requested_by", schema="ops")
    op.drop_column("investigations", "resume_requested_at", schema="ops")
