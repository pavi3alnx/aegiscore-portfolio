"""Persist request-explanation run metadata without request facts.

Revision ID: 20261230_0007
Revises: 20261229_0006
Create Date: 2026-12-30
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

from alembic import op

revision: str = "20261230_0007"
down_revision: str | Sequence[str] | None = "20261229_0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RUNTIME_ROLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _runtime_role_sql() -> str:
    role = os.environ.get("AI_RUNTIME_DATABASE_ROLE", "aegiscore_ai_runtime")
    if not _RUNTIME_ROLE.fullmatch(role):
        raise RuntimeError(
            "AI_RUNTIME_DATABASE_ROLE is not a valid PostgreSQL role name"
        )
    return op.get_bind().dialect.identifier_preparer.quote(role)


def upgrade() -> None:
    runtime_role = _runtime_role_sql()
    op.execute(
        """
        CREATE TABLE ai.policy_explanation_run (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL,
            result_status text NOT NULL CHECK (result_status IN (
                'supported', 'insufficient_evidence', 'conflicting_sources'
            )),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
        """
    )
    op.execute(
        "ALTER TABLE ai.policy_answer_evidence ALTER COLUMN run_id DROP NOT NULL"
    )
    op.execute(
        """
        ALTER TABLE ai.policy_answer_evidence
        ADD COLUMN explanation_run_id uuid
            REFERENCES ai.policy_explanation_run(id) ON DELETE RESTRICT,
        ADD CONSTRAINT policy_answer_evidence_one_run CHECK (
            (run_id IS NULL) <> (explanation_run_id IS NULL)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX policy_answer_explanation_chunk_idx "
        "ON ai.policy_answer_evidence (explanation_run_id, chunk_id) "
        "WHERE explanation_run_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX policy_explanation_actor_created_idx "
        "ON ai.policy_explanation_run (actor_id, created_at DESC)"
    )
    op.execute(f"GRANT SELECT, INSERT ON ai.policy_explanation_run TO {runtime_role}")


def downgrade() -> None:
    has_explanation_data = (
        op.get_bind()
        .exec_driver_sql("SELECT EXISTS (SELECT 1 FROM ai.policy_explanation_run)")
        .scalar_one()
    )
    if has_explanation_data:
        raise RuntimeError(
            "Refusing to remove persisted policy explanation evidence; "
            "use a forward migration or an owner-approved restore"
        )

    op.execute("DROP INDEX ai.policy_answer_explanation_chunk_idx")
    op.execute("DROP INDEX ai.policy_explanation_actor_created_idx")
    op.execute(
        "ALTER TABLE ai.policy_answer_evidence "
        "DROP CONSTRAINT policy_answer_evidence_one_run, "
        "DROP COLUMN explanation_run_id"
    )
    op.execute("ALTER TABLE ai.policy_answer_evidence ALTER COLUMN run_id SET NOT NULL")
    op.drop_table("policy_explanation_run", schema="ai")
