"""alert intake (v0.16)

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-08 12:00:00+00:00

``ops.alerts`` stores each alert received through the Alertmanager webhook, once per (source, fingerprint, start
time): repeated notifications update ``last_seen_at``, ``notifications``, ``status`` and ``resolved_at``. An alert
links to the incident and investigation it led to; deleting the incident keeps the alert (the link becomes NULL).

Additive: no existing table changes.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = ("inbox", "unmapped", "pending", "processing", "incident", "investigating", "waiting", "failed", "dismissed")


def upgrade() -> None:
    op.create_table(
        "alerts",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("alertname", sa.String(200), nullable=False),
        sa.Column("severity", sa.String(8), nullable=False),
        sa.Column("severity_label", sa.String(32), nullable=False, server_default=""),
        sa.Column("service", sa.String(63)),
        sa.Column("labels", JSONB, nullable=False, server_default="{}"),
        sa.Column("annotations", JSONB, nullable=False, server_default="{}"),
        sa.Column("generator_url", sa.String(500)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("problem", sa.Text),
        sa.Column(
            "incident_id",
            UUID(as_uuid=True),
            sa.ForeignKey("ops.incidents.id", ondelete="SET NULL", name="fk_alerts_incident_id_incidents"),
        ),
        sa.Column(
            "investigation_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                "ops.investigations.id", ondelete="SET NULL", name="fk_alerts_investigation_id_investigations"
            ),
        ),
        sa.Column("notifications", sa.Integer, nullable=False, server_default="1"),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("source", "fingerprint", "starts_at", name="uq_ops_alerts_identity"),
        sa.CheckConstraint(f"state IN {STATES!r}", name="ck_alerts_state"),
        sa.CheckConstraint("status IN ('firing', 'resolved')", name="ck_alerts_status"),
        schema="ops",
    )
    op.create_index("ix_ops_alerts_state", "alerts", ["state", "received_at"], schema="ops")
    op.create_index("ix_ops_alerts_incident_id", "alerts", ["incident_id"], schema="ops")


def downgrade() -> None:
    op.drop_table("alerts", schema="ops")
