"""Add AI-owned conversation, draft, run, replay, and submission tables.

Revision ID: 20261227_0002
Revises: 20261226_0001
Create Date: 2026-12-27
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261227_0002"
down_revision: str | Sequence[str] | None = "20261226_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE ai.conversation (
            id uuid PRIMARY KEY,
            owner_id uuid NOT NULL,
            status text NOT NULL DEFAULT 'ACTIVE'
                CHECK (status IN ('ACTIVE', 'SUBMITTED', 'CANCELLED', 'EXPIRED')),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            idle_expires_at timestamptz NOT NULL,
            absolute_expires_at timestamptz NOT NULL,
            row_version bigint NOT NULL DEFAULT 1 CHECK (row_version > 0),
            CHECK (created_at <= idle_expires_at),
            CHECK (created_at <= absolute_expires_at),
            CHECK (idle_expires_at <= absolute_expires_at)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX conversation_owner_status_idx
            ON ai.conversation (owner_id, status, updated_at DESC)
        """
    )
    op.execute(
        """
        CREATE TABLE ai.message (
            id uuid PRIMARY KEY,
            conversation_id uuid NOT NULL REFERENCES ai.conversation(id),
            sequence integer NOT NULL CHECK (sequence > 0),
            client_message_id uuid NOT NULL,
            role text NOT NULL CHECK (role IN ('user', 'assistant')),
            content text NOT NULL CHECK (length(content) BETWEEN 1 AND 4000),
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (conversation_id, id),
            UNIQUE (conversation_id, sequence),
            UNIQUE (conversation_id, client_message_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.draft_version (
            id uuid PRIMARY KEY,
            conversation_id uuid NOT NULL REFERENCES ai.conversation(id),
            version integer NOT NULL CHECK (version > 0),
            parent_id uuid,
            status text NOT NULL DEFAULT 'COLLECTING'
                CHECK (status IN (
                    'COLLECTING', 'READY', 'SUBMITTING', 'SUBMISSION_UNKNOWN',
                    'SUBMITTED', 'REJECTED'
                )),
            fields jsonb NOT NULL,
            created_by text NOT NULL CHECK (created_by IN ('system', 'user')),
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (conversation_id, version),
            UNIQUE (conversation_id, id),
            FOREIGN KEY (conversation_id, parent_id)
                REFERENCES ai.draft_version(conversation_id, id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.ai_run (
            id uuid PRIMARY KEY,
            conversation_id uuid NOT NULL REFERENCES ai.conversation(id),
            message_id uuid NOT NULL UNIQUE,
            status text NOT NULL DEFAULT 'QUEUED'
                CHECK (status IN (
                    'QUEUED', 'RUNNING', 'RETRY_WAIT', 'SUCCEEDED', 'FAILED',
                    'REFUSED', 'CANCELLED', 'INTERRUPTED'
                )),
            fencing_token bigint NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
            lease_expires_at timestamptz,
            provider_version text NOT NULL DEFAULT 'stub',
            model_version text NOT NULL DEFAULT 'stub-v1',
            prompt_version text NOT NULL DEFAULT 'deterministic-v1',
            schema_version text NOT NULL DEFAULT 'request-extraction-v1',
            started_at timestamptz,
            completed_at timestamptz,
            safe_failure_code text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (conversation_id, id),
            FOREIGN KEY (conversation_id, message_id)
                REFERENCES ai.message(conversation_id, id)
        )
        """
    )
    op.execute("ALTER TABLE ai.message ADD COLUMN run_id uuid")
    op.execute(
        """
        ALTER TABLE ai.message
            ADD CONSTRAINT message_run_fk
            FOREIGN KEY (conversation_id, run_id)
            REFERENCES ai.ai_run(conversation_id, id)
        """
    )
    op.execute(
        """
        ALTER TABLE ai.message ADD CONSTRAINT message_run_role_ck CHECK (
            (role = 'user' AND run_id IS NULL)
            OR (role = 'assistant' AND run_id IS NOT NULL)
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX message_assistant_run_uq
            ON ai.message (run_id) WHERE role = 'assistant'
        """
    )
    op.execute(
        """
        CREATE TABLE ai.client_request_replay (
            id uuid PRIMARY KEY,
            owner_id uuid NOT NULL,
            operation text NOT NULL,
            client_request_id uuid NOT NULL,
            request_fingerprint bytea NOT NULL CHECK (
                octet_length(request_fingerprint) = 32
            ),
            status text NOT NULL CHECK (status IN ('IN_PROGRESS', 'COMPLETED')),
            response jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            UNIQUE (owner_id, operation, client_request_id),
            CHECK ((status = 'IN_PROGRESS' AND response IS NULL)
                OR (status = 'COMPLETED' AND response IS NOT NULL))
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.submission_attempt (
            id uuid PRIMARY KEY,
            draft_version_id uuid NOT NULL UNIQUE REFERENCES ai.draft_version(id),
            express_idempotency_key text NOT NULL UNIQUE
                CHECK (express_idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'),
            exact_payload bytea NOT NULL,
            payload_sha256 bytea NOT NULL CHECK (octet_length(payload_sha256) = 32),
            status text NOT NULL CHECK (status IN (
                'SUBMITTING', 'SUBMISSION_UNKNOWN', 'SUBMITTED', 'REJECTED'
            )),
            express_response jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX conversation_expiry_idx
            ON ai.conversation (idle_expires_at, absolute_expires_at)
            WHERE status = 'ACTIVE'
        """
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_conversation_status() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'ACTIVE' THEN
                    RAISE EXCEPTION 'new conversation must start active';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                OLD.status = 'ACTIVE' AND NEW.status IN (
                    'SUBMITTED', 'CANCELLED', 'EXPIRED'
                )
            ) THEN
                RAISE EXCEPTION 'invalid conversation status transition';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER conversation_status_guard
        BEFORE INSERT OR UPDATE ON ai.conversation
        FOR EACH ROW EXECUTE FUNCTION ai.guard_conversation_status()
        """
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_draft_version_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'COLLECTING' THEN
                    RAISE EXCEPTION 'new draft version must start collecting';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
                OR NEW.conversation_id IS DISTINCT FROM OLD.conversation_id
                OR NEW.version IS DISTINCT FROM OLD.version
                OR NEW.parent_id IS DISTINCT FROM OLD.parent_id
                OR NEW.fields IS DISTINCT FROM OLD.fields
                OR NEW.created_by IS DISTINCT FROM OLD.created_by
                OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'draft version content is immutable';
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'COLLECTING' AND NEW.status = 'READY')
                OR (OLD.status = 'READY' AND NEW.status = 'SUBMITTING')
                OR (OLD.status = 'SUBMITTING' AND NEW.status IN (
                    'SUBMISSION_UNKNOWN', 'SUBMITTED', 'REJECTED'
                ))
                OR (OLD.status = 'SUBMISSION_UNKNOWN' AND NEW.status IN (
                    'SUBMITTED', 'REJECTED'
                ))
            ) THEN
                RAISE EXCEPTION 'invalid draft status transition';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER draft_version_guard
        BEFORE INSERT OR UPDATE ON ai.draft_version
        FOR EACH ROW EXECUTE FUNCTION ai.guard_draft_version_update()
        """
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_submission_attempt_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'SUBMITTING' THEN
                    RAISE EXCEPTION 'new submission attempt must start submitting';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.id IS DISTINCT FROM OLD.id
                OR NEW.draft_version_id IS DISTINCT FROM OLD.draft_version_id
                OR NEW.express_idempotency_key IS DISTINCT FROM
                    OLD.express_idempotency_key
                OR NEW.exact_payload IS DISTINCT FROM OLD.exact_payload
                OR NEW.payload_sha256 IS DISTINCT FROM OLD.payload_sha256
                OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'submission attempt identity and payload are immutable';
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'SUBMITTING' AND NEW.status IN (
                    'SUBMISSION_UNKNOWN', 'SUBMITTED', 'REJECTED'
                ))
                OR (OLD.status = 'SUBMISSION_UNKNOWN' AND NEW.status IN (
                    'SUBMITTED', 'REJECTED'
                ))
            ) THEN
                RAISE EXCEPTION 'invalid submission attempt status transition';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER submission_attempt_guard
        BEFORE UPDATE ON ai.submission_attempt
        FOR EACH ROW EXECUTE FUNCTION ai.guard_submission_attempt_update()
        """
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_ai_run_status() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'QUEUED' OR NEW.fencing_token <> 0 THEN
                    RAISE EXCEPTION 'new AI run must start queued and unclaimed';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'QUEUED' AND NEW.status IN (
                    'RUNNING', 'CANCELLED', 'FAILED'
                ))
                OR (OLD.status = 'RUNNING' AND NEW.status IN (
                    'RETRY_WAIT', 'SUCCEEDED', 'FAILED', 'REFUSED', 'CANCELLED',
                    'INTERRUPTED'
                ))
                OR (OLD.status = 'RETRY_WAIT' AND NEW.status IN (
                    'RUNNING', 'FAILED', 'CANCELLED', 'INTERRUPTED'
                ))
                OR (OLD.status = 'INTERRUPTED' AND NEW.status IN ('QUEUED', 'FAILED'))
            ) THEN
                RAISE EXCEPTION 'invalid AI run status transition';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER ai_run_status_guard
        BEFORE INSERT OR UPDATE ON ai.ai_run
        FOR EACH ROW EXECUTE FUNCTION ai.guard_ai_run_status()
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ai.submission_attempt")
    op.execute("DROP TABLE IF EXISTS ai.client_request_replay")
    op.execute(
        "ALTER TABLE IF EXISTS ai.message DROP CONSTRAINT IF EXISTS message_run_fk"
    )
    op.execute("DROP TABLE IF EXISTS ai.ai_run")
    op.execute("DROP TABLE IF EXISTS ai.draft_version")
    op.execute("DROP TABLE IF EXISTS ai.message")
    op.execute("DROP TABLE IF EXISTS ai.conversation")
    op.execute("DROP FUNCTION IF EXISTS ai.guard_submission_attempt_update()")
    op.execute("DROP FUNCTION IF EXISTS ai.guard_draft_version_update()")
    op.execute("DROP FUNCTION IF EXISTS ai.guard_conversation_status()")
    op.execute("DROP FUNCTION IF EXISTS ai.guard_ai_run_status()")
