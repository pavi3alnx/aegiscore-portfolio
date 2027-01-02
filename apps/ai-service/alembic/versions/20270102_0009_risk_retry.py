"""Allow a failed deterministic risk run to be retried under the same identity.

Revision ID: 20270102_0009
Revises: 20270102_0008
Create Date: 2027-01-02
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20270102_0009"
down_revision: str | Sequence[str] | None = "20270102_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        DECLARE identity_constraint text;
        BEGIN
            SELECT constraint_row.conname INTO identity_constraint
            FROM pg_catalog.pg_constraint AS constraint_row
            WHERE constraint_row.conrelid = 'ai.risk_analysis_run'::regclass
                AND constraint_row.contype = 'u'
                AND (
                    SELECT array_agg(attribute_row.attname::text
                        ORDER BY array_position(
                            constraint_row.conkey, attribute_row.attnum
                        ))
                    FROM pg_catalog.pg_attribute AS attribute_row
                    WHERE attribute_row.attrelid = constraint_row.conrelid
                        AND attribute_row.attnum = ANY(constraint_row.conkey)
                ) = ARRAY[
                    'request_id', 'request_version', 'ruleset_version', 'input_sha256'
                ]::text[];
            IF identity_constraint IS NULL THEN
                RAISE EXCEPTION 'risk execution identity constraint was not found';
            END IF;
            EXECUTE format(
                'ALTER TABLE ai.risk_analysis_run DROP CONSTRAINT %I',
                identity_constraint
            );
        END $$
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX risk_analysis_live_input_idx
        ON ai.risk_analysis_run (
            request_id, request_version, ruleset_version, input_sha256
        )
        WHERE status IN ('RUNNING', 'SUCCEEDED')
        """
    )


def downgrade() -> None:
    duplicate_identities = (
        op.get_bind()
        .exec_driver_sql(
            """
        SELECT EXISTS (
            SELECT 1
            FROM ai.risk_analysis_run
            GROUP BY request_id, request_version, ruleset_version, input_sha256
            HAVING count(*) > 1
        )
        """
        )
        .scalar_one()
    )
    if duplicate_identities:
        raise RuntimeError(
            "Refusing to remove retry support while risk execution attempts "
            "share an input identity"
        )
    op.execute("DROP INDEX ai.risk_analysis_live_input_idx")
    op.execute(
        "ALTER TABLE ai.risk_analysis_run ADD CONSTRAINT "
        "risk_analysis_run_input_identity_key UNIQUE "
        "(request_id, request_version, ruleset_version, input_sha256)"
    )
