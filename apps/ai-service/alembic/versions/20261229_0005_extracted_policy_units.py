"""Persist exact parser units for administrator inspection.

Revision ID: 20261229_0005
Revises: 20261229_0004
Create Date: 2026-12-29
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

from sqlalchemy import text

from alembic import op

revision: str = "20261229_0005"
down_revision: str | Sequence[str] | None = "20261229_0004"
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
        CREATE TABLE ai.policy_extracted_unit (
            id uuid PRIMARY KEY,
            policy_version_id uuid NOT NULL
                REFERENCES ai.policy_document_version(id) ON DELETE RESTRICT,
            processing_run_id uuid NOT NULL,
            fencing_token bigint NOT NULL CHECK (fencing_token > 0),
            source_sha256 bytea NOT NULL CHECK (octet_length(source_sha256) = 32),
            source_index integer NOT NULL CHECK (source_index > 0),
            unit_kind text NOT NULL CHECK (unit_kind IN ('page', 'paragraph', 'line')),
            section_path text NOT NULL DEFAULT '',
            unit_text text NOT NULL CHECK (
                length(btrim(unit_text)) > 0 AND length(unit_text) <= 5242880
            ),
            source_start integer CHECK (source_start IS NULL OR source_start >= 0),
            source_end integer CHECK (source_end IS NULL OR source_end > source_start),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (policy_version_id, source_index),
            FOREIGN KEY (policy_version_id, processing_run_id)
                REFERENCES ai.policy_processing_run(policy_version_id, id)
                ON DELETE RESTRICT,
            CHECK ((source_start IS NULL) = (source_end IS NULL)),
            CHECK ((unit_kind = 'line') = (source_start IS NOT NULL))
        )
        """
    )
    op.execute(
        "CREATE INDEX policy_extracted_unit_version_idx "
        "ON ai.policy_extracted_unit (policy_version_id, source_index)"
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_policy_extracted_unit_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM ai.policy_processing_run AS r
                JOIN ai.policy_document_version AS v
                  ON v.id = r.policy_version_id
                WHERE r.id = NEW.processing_run_id
                    AND r.policy_version_id = NEW.policy_version_id
                    AND r.stage = 'PARSE'
                    AND r.status = 'RUNNING'
                    AND r.lease_expires_at > clock_timestamp()
                    AND r.fencing_token = NEW.fencing_token
                    AND r.source_sha256 = NEW.source_sha256
                    AND v.source_sha256 = NEW.source_sha256
                    AND r.tool_version = v.parser_version
            ) THEN
                RAISE EXCEPTION
                    'extracted unit source, parser run, or worker fence is invalid';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_extracted_unit_source_guard
        BEFORE INSERT ON ai.policy_extracted_unit
        FOR EACH ROW EXECUTE FUNCTION ai.guard_policy_extracted_unit_insert()
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_extracted_unit_append_only
        BEFORE UPDATE OR DELETE ON ai.policy_extracted_unit
        FOR EACH ROW EXECUTE FUNCTION ai.reject_policy_row_mutation()
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION ai.guard_policy_extracted_unit_insert() FROM PUBLIC"
    )
    op.execute(f"GRANT SELECT, INSERT ON ai.policy_extracted_unit TO {runtime_role}")


def downgrade() -> None:
    has_units = (
        op.get_bind()
        .execute(text("SELECT EXISTS (SELECT 1 FROM ai.policy_extracted_unit)"))
        .scalar_one()
    )
    if has_units:
        raise RuntimeError(
            "Refusing to remove persisted policy extraction units while rows exist"
        )
    op.execute(
        "DROP TRIGGER policy_extracted_unit_append_only ON ai.policy_extracted_unit"
    )
    op.execute(
        "DROP TRIGGER policy_extracted_unit_source_guard ON ai.policy_extracted_unit"
    )
    op.execute("DROP TABLE ai.policy_extracted_unit")
    op.execute("DROP FUNCTION ai.guard_policy_extracted_unit_insert()")
