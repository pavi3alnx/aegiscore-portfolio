"""Add policy lifecycle, source evidence, and synthetic vector tables.

Revision ID: 20261229_0003
Revises: 20261227_0002
Create Date: 2026-12-29
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

from sqlalchemy import text

from alembic import op

revision: str = "20261229_0003"
down_revision: str | Sequence[str] | None = "20261227_0002"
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


def _require_pgvector() -> None:
    row = (
        op.get_bind()
        .execute(
            text(
                """
            SELECT e.extversion, n.nspname
            FROM pg_catalog.pg_extension AS e
            JOIN pg_catalog.pg_namespace AS n ON n.oid = e.extnamespace
            WHERE e.extname = 'vector'
            """
            )
        )
        .one_or_none()
    )
    if row != ("1.0.0", "ai"):
        raise RuntimeError(
            "pgvector 1.0.0 must be administrator-installed in the ai schema "
            "before this policy migration; Alembic will not install or alter extensions"
        )


def upgrade() -> None:
    _require_pgvector()
    runtime_role = _runtime_role_sql()

    op.execute(
        """
        CREATE TABLE ai.policy_document (
            id uuid PRIMARY KEY,
            created_by uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_document_version (
            id uuid PRIMARY KEY,
            document_id uuid NOT NULL REFERENCES ai.policy_document(id)
                ON DELETE RESTRICT,
            version integer NOT NULL CHECK (version > 0),
            parent_version_id uuid,
            status text NOT NULL DEFAULT 'UPLOADED' CHECK (status IN (
                'UPLOADED', 'PROCESSING', 'REVIEW_REQUIRED', 'PROCESSING_FAILED',
                'REJECTED', 'PUBLISHED', 'WITHDRAWN'
            )),
            original_bytes bytea NOT NULL CHECK (octet_length(original_bytes) > 0),
            display_filename text NOT NULL CHECK (
                length(btrim(display_filename)) BETWEEN 1 AND 255
            ),
            media_type text NOT NULL CHECK (media_type IN (
                'application/pdf',
                'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                'text/plain'
            )),
            source_sha256 bytea NOT NULL CHECK (octet_length(source_sha256) = 32),
            uploaded_by uuid NOT NULL,
            audience text NOT NULL CHECK (length(btrim(audience)) BETWEEN 1 AND 128),
            parser_version text NOT NULL CHECK (length(btrim(parser_version)) > 0),
            chunker_version text NOT NULL CHECK (length(btrim(chunker_version)) > 0),
            effective_from timestamptz,
            effective_until timestamptz,
            reviewed_by uuid,
            reviewed_at timestamptz,
            published_at timestamptz,
            withdrawn_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (document_id, version),
            UNIQUE (document_id, id),
            FOREIGN KEY (document_id, parent_version_id)
                REFERENCES ai.policy_document_version(document_id, id)
                ON DELETE RESTRICT,
            CHECK (effective_until IS NULL OR (
                effective_from IS NOT NULL AND effective_until > effective_from
            )),
            CHECK (status <> 'PUBLISHED' OR (
                effective_from IS NOT NULL AND reviewed_by IS NOT NULL
                AND reviewed_at IS NOT NULL AND published_at IS NOT NULL
                AND withdrawn_at IS NULL
            )),
            CHECK (status <> 'WITHDRAWN' OR (
                published_at IS NOT NULL AND withdrawn_at IS NOT NULL
            ))
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_category_assignment (
            id uuid PRIMARY KEY,
            policy_version_id uuid NOT NULL REFERENCES ai.policy_document_version(id)
                ON DELETE RESTRICT,
            category text NOT NULL CHECK (length(btrim(category)) BETWEEN 1 AND 160),
            authoritative boolean NOT NULL,
            assigned_by uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (policy_version_id, category)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.embedding_profile (
            id uuid PRIMARY KEY,
            profile_key text NOT NULL UNIQUE,
            provider text NOT NULL,
            model_version text NOT NULL,
            dimensions integer NOT NULL,
            distance_metric text NOT NULL,
            synthetic boolean NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK (
                profile_key = 'synthetic-v1' AND provider = 'synthetic'
                AND model_version = 'deterministic-v1' AND dimensions = 8
                AND distance_metric = 'cosine' AND synthetic
            )
        )
        """
    )
    op.execute(
        """
        INSERT INTO ai.embedding_profile (
            id, profile_key, provider, model_version, dimensions,
            distance_metric, synthetic
        ) VALUES (
            '00000000-0000-4000-8000-000000000008', 'synthetic-v1',
            'synthetic', 'deterministic-v1', 8, 'cosine', true
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_processing_run (
            id uuid PRIMARY KEY,
            policy_version_id uuid NOT NULL REFERENCES ai.policy_document_version(id)
                ON DELETE RESTRICT,
            stage text NOT NULL CHECK (stage IN ('PARSE', 'CHUNK', 'EMBED')),
            idempotency_key text NOT NULL UNIQUE CHECK (
                length(btrim(idempotency_key)) BETWEEN 8 AND 200
            ),
            source_sha256 bytea NOT NULL CHECK (octet_length(source_sha256) = 32),
            tool_version text NOT NULL CHECK (length(btrim(tool_version)) > 0),
            embedding_profile_id uuid REFERENCES ai.embedding_profile(id)
                ON DELETE RESTRICT,
            status text NOT NULL DEFAULT 'QUEUED' CHECK (status IN (
                'QUEUED', 'RUNNING', 'RETRYABLE_FAILED', 'SUCCEEDED',
                'FAILED', 'CANCELLED'
            )),
            attempt integer NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 5),
            max_attempts integer NOT NULL DEFAULT 3
                CHECK (max_attempts BETWEEN 1 AND 5),
            fencing_token bigint NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
            lease_expires_at timestamptz,
            safe_failure_code text CHECK (
                safe_failure_code IS NULL OR safe_failure_code ~ '^[A-Z0-9_]{1,64}$'
            ),
            started_at timestamptz,
            completed_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE NULLS NOT DISTINCT (
                policy_version_id, stage, source_sha256, tool_version,
                embedding_profile_id
            ),
            UNIQUE (policy_version_id, id),
            CHECK ((stage = 'EMBED') = (embedding_profile_id IS NOT NULL)),
            CHECK ((status = 'RUNNING') = (lease_expires_at IS NOT NULL)),
            CHECK (
                (status IN ('RETRYABLE_FAILED', 'SUCCEEDED', 'FAILED', 'CANCELLED'))
                = (completed_at IS NOT NULL)
            )
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_chunk (
            id uuid PRIMARY KEY,
            policy_version_id uuid NOT NULL REFERENCES ai.policy_document_version(id)
                ON DELETE RESTRICT,
            processing_run_id uuid NOT NULL,
            fencing_token bigint NOT NULL CHECK (fencing_token > 0),
            source_sha256 bytea NOT NULL CHECK (octet_length(source_sha256) = 32),
            ordinal integer NOT NULL CHECK (ordinal > 0),
            section_path text NOT NULL DEFAULT '',
            page_start integer CHECK (page_start IS NULL OR page_start > 0),
            page_end integer CHECK (page_end IS NULL OR page_end > 0),
            source_start integer CHECK (source_start IS NULL OR source_start >= 0),
            source_end integer CHECK (source_end IS NULL OR source_end > source_start),
            chunk_text text NOT NULL CHECK (length(btrim(chunk_text)) > 0),
            chunk_sha256 bytea NOT NULL CHECK (octet_length(chunk_sha256) = 32),
            chunker_version text NOT NULL CHECK (length(btrim(chunker_version)) > 0),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (policy_version_id, ordinal),
            UNIQUE (policy_version_id, id),
            FOREIGN KEY (policy_version_id, processing_run_id)
                REFERENCES ai.policy_processing_run(policy_version_id, id)
                ON DELETE RESTRICT,
            CHECK ((source_start IS NULL) = (source_end IS NULL)),
            CHECK ((page_start IS NULL) = (page_end IS NULL)),
            CHECK (
                page_end IS NULL OR (page_start IS NOT NULL AND page_end >= page_start)
            )
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_category_conflict (
            id uuid PRIMARY KEY,
            category text NOT NULL CHECK (length(btrim(category)) BETWEEN 1 AND 160),
            policy_version_a_id uuid NOT NULL REFERENCES ai.policy_document_version(id)
                ON DELETE RESTRICT,
            evidence_chunk_a_id uuid NOT NULL,
            policy_version_b_id uuid NOT NULL REFERENCES ai.policy_document_version(id)
                ON DELETE RESTRICT,
            evidence_chunk_b_id uuid NOT NULL,
            effective_from timestamptz NOT NULL,
            effective_until timestamptz,
            status text NOT NULL CHECK (status IN ('UNRESOLVED', 'RESOLUTION')),
            resolves_conflict_id uuid UNIQUE REFERENCES ai.policy_category_conflict(id)
                ON DELETE RESTRICT,
            resolution_rationale text,
            created_by uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (policy_version_a_id, evidence_chunk_a_id)
                REFERENCES ai.policy_chunk(policy_version_id, id)
                ON DELETE RESTRICT,
            FOREIGN KEY (policy_version_b_id, evidence_chunk_b_id)
                REFERENCES ai.policy_chunk(policy_version_id, id)
                ON DELETE RESTRICT,
            CHECK (policy_version_a_id <> policy_version_b_id),
            CHECK (effective_until IS NULL OR effective_until > effective_from),
            CHECK (
                (status = 'UNRESOLVED' AND resolves_conflict_id IS NULL
                    AND resolution_rationale IS NULL)
                OR (status = 'RESOLUTION' AND resolves_conflict_id IS NOT NULL
                    AND resolution_rationale IS NOT NULL
                    AND length(btrim(resolution_rationale)) BETWEEN 1 AND 2000)
            )
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_chunk_embedding (
            id uuid PRIMARY KEY,
            policy_version_id uuid NOT NULL,
            chunk_id uuid NOT NULL,
            profile_id uuid NOT NULL REFERENCES ai.embedding_profile(id)
                ON DELETE RESTRICT,
            processing_run_id uuid NOT NULL,
            fencing_token bigint NOT NULL CHECK (fencing_token > 0),
            source_sha256 bytea NOT NULL CHECK (octet_length(source_sha256) = 32),
            chunk_sha256 bytea NOT NULL CHECK (octet_length(chunk_sha256) = 32),
            embedding ai.vector(8) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (chunk_id, profile_id, chunk_sha256),
            FOREIGN KEY (policy_version_id, chunk_id)
                REFERENCES ai.policy_chunk(policy_version_id, id) ON DELETE RESTRICT,
            FOREIGN KEY (policy_version_id, processing_run_id)
                REFERENCES ai.policy_processing_run(policy_version_id, id)
                ON DELETE RESTRICT
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_answer_evidence (
            id uuid PRIMARY KEY,
            run_id uuid NOT NULL REFERENCES ai.ai_run(id) ON DELETE RESTRICT,
            policy_version_id uuid NOT NULL,
            chunk_id uuid NOT NULL,
            chunk_sha256 bytea NOT NULL CHECK (octet_length(chunk_sha256) = 32),
            retrieved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (run_id, chunk_id),
            FOREIGN KEY (policy_version_id, chunk_id)
                REFERENCES ai.policy_chunk(policy_version_id, id) ON DELETE RESTRICT
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ai.policy_admin_event (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL,
            action text NOT NULL CHECK (action IN (
                'UPLOAD', 'REVIEW', 'CATEGORY_ASSIGN', 'AUTHORITY_MARK',
                'PUBLISH', 'WITHDRAW', 'ARCHIVE', 'DELETE',
                'CONFLICT_RECORDED', 'CONFLICT_RESOLVED',
                'LEGAL_HOLD_SET', 'LEGAL_HOLD_RELEASE'
            )),
            document_id uuid REFERENCES ai.policy_document(id) ON DELETE RESTRICT,
            policy_version_id uuid REFERENCES ai.policy_document_version(id)
                ON DELETE RESTRICT,
            source_sha256 bytea CHECK (
                source_sha256 IS NULL OR octet_length(source_sha256) = 32
            ),
            metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (
                jsonb_typeof(metadata) = 'object'
            ),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
        """
    )

    op.execute(
        "CREATE INDEX policy_version_status_effective_idx "
        "ON ai.policy_document_version (status, effective_from, effective_until)"
    )
    op.execute(
        "CREATE INDEX policy_version_document_idx "
        "ON ai.policy_document_version (document_id, version DESC)"
    )
    op.execute(
        "CREATE INDEX policy_category_lookup_idx "
        "ON ai.policy_category_assignment (category, policy_version_id)"
    )
    op.execute(
        "CREATE INDEX policy_processing_lease_idx "
        "ON ai.policy_processing_run (status, lease_expires_at)"
    )
    op.execute(
        "CREATE INDEX policy_processing_version_idx "
        "ON ai.policy_processing_run (policy_version_id, stage, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX policy_chunk_version_section_idx "
        "ON ai.policy_chunk (policy_version_id, section_path, ordinal)"
    )
    op.execute(
        "CREATE INDEX policy_conflict_category_interval_idx "
        "ON ai.policy_category_conflict (category, effective_from, effective_until)"
    )
    op.execute(
        "CREATE INDEX policy_embedding_profile_chunk_idx "
        "ON ai.policy_chunk_embedding (profile_id, chunk_id)"
    )
    op.execute(
        "CREATE INDEX policy_evidence_run_idx "
        "ON ai.policy_answer_evidence (run_id, retrieved_at)"
    )
    op.execute(
        "CREATE INDEX policy_admin_event_document_idx "
        "ON ai.policy_admin_event (document_id, created_at DESC)"
    )

    op.execute(
        """
        CREATE FUNCTION ai.reject_policy_row_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'policy source and evidence rows are append-only';
        END;
        $$
        """
    )
    for table in (
        "policy_document",
        "policy_category_assignment",
        "embedding_profile",
        "policy_chunk",
        "policy_category_conflict",
        "policy_chunk_embedding",
        "policy_answer_evidence",
        "policy_admin_event",
    ):
        op.execute(
            f"CREATE TRIGGER {table}_append_only "
            f"BEFORE UPDATE OR DELETE ON ai.{table} "
            "FOR EACH ROW EXECUTE FUNCTION ai.reject_policy_row_mutation()"
        )

    op.execute(
        """
        CREATE FUNCTION ai.guard_policy_version_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF ROW(
                NEW.id, NEW.document_id, NEW.version, NEW.parent_version_id,
                NEW.original_bytes, NEW.display_filename, NEW.media_type,
                NEW.source_sha256, NEW.uploaded_by, NEW.audience,
                NEW.parser_version, NEW.chunker_version, NEW.created_at
            ) IS DISTINCT FROM ROW(
                OLD.id, OLD.document_id, OLD.version, OLD.parent_version_id,
                OLD.original_bytes, OLD.display_filename, OLD.media_type,
                OLD.source_sha256, OLD.uploaded_by, OLD.audience,
                OLD.parser_version, OLD.chunker_version, OLD.created_at
            ) THEN
                RAISE EXCEPTION 'policy version source identity is immutable';
            END IF;

            IF OLD.status = NEW.status THEN
                IF OLD.status = 'PUBLISHED'
                    AND OLD.effective_until IS NULL
                    AND NEW.effective_until > OLD.effective_from
                    AND ROW(
                        NEW.effective_from, NEW.reviewed_by, NEW.reviewed_at,
                        NEW.published_at, NEW.withdrawn_at
                    ) IS NOT DISTINCT FROM ROW(
                        OLD.effective_from, OLD.reviewed_by, OLD.reviewed_at,
                        OLD.published_at, OLD.withdrawn_at
                    ) THEN
                    PERFORM pg_catalog.pg_advisory_xact_lock(
                        pg_catalog.hashtextextended(NEW.document_id::text, 0)
                    );
                    RETURN NEW;
                END IF;
                IF ROW(
                    NEW.effective_from, NEW.effective_until, NEW.reviewed_by,
                    NEW.reviewed_at, NEW.published_at, NEW.withdrawn_at
                ) IS NOT DISTINCT FROM ROW(
                    OLD.effective_from, OLD.effective_until, OLD.reviewed_by,
                    OLD.reviewed_at, OLD.published_at, OLD.withdrawn_at
                ) THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'policy version lifecycle metadata is immutable';
            END IF;

            IF NOT (
                (OLD.status = 'UPLOADED' AND NEW.status IN ('PROCESSING', 'REJECTED'))
                OR (OLD.status = 'PROCESSING'
                    AND NEW.status IN ('REVIEW_REQUIRED', 'PROCESSING_FAILED'))
                OR (OLD.status = 'REVIEW_REQUIRED'
                    AND NEW.status IN ('PUBLISHED', 'REJECTED'))
                OR (OLD.status = 'PUBLISHED' AND NEW.status = 'WITHDRAWN')
            ) THEN
                RAISE EXCEPTION 'invalid policy version status transition';
            END IF;

            IF NEW.status = 'REVIEW_REQUIRED' AND (
                NOT EXISTS (
                    SELECT 1 FROM ai.policy_processing_run
                    WHERE policy_version_id = NEW.id AND stage = 'PARSE'
                        AND source_sha256 = NEW.source_sha256
                        AND tool_version = NEW.parser_version
                        AND status = 'SUCCEEDED'
                ) OR NOT EXISTS (
                    SELECT 1
                    FROM ai.policy_chunk AS c
                    JOIN ai.policy_processing_run AS r
                      ON r.id = c.processing_run_id
                     AND r.policy_version_id = c.policy_version_id
                    WHERE c.policy_version_id = NEW.id
                        AND c.source_sha256 = NEW.source_sha256
                        AND c.chunker_version = NEW.chunker_version
                        AND r.stage = 'CHUNK'
                        AND r.source_sha256 = NEW.source_sha256
                        AND r.tool_version = NEW.chunker_version
                        AND r.status = 'SUCCEEDED'
                )
            ) THEN
                RAISE EXCEPTION
                    'policy review requires successful parse and chunk runs';
            END IF;
            IF NEW.status = 'PUBLISHED' THEN
                IF NEW.effective_from IS NULL OR NEW.reviewed_by IS NULL
                    OR NEW.reviewed_at IS NULL OR NEW.published_at IS NULL
                    OR NEW.withdrawn_at IS NOT NULL THEN
                    RAISE EXCEPTION 'publication metadata is incomplete';
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM ai.policy_chunk WHERE policy_version_id = NEW.id
                ) OR NOT EXISTS (
                    SELECT 1 FROM ai.policy_category_assignment
                    WHERE policy_version_id = NEW.id AND authoritative
                ) THEN
                    RAISE EXCEPTION
                        'publication requires chunks and an authoritative category';
                END IF;
                PERFORM pg_catalog.pg_advisory_xact_lock(
                    pg_catalog.hashtextextended(NEW.document_id::text, 0)
                );
                IF EXISTS (
                    SELECT 1 FROM ai.policy_document_version AS other
                    WHERE other.document_id = NEW.document_id
                        AND other.id <> NEW.id
                        AND other.status = 'PUBLISHED'
                        AND other.effective_from < COALESCE(
                            NEW.effective_until, 'infinity'::timestamptz
                        )
                        AND COALESCE(
                            other.effective_until, 'infinity'::timestamptz
                        ) > NEW.effective_from
                ) THEN
                    RAISE EXCEPTION 'published policy intervals may not overlap';
                END IF;
            ELSIF NEW.status = 'WITHDRAWN' THEN
                IF NEW.withdrawn_at IS NULL
                    OR ROW(
                        NEW.effective_from, NEW.effective_until, NEW.reviewed_by,
                        NEW.reviewed_at, NEW.published_at
                    ) IS DISTINCT FROM ROW(
                        OLD.effective_from, OLD.effective_until, OLD.reviewed_by,
                        OLD.reviewed_at, OLD.published_at
                    ) THEN
                    RAISE EXCEPTION 'withdrawal may only set its timestamp';
                END IF;
            ELSIF ROW(
                NEW.effective_from, NEW.effective_until, NEW.reviewed_by,
                NEW.reviewed_at, NEW.published_at, NEW.withdrawn_at
            ) IS DISTINCT FROM ROW(
                OLD.effective_from, OLD.effective_until, OLD.reviewed_by,
                OLD.reviewed_at, OLD.published_at, OLD.withdrawn_at
            ) THEN
                RAISE EXCEPTION 'invalid policy lifecycle metadata update';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_version_lifecycle_guard
        BEFORE UPDATE ON ai.policy_document_version
        FOR EACH ROW EXECUTE FUNCTION ai.guard_policy_version_update()
        """
    )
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
                OR (
                    OLD.status = 'RUNNING'
                    AND OLD.lease_expires_at <= clock_timestamp()
                )
            );
            IF is_claim THEN
                IF NEW.attempt <> OLD.attempt + 1
                    OR NEW.attempt > NEW.max_attempts
                    OR NEW.fencing_token <> OLD.fencing_token + 1
                    OR NEW.lease_expires_at <= clock_timestamp()
                    OR NEW.started_at IS NULL
                    OR NEW.completed_at IS NOT NULL THEN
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
        """
        CREATE FUNCTION ai.guard_policy_chunk_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM ai.policy_processing_run AS r
                JOIN ai.policy_document_version AS v
                  ON v.id = r.policy_version_id
                WHERE r.id = NEW.processing_run_id
                    AND r.policy_version_id = NEW.policy_version_id
                    AND r.stage = 'CHUNK'
                    AND r.status = 'RUNNING'
                    AND r.lease_expires_at > clock_timestamp()
                    AND r.fencing_token = NEW.fencing_token
                    AND r.source_sha256 = NEW.source_sha256
                    AND v.source_sha256 = NEW.source_sha256
                    AND v.chunker_version = NEW.chunker_version
                    AND r.tool_version = NEW.chunker_version
            ) THEN
                RAISE EXCEPTION 'chunk source, stage, or worker fence is invalid';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_chunk_source_guard
        BEFORE INSERT ON ai.policy_chunk
        FOR EACH ROW EXECUTE FUNCTION ai.guard_policy_chunk_insert()
        """
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_policy_conflict_resolution() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE prior_conflict ai.policy_category_conflict%ROWTYPE;
        BEGIN
            IF NEW.status = 'RESOLUTION' THEN
                SELECT * INTO prior_conflict
                FROM ai.policy_category_conflict
                WHERE id = NEW.resolves_conflict_id AND status = 'UNRESOLVED';
                IF NOT FOUND OR prior_conflict.category <> NEW.category
                    OR prior_conflict.policy_version_a_id <> NEW.policy_version_a_id
                    OR prior_conflict.evidence_chunk_a_id <> NEW.evidence_chunk_a_id
                    OR prior_conflict.policy_version_b_id <> NEW.policy_version_b_id
                    OR prior_conflict.evidence_chunk_b_id <> NEW.evidence_chunk_b_id
                    OR prior_conflict.effective_from <> NEW.effective_from
                    OR prior_conflict.effective_until IS DISTINCT FROM
                        NEW.effective_until THEN
                    RAISE EXCEPTION 'conflict resolution does not match an open record';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_conflict_resolution_guard
        BEFORE INSERT ON ai.policy_category_conflict
        FOR EACH ROW EXECUTE FUNCTION ai.guard_policy_conflict_resolution()
        """
    )
    op.execute(
        """
        CREATE FUNCTION ai.guard_policy_embedding_insert() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM ai.policy_chunk AS c
                JOIN ai.policy_processing_run AS r
                  ON r.policy_version_id = c.policy_version_id
                JOIN ai.embedding_profile AS p ON p.id = NEW.profile_id
                WHERE c.id = NEW.chunk_id
                    AND c.policy_version_id = NEW.policy_version_id
                    AND c.chunk_sha256 = NEW.chunk_sha256
                    AND r.id = NEW.processing_run_id
                    AND r.stage = 'EMBED'
                    AND r.status = 'RUNNING'
                    AND r.lease_expires_at > clock_timestamp()
                    AND r.fencing_token = NEW.fencing_token
                    AND r.source_sha256 = NEW.source_sha256
                    AND r.embedding_profile_id = NEW.profile_id
                    AND p.profile_key = 'synthetic-v1'
                    AND p.dimensions = 8
            ) THEN
                RAISE EXCEPTION 'embedding source, profile, or worker fence is invalid';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER policy_embedding_source_guard
        BEFORE INSERT ON ai.policy_chunk_embedding
        FOR EACH ROW EXECUTE FUNCTION ai.guard_policy_embedding_insert()
        """
    )

    for function in (
        "reject_policy_row_mutation()",
        "guard_policy_version_update()",
        "guard_policy_processing_run_update()",
        "guard_policy_chunk_insert()",
        "guard_policy_conflict_resolution()",
        "guard_policy_embedding_insert()",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION ai.{function} FROM PUBLIC")

    op.execute(f"GRANT USAGE ON SCHEMA ai TO {runtime_role}")
    for table in (
        "policy_document",
        "policy_document_version",
        "policy_category_assignment",
        "policy_category_conflict",
        "policy_processing_run",
        "policy_chunk",
        "policy_chunk_embedding",
        "policy_answer_evidence",
        "policy_admin_event",
    ):
        op.execute(f"GRANT SELECT, INSERT ON ai.{table} TO {runtime_role}")
    op.execute(f"GRANT SELECT ON ai.embedding_profile TO {runtime_role}")
    op.execute(
        f"GRANT UPDATE (status, effective_from, effective_until, reviewed_by, "
        f"reviewed_at, published_at, withdrawn_at) ON ai.policy_document_version "
        f"TO {runtime_role}"
    )
    op.execute(
        f"GRANT UPDATE (status, attempt, fencing_token, lease_expires_at, "
        f"safe_failure_code, started_at, completed_at, updated_at) "
        f"ON ai.policy_processing_run TO {runtime_role}"
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_policy_data = bind.execute(
        text(
            """
            SELECT EXISTS (
                SELECT 1 FROM ai.policy_document
                UNION ALL SELECT 1 FROM ai.policy_document_version
                UNION ALL SELECT 1 FROM ai.policy_category_assignment
                UNION ALL SELECT 1 FROM ai.policy_category_conflict
                UNION ALL SELECT 1 FROM ai.policy_processing_run
                UNION ALL SELECT 1 FROM ai.policy_chunk
                UNION ALL SELECT 1 FROM ai.policy_chunk_embedding
                UNION ALL SELECT 1 FROM ai.policy_answer_evidence
                UNION ALL SELECT 1 FROM ai.policy_admin_event
            )
            """
        )
    ).scalar_one()
    if has_policy_data:
        raise RuntimeError(
            "Refusing policy schema downgrade because policy data exists; "
            "use a forward migration or an owner-approved restore"
        )

    for table in (
        "policy_answer_evidence",
        "policy_chunk_embedding",
        "policy_category_conflict",
        "policy_chunk",
        "policy_category_assignment",
        "policy_processing_run",
        "policy_admin_event",
        "policy_document_version",
        "policy_document",
        "embedding_profile",
    ):
        op.drop_table(table, schema="ai")
    for function in (
        "guard_policy_embedding_insert()",
        "guard_policy_conflict_resolution()",
        "guard_policy_processing_run_update()",
        "guard_policy_chunk_insert()",
        "guard_policy_version_update()",
        "reject_policy_row_mutation()",
    ):
        op.execute(f"DROP FUNCTION ai.{function}")
