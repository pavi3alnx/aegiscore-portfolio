"""Persist deterministic risk executions and evidence in the AI schema.

Revision ID: 20270102_0008
Revises: 20261230_0007
Create Date: 2027-01-02
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

from alembic import op

revision: str = "20270102_0008"
down_revision: str | Sequence[str] | None = "20261230_0007"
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
        CREATE TABLE ai.risk_analysis_run (
            id uuid PRIMARY KEY,
            request_id uuid NOT NULL,
            requester_id uuid NOT NULL,
            requested_by uuid NOT NULL,
            request_version integer NOT NULL CHECK (request_version > 0),
            ruleset_version text NOT NULL CHECK (
                length(btrim(ruleset_version)) BETWEEN 1 AND 80
            ),
            input_sha256 char(64) NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
            status text NOT NULL CHECK (status IN ('RUNNING', 'SUCCEEDED', 'FAILED')),
            risk_level text CHECK (risk_level IN ('LOW', 'MEDIUM', 'HIGH')),
            score smallint CHECK (score BETWEEN 0 AND 100),
            evidence_status text CHECK (
                evidence_status IN ('complete', 'partial', 'insufficient')
            ),
            safe_failure_code text CHECK (
                safe_failure_code IS NULL OR length(safe_failure_code) <= 80
            ),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            completed_at timestamptz,
            UNIQUE (request_id, request_version, ruleset_version, input_sha256),
            CHECK (
                (status = 'RUNNING' AND completed_at IS NULL
                    AND risk_level IS NULL AND score IS NULL)
                OR (status = 'SUCCEEDED' AND completed_at IS NOT NULL
                    AND risk_level IS NOT NULL AND score IS NOT NULL
                    AND evidence_status IS NOT NULL)
                OR (status = 'FAILED' AND completed_at IS NOT NULL
                    AND safe_failure_code IS NOT NULL)
            )
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.risk_finding (
            id uuid PRIMARY KEY,
            execution_id uuid NOT NULL
                REFERENCES ai.risk_analysis_run(id) ON DELETE RESTRICT,
            finding_code text NOT NULL CHECK (
                finding_code ~ '^[a-z][a-z0-9_.-]{2,79}$'
            ),
            rule_version text NOT NULL CHECK (
                length(btrim(rule_version)) BETWEEN 1 AND 80
            ),
            risk_level text NOT NULL CHECK (risk_level IN ('LOW', 'MEDIUM', 'HIGH')),
            reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
            observed_at timestamptz NOT NULL,
            UNIQUE (execution_id, finding_code)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.risk_evidence (
            id uuid PRIMARY KEY,
            finding_id uuid NOT NULL REFERENCES ai.risk_finding(id) ON DELETE RESTRICT,
            evidence_kind text NOT NULL CHECK (evidence_kind IN (
                'REQUEST_FIELD', 'HISTORY_AGGREGATE', 'POLICY_CHUNK', 'POLICY_CONFLICT'
            )),
            source_reference text NOT NULL CHECK (
                length(btrim(source_reference)) BETWEEN 1 AND 256
            ),
            observed_at timestamptz NOT NULL,
            safe_value text CHECK (safe_value IS NULL OR length(safe_value) <= 1000),
            citation jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (
                jsonb_typeof(citation) = 'object'
            ),
            CHECK (evidence_kind <> 'POLICY_CHUNK' OR (
                citation ? 'policyDocumentId' AND citation ? 'policyVersionId'
                AND citation ? 'sourceSha256' AND citation ? 'chunkId'
                AND citation ? 'chunkSha256' AND citation ? 'section'
            ))
        )
        """
    )
    op.execute(
        "CREATE INDEX risk_analysis_request_created_idx "
        "ON ai.risk_analysis_run (request_id, request_version, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX risk_finding_execution_idx "
        "ON ai.risk_finding (execution_id, finding_code)"
    )
    op.execute(
        "CREATE INDEX risk_evidence_finding_idx ON ai.risk_evidence (finding_id, id)"
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_risk_analysis_run_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status <> 'RUNNING' OR NEW.status NOT IN ('SUCCEEDED', 'FAILED')
                OR NEW.id IS DISTINCT FROM OLD.id
                OR NEW.request_id IS DISTINCT FROM OLD.request_id
                OR NEW.requester_id IS DISTINCT FROM OLD.requester_id
                OR NEW.requested_by IS DISTINCT FROM OLD.requested_by
                OR NEW.request_version IS DISTINCT FROM OLD.request_version
                OR NEW.ruleset_version IS DISTINCT FROM OLD.ruleset_version
                OR NEW.input_sha256 IS DISTINCT FROM OLD.input_sha256
                OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'risk analysis run is immutable outside completion';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION ai.reject_risk_evidence_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'risk findings and evidence are append-only';
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER risk_analysis_run_update_guard "
        "BEFORE UPDATE ON ai.risk_analysis_run "
        "FOR EACH ROW EXECUTE FUNCTION ai.guard_risk_analysis_run_update()"
    )
    for table in ("risk_finding", "risk_evidence"):
        op.execute(
            f"CREATE TRIGGER {table}_mutation_guard "
            f"BEFORE UPDATE OR DELETE ON ai.{table} "
            "FOR EACH ROW EXECUTE FUNCTION ai.reject_risk_evidence_mutation()"
        )
    op.execute("REVOKE ALL ON FUNCTION ai.guard_risk_analysis_run_update() FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION ai.reject_risk_evidence_mutation() FROM PUBLIC")
    op.execute(f"GRANT SELECT, INSERT ON ai.risk_analysis_run TO {runtime_role}")
    op.execute(
        f"GRANT UPDATE (status, risk_level, score, evidence_status, "
        f"safe_failure_code, completed_at) ON ai.risk_analysis_run TO {runtime_role}"
    )
    op.execute(f"GRANT SELECT, INSERT ON ai.risk_finding TO {runtime_role}")
    op.execute(f"GRANT SELECT, INSERT ON ai.risk_evidence TO {runtime_role}")


def downgrade() -> None:
    has_risk_data = (
        op.get_bind()
        .exec_driver_sql("SELECT EXISTS (SELECT 1 FROM ai.risk_analysis_run)")
        .scalar_one()
    )
    if has_risk_data:
        raise RuntimeError(
            "Refusing to remove persisted risk analysis evidence; "
            "use a forward migration or owner-approved restore"
        )
    op.execute("DROP TABLE ai.risk_evidence")
    op.execute("DROP TABLE ai.risk_finding")
    op.execute("DROP TABLE ai.risk_analysis_run")
    op.execute("DROP FUNCTION ai.reject_risk_evidence_mutation()")
    op.execute("DROP FUNCTION ai.guard_risk_analysis_run_update()")
