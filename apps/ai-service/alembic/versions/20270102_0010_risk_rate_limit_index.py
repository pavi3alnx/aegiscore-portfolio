"""Index recent risk attempts for durable global and per-user admission limits.

Revision ID: 20270102_0010
Revises: 20270102_0009
Create Date: 2027-01-02
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20270102_0010"
down_revision: str | Sequence[str] | None = "20270102_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX risk_analysis_global_hour_idx "
        "ON ai.risk_analysis_run (created_at)"
    )
    op.execute(
        "CREATE INDEX risk_analysis_user_hour_idx "
        "ON ai.risk_analysis_run (requested_by, created_at)"
    )
    op.execute(
        "CREATE INDEX risk_analysis_concurrency_idx "
        "ON ai.risk_analysis_run (requested_by) WHERE status = 'RUNNING'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ai.risk_analysis_concurrency_idx")
    op.execute("DROP INDEX ai.risk_analysis_user_hour_idx")
    op.execute("DROP INDEX ai.risk_analysis_global_hour_idx")
