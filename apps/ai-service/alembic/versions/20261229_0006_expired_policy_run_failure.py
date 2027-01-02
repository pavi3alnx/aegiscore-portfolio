"""Allow only exhausted expired policy runs to close as failed.

Revision ID: 20261229_0006
Revises: 20261229_0005
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261229_0006"
down_revision: str | Sequence[str] | None = "20261229_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "DROP TRIGGER policy_processing_run_lifecycle_guard ON ai.policy_processing_run"
    )
    op.execute("DROP FUNCTION ai.guard_policy_processing_run_update()")
    op.execute(
        """
        CREATE FUNCTION ai.guard_policy_processing_run_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE is_claim boolean; is_exhausted_expired_failure boolean;
        BEGIN
            IF ROW(
                NEW.id, NEW.policy_version_id, NEW.stage, NEW.idempotency_key,
                NEW.source_sha256, NEW.tool_version, NEW.embedding_profile_id,
                NEW.max_attempts, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.policy_version_id, OLD.stage, OLD.idempotency_key,
                OLD.source_sha256, OLD.tool_version, OLD.embedding_profile_id,
                OLD.max_attempts, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'policy processing identity is immutable';
            END IF;

            is_claim := NEW.status = 'RUNNING' AND (
                OLD.status IN ('QUEUED', 'RETRYABLE_FAILED')
                OR (OLD.status = 'RUNNING'
                    AND OLD.lease_expires_at <= clock_timestamp())
            );
            IF is_claim THEN
                IF NEW.attempt <> OLD.attempt + 1
                    OR NEW.attempt > NEW.max_attempts
                    OR NEW.fencing_token <> OLD.fencing_token + 1
                    OR NEW.lease_expires_at <= clock_timestamp()
                    OR NEW.started_at IS NULL OR NEW.completed_at IS NOT NULL THEN
                    RAISE EXCEPTION 'invalid policy processing lease claim';
                END IF;
                RETURN NEW;
            END IF;

            is_exhausted_expired_failure := OLD.status = 'RUNNING'
                AND OLD.lease_expires_at <= clock_timestamp()
                AND NEW.status = 'FAILED'
                AND OLD.attempt = OLD.max_attempts;
            IF is_exhausted_expired_failure THEN
                IF NEW.fencing_token <> OLD.fencing_token
                    OR NEW.attempt <> OLD.attempt
                    OR NEW.lease_expires_at IS NOT NULL
                    OR NEW.completed_at IS NULL
                    OR NEW.safe_failure_code <> 'RETRY_EXHAUSTED' THEN
                    RAISE EXCEPTION 'invalid exhausted policy run failure';
                END IF;
                RETURN NEW;
            END IF;

            IF OLD.status = 'RUNNING'
                AND OLD.lease_expires_at <= clock_timestamp() THEN
                RAISE EXCEPTION 'expired policy processing lease cannot complete';
            END IF;
            IF OLD.status = NEW.status THEN
                RAISE EXCEPTION 'policy run requires a valid lease transition';
            END IF;
            IF NOT (
                (OLD.status = 'QUEUED' AND NEW.status = 'CANCELLED')
                OR (OLD.status = 'RUNNING' AND NEW.status IN (
                    'RETRYABLE_FAILED', 'SUCCEEDED', 'FAILED', 'CANCELLED'
                ))
                OR (OLD.status = 'RETRYABLE_FAILED' AND NEW.status IN (
                    'FAILED', 'CANCELLED'
                ))
            ) THEN
                RAISE EXCEPTION 'invalid policy processing status transition';
            END IF;
            IF NEW.fencing_token <> OLD.fencing_token
                OR NEW.attempt <> OLD.attempt
                OR NEW.lease_expires_at IS NOT NULL
                OR NEW.completed_at IS NULL THEN
                RAISE EXCEPTION 'policy run completion has invalid lease metadata';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_processing_run_lifecycle_guard
        BEFORE UPDATE ON ai.policy_processing_run
        FOR EACH ROW EXECUTE FUNCTION ai.guard_policy_processing_run_update()
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION ai.guard_policy_processing_run_update() FROM PUBLIC"
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER policy_processing_run_lifecycle_guard ON ai.policy_processing_run"
    )
    op.execute("DROP FUNCTION ai.guard_policy_processing_run_update()")
    op.execute(
        """
        CREATE FUNCTION ai.guard_policy_processing_run_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE is_claim boolean;
        BEGIN
            IF ROW(
                NEW.id, NEW.policy_version_id, NEW.stage, NEW.idempotency_key,
                NEW.source_sha256, NEW.tool_version, NEW.embedding_profile_id,
                NEW.max_attempts, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.policy_version_id, OLD.stage, OLD.idempotency_key,
                OLD.source_sha256, OLD.tool_version, OLD.embedding_profile_id,
                OLD.max_attempts, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'policy processing identity is immutable';
            END IF;
            is_claim := NEW.status = 'RUNNING' AND (
                OLD.status IN ('QUEUED', 'RETRYABLE_FAILED')
                OR (OLD.status = 'RUNNING'
                    AND OLD.lease_expires_at <= clock_timestamp())
            );
            IF is_claim THEN
                IF NEW.attempt <> OLD.attempt + 1
                    OR NEW.attempt > NEW.max_attempts
                    OR NEW.fencing_token <> OLD.fencing_token + 1
                    OR NEW.lease_expires_at <= clock_timestamp()
                    OR NEW.started_at IS NULL OR NEW.completed_at IS NOT NULL THEN
                    RAISE EXCEPTION 'invalid policy processing lease claim';
                END IF;
                RETURN NEW;
            END IF;
            IF OLD.status = 'RUNNING'
                AND OLD.lease_expires_at <= clock_timestamp() THEN
                RAISE EXCEPTION 'expired policy processing lease cannot complete';
            END IF;
            IF OLD.status = NEW.status THEN
                RAISE EXCEPTION 'policy run requires a valid lease transition';
            END IF;
            IF NOT (
                (OLD.status = 'QUEUED' AND NEW.status = 'CANCELLED')
                OR (OLD.status = 'RUNNING' AND NEW.status IN (
                    'RETRYABLE_FAILED', 'SUCCEEDED', 'FAILED', 'CANCELLED'
                ))
                OR (OLD.status = 'RETRYABLE_FAILED' AND NEW.status IN (
                    'FAILED', 'CANCELLED'
                ))
            ) THEN
                RAISE EXCEPTION 'invalid policy processing status transition';
            END IF;
            IF NEW.fencing_token <> OLD.fencing_token
                OR NEW.attempt <> OLD.attempt
                OR NEW.lease_expires_at IS NOT NULL
                OR NEW.completed_at IS NULL THEN
                RAISE EXCEPTION 'policy run completion has invalid lease metadata';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_processing_run_lifecycle_guard
        BEFORE UPDATE ON ai.policy_processing_run
        FOR EACH ROW EXECUTE FUNCTION ai.guard_policy_processing_run_update()
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION ai.guard_policy_processing_run_update() FROM PUBLIC"
    )
