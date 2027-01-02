from __future__ import annotations

import asyncio
import hashlib
import json
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, BrokenBarrierError
from time import perf_counter, sleep
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic.config import Config
from psycopg import sql

from alembic import command
from app.db.identity import assert_ai_test_database
from app.policies.admin_repository import (
    PolicyAdminRepository,
    PolicyReplayConflict,
    PolicyStateConflict,
)
from app.policies.api_models import CategoryAssignment
from app.policies.chunking import chunk_policy_units
from app.policies.embedding_repository import (
    EmbeddingStateConflict,
    PolicyEmbeddingRepository,
    StaleEmbeddingRun,
)
from app.policies.embedding_service import PolicyEmbeddingService
from app.policies.embeddings import SyntheticEmbeddingProvider
from app.policies.ingestion_repository import PolicyIngestionRepository
from app.policies.parser import ParsedUnit
from app.policies.repository import ChunkRunContext, PolicyChunkRepository
from app.policies.retrieval import (
    EvidenceCitation,
    PolicyRetrievalRepository,
    RetrievalResult,
    RetrievalScope,
    RetrievalStatus,
)
from app.risk.models import (
    HistoricalAggregate,
    ResolvedRiskContext,
    RiskEvidence,
    RiskEvidenceKind,
    RiskFinding,
    RiskLevel,
    RiskRequestContext,
)
from app.risk.repository import (
    RiskAnalysisRepository,
    RiskExecutionInProgress,
    RiskRateLimited,
)
from app.risk.scoring import build_risk_response
from app.settings import Settings

pytestmark = pytest.mark.integration


def test_database_url_fixture_redacts_credentials(
    isolated_ai_test_database: str,
) -> None:
    assert "postgresql://" not in repr(isolated_ai_test_database)


def _alembic_config() -> Config:
    project_dir = Path(__file__).parents[2]
    config = Config(str(project_dir / "alembic.ini"))
    config.set_main_option("script_location", str(project_dir / "alembic"))
    return config


def test_fresh_and_repeat_upgrade_stays_in_ai_schema(
    isolated_ai_test_database: str,
    isolated_ai_test_roles: Any,
    runtime_privilege_granter: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "AI_MIGRATION_DATABASE_URL", isolated_ai_test_roles.migration_url
    )
    monkeypatch.setenv("AI_MIGRATION_EXPECTED_DATABASE", "aegiscore_ai_test")
    monkeypatch.setenv("AI_RUNTIME_DATABASE_ROLE", isolated_ai_test_roles.runtime_role)
    with psycopg.connect(isolated_ai_test_roles.migration_url) as connection:
        assert_ai_test_database(connection)

    with psycopg.connect(isolated_ai_test_database) as connection:
        assert_ai_test_database(connection)
        extension_before = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_extension "
            "WHERE extname = 'vector')"
        ).fetchone()
        assert extension_before == (False,)
        ai_schema_row = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'ai')"
        ).fetchone()
        assert ai_schema_row is not None
        assert ai_schema_row[0]
        ai_tables_before = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'ai'"
            ).fetchall()
        }
        if ai_tables_before:
            pytest.fail(
                "Fresh migration test requires a pre-created but empty ai schema"
            )
        public_tables_before = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }

    _assert_migration_role_is_schema_scoped(isolated_ai_test_roles)
    _assert_migration_cannot_mutate_outside_ai(isolated_ai_test_roles)

    config = _alembic_config()
    command.upgrade(config, "20261227_0002")
    runtime_privilege_granter()
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20261227_0002"
    )
    _assert_runtime_role_is_restricted(isolated_ai_test_roles)

    # The Phase 2 baseline must succeed before the separate DBA bootstrap.
    with pytest.raises(RuntimeError, match="administrator-installed in the ai schema"):
        command.upgrade(config, "head")
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20261227_0002"
    )
    _assert_migration_cannot_install_pgvector(isolated_ai_test_roles)
    _bootstrap_pgvector(isolated_ai_test_roles)
    _assert_pgvector_bootstrap(isolated_ai_test_roles)

    command.upgrade(config, "head")
    runtime_privilege_granter()
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20270102_0010"
    )
    _assert_runtime_role_is_restricted(
        isolated_ai_test_roles, include_policy_tables=True
    )
    _assert_policy_schema_and_privileges(isolated_ai_test_roles)
    _assert_pgvector_bootstrap(isolated_ai_test_roles)

    # A second upgrade at head must be a safe no-op before downgrade coverage.
    command.upgrade(config, "head")
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20270102_0010"
    )

    # Exercise the prior-revision-to-head upgrade on the same disposable database.
    command.downgrade(config, "20261227_0002")
    with psycopg.connect(isolated_ai_test_database) as connection:
        assert_ai_test_database(connection)
        revision_row = connection.execute(
            "SELECT version_num FROM ai.alembic_version"
        ).fetchone()
        assert revision_row == ("20261227_0002",)

    command.upgrade(config, "head")
    runtime_privilege_granter()
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20270102_0010"
    )
    _assert_runtime_role_is_restricted(
        isolated_ai_test_roles, include_policy_tables=True
    )
    _assert_policy_schema_and_privileges(isolated_ai_test_roles)
    _assert_pgvector_bootstrap(isolated_ai_test_roles)
    _exercise_policy_lifecycle(isolated_ai_test_roles)
    _exercise_admin_policy_lifecycle(isolated_ai_test_roles)
    _exercise_exhausted_expired_run_recovery(isolated_ai_test_roles)
    _exercise_embedding_and_retrieval(isolated_ai_test_roles)
    _exercise_locked_policy_evaluation(isolated_ai_test_roles)
    with pytest.raises(
        RuntimeError,
        match="Refusing to remove persisted policy explanation evidence",
    ):
        command.downgrade(config, "20261229_0003")
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20270102_0010"
    )
    _exercise_risk_schema(isolated_ai_test_roles)
    _exercise_risk_repository(isolated_ai_test_roles)
    _exercise_risk_rate_limits(isolated_ai_test_roles)


def _exercise_admin_policy_lifecycle(roles: Any) -> None:
    """Exercise upload through audited publication as the restricted runtime."""

    actor_id = uuid4()
    client_request_id = uuid4()
    source_text = "Synthetic travel policy requires a receipt."
    source = source_text.encode("utf-8")
    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        admin = PolicyAdminRepository(connection)
        response, replayed = admin.create_upload(
            actor_id,
            client_request_id,
            filename="travel-policy.txt",
            media_type="text/plain",
            original_bytes=source,
            upload_limit_per_hour=10,
        )
        assert not replayed
        replay, replayed = admin.create_upload(
            actor_id,
            client_request_id,
            filename="travel-policy.txt",
            media_type="text/plain",
            original_bytes=source,
            upload_limit_per_hour=10,
        )
        assert replayed and replay == response
        with pytest.raises(PolicyReplayConflict):
            admin.create_upload(
                actor_id,
                client_request_id,
                filename="travel-policy.txt",
                media_type="text/plain",
                original_bytes=b"changed source",
                upload_limit_per_hour=10,
            )

        version_id = UUID(str(response["versionId"]))
        process, process_replay = admin.begin_processing(
            actor_id, uuid4(), version_id=version_id, expected_version=1
        )
        assert not process_replay and process["status"] == "PROCESSING"
        ingestion = PolicyIngestionRepository(connection)
        parse_claim = ingestion.claim_parse(version_id, lease_seconds=60)
        assert parse_claim is not None
        task = parse_claim.parser_task()
        unit = ParsedUnit(
            kind="line",
            source_index=1,
            section_path="Travel",
            text=source_text,
            source_start=0,
            source_end=len(source_text),
        )
        chunk_run_id = ingestion.finish_parse_success(task, (unit,))
        chunk_claim = ingestion.claim_chunk(version_id, lease_seconds=60)
        assert chunk_claim is not None and chunk_claim[0] == chunk_run_id
        chunks = chunk_policy_units(
            ingestion.load_units(version_id),
            policy_version_id=version_id,
            source_sha256=parse_claim.source_sha256,
        )
        persisted = PolicyChunkRepository(connection).persist(
            ChunkRunContext(
                run_id=chunk_run_id,
                policy_version_id=version_id,
                source_sha256=parse_claim.source_sha256,
                fencing_token=chunk_claim[1],
            ),
            chunks,
        )
        assert persisted.chunks == chunks
        assert ingestion.finish_review_ready(version_id)

        categories, category_replay = admin.assign_categories(
            actor_id,
            uuid4(),
            version_id=version_id,
            expected_version=1,
            categories=(CategoryAssignment(category="Travel", authoritative=True),),
        )
        assert not category_replay
        assert cast(list[dict[str, object]], categories["categories"]) == [
            {"category": "Travel", "authoritative": True}
        ]
        review_token = admin.review_token(version_id)
        approved, review_replay = admin.review(
            actor_id,
            uuid4(),
            version_id=version_id,
            expected_version=1,
            source_sha256=parse_claim.source_sha256,
            review_token=review_token,
            decision="APPROVE",
            rationale="Synthetic source mapping inspected.",
        )
        assert not review_replay and approved["status"] == "REVIEW_REQUIRED"
        published, publish_replay = admin.publish(
            actor_id,
            uuid4(),
            version_id=version_id,
            expected_version=1,
            source_sha256=parse_claim.source_sha256,
            review_token=review_token,
            effective_from=datetime.now(UTC),
            effective_until=None,
        )
        assert not publish_replay and published["status"] == "PUBLISHED"
        status = admin.get_processing_status(version_id)
        assert status["status"] == "PUBLISHED"
        runs = cast(list[dict[str, object]], status["runs"])
        assert [run["status"] for run in runs] == [
            "SUCCEEDED",
            "SUCCEEDED",
        ]
        next_request_id = uuid4()
        next_version, next_replayed = admin.create_version(
            actor_id,
            next_request_id,
            document_id=UUID(str(response["documentId"])),
            expected_parent_version=1,
            filename="travel-policy-v2.txt",
            media_type="text/plain",
            original_bytes=b"Synthetic updated travel policy.",
            upload_limit_per_hour=10,
        )
        assert not next_replayed and next_version["version"] == 2
        next_replay, next_replayed = admin.create_version(
            actor_id,
            next_request_id,
            document_id=UUID(str(response["documentId"])),
            expected_parent_version=1,
            filename="travel-policy-v2.txt",
            media_type="text/plain",
            original_bytes=b"Synthetic updated travel policy.",
            upload_limit_per_hour=10,
        )
        assert next_replayed and next_replay == next_version
        archived, archive_replayed = admin.archive(
            actor_id,
            uuid4(),
            UUID(str(response["documentId"])),
        )
        assert not archive_replayed and archived["archived"] is True
        with pytest.raises(PolicyStateConflict, match="archived policy"):
            admin.create_version(
                actor_id,
                uuid4(),
                document_id=UUID(str(response["documentId"])),
                expected_parent_version=2,
                filename="travel-policy-v3.txt",
                media_type="text/plain",
                original_bytes=b"Synthetic archived policy cannot be versioned.",
                upload_limit_per_hour=10,
            )
        deletion, deletion_replayed = admin.request_deletion(
            actor_id,
            uuid4(),
            UUID(str(response["documentId"])),
        )
        assert not deletion_replayed and deletion["status"] == "REQUESTED"


def _exercise_embedding_and_retrieval(roles: Any) -> None:
    """Verify synthetic embedding, SQL scope filters, conflict, and citations."""

    actor_id = uuid4()
    category = f"task7-{uuid4().hex}"
    audience = "synthetic-task8"
    now = datetime.now(UTC)
    scenarios: list[tuple[str, str, str, datetime, datetime | None, bool]] = [
        (
            "travel-policy.txt",
            "Travel airfare receipt and reimbursement policy requires a receipt.",
            audience,
            now - timedelta(days=1),
            None,
            True,
        ),
        (
            "lodging-policy.txt",
            "Business travel lodging requires an approved nightly rate limit.",
            audience,
            now - timedelta(days=1),
            None,
            True,
        ),
        (
            "private-policy.txt",
            "Private treasury settlement requires dual custody and a vault record.",
            "synthetic-private-audience",
            now - timedelta(days=1),
            None,
            True,
        ),
        (
            "future-policy.txt",
            "Future lunar telemetry allocation requires a separate "
            "calibration reference.",
            audience,
            now + timedelta(days=1),
            None,
            True,
        ),
        (
            "not-yet-embedded.txt",
            "Unembedded lighthouse escrow process uses a special phrase.",
            "synthetic-unembedded-audience",
            now - timedelta(days=1),
            None,
            False,
        ),
        (
            "non-authoritative-policy.txt",
            "Employee wellness allowance requires a blue comet voucher.",
            audience,
            now - timedelta(days=1),
            None,
            True,
        ),
    ]
    published: list[tuple[UUID, UUID, UUID, str]] = []
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        for filename, source_text, policy_audience, starts_at, ends_at, _ in scenarios:
            document_id = uuid4()
            connection.execute(
                "INSERT INTO ai.policy_document (id, created_by) VALUES (%s, %s)",
                (document_id, actor_id),
            )
            version_id, chunk_id = _create_reviewable_policy_version(
                connection,
                document_id,
                None,
                1,
                actor_id,
                source_text,
                category=category,
                audience=policy_audience,
                display_filename=filename,
            )
            if filename == "non-authoritative-policy.txt":
                connection.execute(
                    "INSERT INTO ai.policy_category_assignment "
                    "(id, policy_version_id, category, authoritative, assigned_by) "
                    "VALUES (%s, %s, 'synthetic-non-authoritative-category', "
                    "false, %s)",
                    (uuid4(), version_id, actor_id),
                )
            connection.execute(
                "UPDATE ai.policy_document_version SET status = 'PUBLISHED', "
                "effective_from = %s, effective_until = %s, reviewed_by = %s, "
                "reviewed_at = clock_timestamp(), published_at = clock_timestamp() "
                "WHERE id = %s",
                (starts_at, ends_at, actor_id, version_id),
            )
            published.append((version_id, chunk_id, document_id, source_text))

    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        service = PolicyEmbeddingService(connection)
        for index, (version_id, _, _, _) in enumerate(published):
            if not scenarios[index][5]:
                continue
            first = service.process_version(version_id)
            assert first.status == "SUCCEEDED" and not first.replayed
            replay = service.process_version(version_id)
            assert replay.status == "SUCCEEDED" and replay.replayed
            assert replay.run_id == first.run_id and replay.embedded_count == 1

        repository = PolicyRetrievalRepository(connection)
        scope = RetrievalScope(
            category=category,
            allowed_audiences=(audience,),
            as_of=now,
        )
        exact = repository.retrieve(scenarios[0][1], scope)
        assert exact.status == RetrievalStatus.SUPPORTED
        assert exact.citations
        assert exact.citations[0].policy_version_id == published[0][0]
        assert exact.citations[0].chunk_id == published[0][1]
        assert exact.citations[0].document_name == scenarios[0][0]
        assert exact.citations[0].source_sha256
        assert exact.citations[0].chunk_sha256
        assert exact.citations[0].section_path == "Test / concurrent"
        # The endpoint uses a separate runtime connection, so make the synthetic
        # admin-created fixtures visible before exercising its read path.
        connection.commit()
        explanation_actor = uuid4()
        request_id = uuid4()

        class TestResolver:
            async def resolve_session(self, **_kwargs: str) -> SimpleNamespace:
                return SimpleNamespace(user_id=explanation_actor)

            async def resolve_policy_context(self, **kwargs: Any) -> SimpleNamespace:
                assert kwargs["request_id"] == request_id
                return SimpleNamespace(
                    request_id=request_id,
                    version=1,
                    status="PENDING",
                    submitted_at=now,
                    request_type="EXPENSE",
                    category=category,
                    reason=scenarios[0][1],
                    caller=SimpleNamespace(requester=True),
                    valid_until=datetime.now(UTC) + timedelta(seconds=20),
                )

        from app.main import create_app

        def explanation_connection() -> psycopg.Connection[Any]:
            runtime_connection = psycopg.connect(roles.runtime_url)
            assert_ai_test_database(runtime_connection)
            runtime_connection.commit()
            return runtime_connection

        app = create_app(
            Settings(provider="stub", policy_explanations_enabled=True),
            resolver=TestResolver(),
            connection_factory=explanation_connection,
        )

        async def request_explanation() -> dict[str, Any]:
            import httpx

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    f"/ai/v1/requests/{request_id}/policy-explanation",
                    headers={
                        "Cookie": "__Host-aegiscore=synthetic-session-token",
                        "Origin": "https://portfolio.example",
                        "X-CSRF-Token": "c" * 43,
                    },
                )
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            return cast(dict[str, Any], response.json())

        explanation = asyncio.run(request_explanation())
        assert explanation["status"] == "supported"
        assert explanation["advisory"] is True
        assert explanation["findings"][0]["text"] == exact.citations[0].text
        assert explanation["findings"][0]["citation"]["chunkId"] == str(
            exact.citations[0].chunk_id
        )
        assert "amount" not in str(explanation).lower()
        explanation_run_id = UUID(explanation["runId"])
        evidence = connection.execute(
            "SELECT run_id, explanation_run_id, policy_version_id, chunk_id, "
            "chunk_sha256, retrieved_at FROM ai.policy_answer_evidence "
            "WHERE explanation_run_id = %s",
            (explanation_run_id,),
        ).fetchone()
        assert evidence is not None
        assert evidence[0] is None
        assert evidence[1] == explanation_run_id
        assert evidence[2] == exact.citations[0].policy_version_id
        assert evidence[3] == exact.citations[0].chunk_id
        assert evidence[4].hex() == exact.citations[0].chunk_sha256
        assert evidence[5].tzinfo is not None
        explanation_run = connection.execute(
            "SELECT actor_id, result_status FROM ai.policy_explanation_run "
            "WHERE id = %s",
            (explanation_run_id,),
        ).fetchone()
        assert explanation_run == (explanation_actor, "supported")
        run_columns = {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'ai' AND table_name = 'policy_explanation_run'"
            ).fetchall()
        }
        assert run_columns == {"id", "actor_id", "result_status", "created_at"}

        private_result = repository.retrieve(scenarios[2][1], scope)
        assert private_result.status == RetrievalStatus.INSUFFICIENT_EVIDENCE
        future_result = repository.retrieve(scenarios[3][1], scope)
        assert future_result.status == RetrievalStatus.INSUFFICIENT_EVIDENCE
        unembedded_result = repository.retrieve(
            scenarios[4][1],
            RetrievalScope(
                category=category,
                allowed_audiences=("synthetic-unembedded-audience",),
                as_of=now,
            ),
        )
        assert unembedded_result.status == RetrievalStatus.INSUFFICIENT_EVIDENCE
        historical_result = repository.retrieve(
            scenarios[0][1],
            RetrievalScope(
                category=category,
                allowed_audiences=(audience,),
                as_of=now - timedelta(days=2),
            ),
        )
        assert historical_result.status == RetrievalStatus.INSUFFICIENT_EVIDENCE
        non_authoritative_result = repository.retrieve(
            scenarios[5][1],
            RetrievalScope(
                category="synthetic-non-authoritative-category",
                allowed_audiences=(audience,),
                as_of=now,
            ),
        )
        assert non_authoritative_result.status == RetrievalStatus.INSUFFICIENT_EVIDENCE

        embedding_repository = PolicyEmbeddingRepository(connection)
        first_claim = embedding_repository.claim_version(
            published[4][0], lease_seconds=5
        )
        assert first_claim is not None
        assert (
            embedding_repository.claim_version(published[4][0], lease_seconds=5) is None
        )
        sleep(5.1)
        recovered_claim = embedding_repository.claim_version(
            published[4][0], lease_seconds=30
        )
        assert recovered_claim is not None
        assert recovered_claim.run_id == first_claim.run_id
        assert recovered_claim.fencing_token == first_claim.fencing_token + 1
        vectors = SyntheticEmbeddingProvider().embed(
            tuple(chunk.text for chunk in first_claim.chunks)
        )
        with pytest.raises(StaleEmbeddingRun):
            embedding_repository.complete(first_claim, vectors)
        recovered = embedding_repository.complete(recovered_claim, vectors)
        assert recovered.embedded_count == 1 and not recovered.replayed
        recovered_result = repository.retrieve(
            scenarios[4][1],
            RetrievalScope(
                category=category,
                allowed_audiences=("synthetic-unembedded-audience",),
                as_of=now,
            ),
        )
        assert recovered_result.status == RetrievalStatus.SUPPORTED
        assert recovered_result.citations[0].policy_version_id == published[4][0]

        unpublished_document = uuid4()
        connection.execute(
            "INSERT INTO ai.policy_document (id, created_by) VALUES (%s, %s)",
            (unpublished_document, actor_id),
        )
        unpublished_version, _ = _create_reviewable_policy_version(
            connection,
            unpublished_document,
            None,
            1,
            actor_id,
            "Synthetic unpublished policy must not be embedded.",
            category=category,
            audience=audience,
        )
        with pytest.raises(EmbeddingStateConflict, match="only a published"):
            service.process_version(unpublished_version)

        private_conflict_id = uuid4()
        connection.execute(
            """
            INSERT INTO ai.policy_category_conflict (
                id, category, policy_version_a_id, evidence_chunk_a_id,
                policy_version_b_id, evidence_chunk_b_id, effective_from, status,
                created_by
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'UNRESOLVED', %s)
            """,
            (
                private_conflict_id,
                category,
                published[0][0],
                published[0][1],
                published[2][0],
                published[2][1],
                now - timedelta(days=1),
                actor_id,
            ),
        )
        private_conflict_result = repository.retrieve(scenarios[0][1], scope)
        assert private_conflict_result.status == RetrievalStatus.SUPPORTED
        assert private_conflict_result.conflict_ids == ()
        assert all(
            item.policy_version_id != published[2][0]
            for item in private_conflict_result.citations
        )

        conflict_id = uuid4()
        connection.execute(
            """
            INSERT INTO ai.policy_category_conflict (
                id, category, policy_version_a_id, evidence_chunk_a_id,
                policy_version_b_id, evidence_chunk_b_id, effective_from, status,
                created_by
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'UNRESOLVED', %s)
            """,
            (
                conflict_id,
                category,
                published[0][0],
                published[0][1],
                published[1][0],
                published[1][1],
                now - timedelta(days=1),
                actor_id,
            ),
        )
        conflict_result = repository.retrieve(scenarios[0][1], scope)
        assert conflict_result.status == RetrievalStatus.CONFLICTING_SOURCES
        assert conflict_result.conflict_ids == (conflict_id,)
        assert {item.chunk_id for item in conflict_result.citations} == {
            published[0][1],
            published[1][1],
        }

        connection.execute(
            "UPDATE ai.policy_document_version SET status = 'WITHDRAWN', "
            "withdrawn_at = clock_timestamp() WHERE id = %s",
            (published[0][0],),
        )
        after_withdrawal = repository.retrieve(scenarios[0][1], scope)
        assert after_withdrawal.status != RetrievalStatus.CONFLICTING_SOURCES
        assert all(
            item.policy_version_id != published[0][0]
            for item in after_withdrawal.citations
        )


def _exercise_locked_policy_evaluation(roles: Any) -> None:
    """Run the locked synthetic retrieval corpus through the SQL repository."""

    fixture_path = (
        Path(__file__).parents[1] / "fixtures" / "policy-v1" / "locked-evaluation.json"
    )
    dataset = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert dataset["dataset_version"] == "phase3-policy-retrieval-v1"
    assert dataset["split"] == "locked-evaluation"
    actor_id = uuid4()
    documents: dict[str, dict[str, Any]] = {}
    versions: dict[str, tuple[UUID, UUID, str]] = {}

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        for document in dataset["documents"]:
            document_key = document["document_key"]
            if document_key not in documents:
                document_id = uuid4()
                connection.execute(
                    "INSERT INTO ai.policy_document (id, created_by) VALUES (%s, %s)",
                    (document_id, actor_id),
                )
                documents[document_key] = {"id": document_id, "previous": None}
            current = documents[document_key]
            version_id, chunk_id = _create_reviewable_policy_version(
                connection,
                current["id"],
                current["previous"],
                document["version"],
                actor_id,
                document["text"],
                category=document["category"],
                audience=document["audience"],
                display_filename=document["filename"],
            )
            starts_at = datetime.fromisoformat(
                document["effective_from"].replace("Z", "+00:00")
            )
            ends_at = (
                None
                if document["effective_until"] is None
                else datetime.fromisoformat(
                    document["effective_until"].replace("Z", "+00:00")
                )
            )
            connection.execute(
                "UPDATE ai.policy_document_version SET status = 'PUBLISHED', "
                "effective_from = %s, effective_until = %s, reviewed_by = %s, "
                "reviewed_at = clock_timestamp(), published_at = clock_timestamp() "
                "WHERE id = %s",
                (starts_at, ends_at, actor_id, version_id),
            )
            current["previous"] = version_id
            versions[document["key"]] = (version_id, chunk_id, document["text"])

    latencies_seconds: list[float] = []
    expected_retrievals = 0
    correct_retrievals = 0
    retrieved_citations = 0
    supported_cases = 0
    unauthorized_citations = 0
    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        embedding_service = PolicyEmbeddingService(connection)
        for version_id, _, _ in versions.values():
            embedded = embedding_service.process_version(version_id)
            assert embedded.status == "SUCCEEDED"

        repository = PolicyRetrievalRepository(connection)
        for case in dataset["cases"]:
            expected_keys = set(case["expected_document_keys"])
            scope = RetrievalScope(
                category=case["category"],
                allowed_audiences=tuple(case["audiences"]),
                as_of=datetime.fromisoformat(case["as_of"].replace("Z", "+00:00")),
            )
            started = perf_counter()
            result = repository.retrieve(case["query"], scope)
            latencies_seconds.append(perf_counter() - started)
            assert result.status.value == case["expected_status"], case["id"]
            actual_keys = {
                key
                for key, (version_id, _, _) in versions.items()
                if any(
                    citation.policy_version_id == version_id
                    for citation in result.citations
                )
            }
            assert actual_keys == expected_keys, case["id"]
            if expected_keys:
                supported_cases += 1
                expected_retrievals += len(expected_keys)
                correct_retrievals += len(actual_keys & expected_keys)
            retrieved_citations += len(result.citations)
            if case["expected_status"] == "insufficient_evidence":
                unauthorized_citations += len(result.citations)
            for citation in result.citations:
                matched = next(
                    content
                    for version_id, _, content in versions.values()
                    if version_id == citation.policy_version_id
                )
                assert citation.text == matched
                assert (
                    citation.chunk_sha256
                    == hashlib.sha256(citation.text.encode()).hexdigest()
                )
                assert citation.authoritative

    precision_at_5 = correct_retrievals / retrieved_citations
    recall_at_5 = correct_retrievals / expected_retrievals
    ordered_latencies = sorted(latencies_seconds)
    latency_p95_ms = (
        ordered_latencies[math.ceil(0.95 * len(ordered_latencies)) - 1] * 1000
    )
    assert precision_at_5 >= 0.98
    assert recall_at_5 >= 0.95
    assert unauthorized_citations == 0
    print(
        "policy-eval phase3-policy-retrieval-v1/locked-evaluation "
        f"cases={len(dataset['cases'])} supported={supported_cases} "
        f"precision@5={precision_at_5:.1%} recall@5={recall_at_5:.1%} "
        f"unauthorized={unauthorized_citations} latency_p95_ms={latency_p95_ms:.2f}"
    )


def _exercise_exhausted_expired_run_recovery(roles: Any) -> None:
    """The final expired lease becomes terminal without changing its fence."""

    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        admin = PolicyAdminRepository(connection)
        uploaded, _ = admin.create_upload(
            uuid4(),
            uuid4(),
            filename="retry-policy.txt",
            media_type="text/plain",
            original_bytes=b"Synthetic retry policy.",
            upload_limit_per_hour=10,
        )
        version_id = UUID(str(uploaded["versionId"]))
        process, _ = admin.begin_processing(
            uuid4(), uuid4(), version_id=version_id, expected_version=1
        )
        assert process["status"] == "PROCESSING"
        ingestion = PolicyIngestionRepository(connection)
        run_id: UUID | None = None
        for expected_attempt in (1, 2, 3):
            claim = ingestion.claim_parse(version_id, lease_seconds=1)
            assert claim is not None and claim.attempt == expected_attempt
            run_id = claim.run_id
            sleep(1.05)
        assert ingestion.claim_parse(version_id, lease_seconds=1) is None
        run = connection.execute(
            "SELECT status, attempt, safe_failure_code, fencing_token "
            "FROM ai.policy_processing_run WHERE id = %s",
            (run_id,),
        ).fetchone()
        version = connection.execute(
            "SELECT status FROM ai.policy_document_version WHERE id = %s",
            (version_id,),
        ).fetchone()
        assert run == ("FAILED", 3, "RETRY_EXHAUSTED", 3)
        assert version == ("PROCESSING_FAILED",)


def _bootstrap_pgvector(roles: Any) -> None:
    """Perform the separately guarded CI DBA bootstrap after baseline upgrade."""

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        connection.execute("CREATE EXTENSION vector WITH SCHEMA ai")
        connection.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA ai "
                "REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
            ).format(sql.Identifier(roles.migration_role))
        )
        connection.execute(
            """
            DO $$
            DECLARE extension_function record;
            BEGIN
                FOR extension_function IN
                    SELECT p.oid::regprocedure AS signature
                    FROM pg_catalog.pg_proc AS p
                    JOIN pg_catalog.pg_depend AS d
                      ON d.classid = 'pg_catalog.pg_proc'::regclass
                     AND d.objid = p.oid
                     AND d.refclassid = 'pg_catalog.pg_extension'::regclass
                    JOIN pg_catalog.pg_extension AS e ON e.oid = d.refobjid
                    WHERE e.extname = 'vector' AND d.deptype = 'e'
                LOOP
                    EXECUTE format(
                        'REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC',
                        extension_function.signature
                    );
                END LOOP;
            END $$
            """
        )
        connection.execute(
            sql.SQL(
                "GRANT EXECUTE ON FUNCTION ai.cosine_distance(ai.vector, ai.vector) "
                "TO {}"
            ).format(sql.Identifier(roles.runtime_role))
        )
        connection.execute(
            sql.SQL(
                "GRANT EXECUTE ON FUNCTION ai.vector(ai.vector, integer, boolean) TO {}"
            ).format(sql.Identifier(roles.runtime_role))
        )


def _assert_pgvector_bootstrap(roles: Any) -> None:
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        extension = connection.execute(
            """
            SELECT e.extversion, n.nspname, pg_catalog.pg_get_userbyid(e.extowner)
            FROM pg_catalog.pg_extension AS e
            JOIN pg_catalog.pg_namespace AS n ON n.oid = e.extnamespace
            WHERE e.extname = 'vector'
            """
        ).fetchone()
        assert extension is not None
        assert extension[:2] == ("1.0.0", "ai")
        assert extension[2] not in {roles.migration_role, roles.runtime_role}
        function_acl = connection.execute(
            """
            SELECT
                has_function_privilege(
                    %s, 'ai.cosine_distance(ai.vector, ai.vector)', 'EXECUTE'
                ),
                has_function_privilege(
                    %s, 'ai.l2_distance(ai.vector, ai.vector)', 'EXECUTE'
                ),
                has_function_privilege(
                    %s, 'ai.vector(ai.vector, integer, boolean)', 'EXECUTE'
                ),
                EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_proc AS p,
                         LATERAL pg_catalog.aclexplode(
                            COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))
                         ) AS acl
                    WHERE p.oid =
                        'ai.cosine_distance(ai.vector, ai.vector)'::regprocedure
                      AND acl.grantee = 0
                      AND acl.privilege_type = 'EXECUTE'
                ),
                EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_proc AS p,
                         LATERAL pg_catalog.aclexplode(
                            COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))
                         ) AS acl
                    WHERE p.oid =
                        'ai.vector(ai.vector, integer, boolean)'::regprocedure
                      AND acl.grantee = 0
                      AND acl.privilege_type = 'EXECUTE'
                )
            """,
            (roles.runtime_role, roles.runtime_role, roles.runtime_role),
        ).fetchone()
        assert function_acl == (True, False, True, False, False)

    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        distance = connection.execute(
            "SELECT ai.cosine_distance('[1,0]'::ai.vector, '[1,0]'::ai.vector)"
        ).fetchone()
        assert distance is not None and distance[0] == 0
    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        connection.commit()
        connection.autocommit = True
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "SELECT ai.l2_distance('[1,0]'::ai.vector, '[0,1]'::ai.vector)"
            )

    for statement in (
        "ALTER EXTENSION vector UPDATE TO '1.0.1'",
        "DROP EXTENSION vector",
    ):
        with psycopg.connect(roles.migration_url) as connection:
            assert_ai_test_database(connection)
            connection.commit()
            connection.autocommit = True
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(statement)


def _assert_migration_cannot_install_pgvector(roles: Any) -> None:
    """Prove only the separate DBA bootstrap can install pgvector."""

    with psycopg.connect(roles.migration_url) as connection:
        assert_ai_test_database(connection)
        connection.commit()
        connection.autocommit = True
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("CREATE EXTENSION vector WITH SCHEMA ai")


def _assert_policy_schema_and_privileges(roles: Any) -> None:
    policy_tables = (
        "policy_document",
        "policy_document_version",
        "policy_category_assignment",
        "policy_category_conflict",
        "policy_processing_run",
        "policy_chunk",
        "policy_chunk_embedding",
        "policy_answer_evidence",
        "policy_explanation_run",
        "policy_admin_event",
        "policy_extracted_unit",
    )
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'ai'"
            ).fetchall()
        }
        assert set(policy_tables).issubset(tables)
        source_mapping_columns = {
            row[0]
            for row in connection.execute(
                """
                SELECT a.attname
                FROM pg_catalog.pg_attribute AS a
                JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = 'ai' AND c.relname = 'policy_chunk'
                    AND a.attnum > 0 AND NOT a.attisdropped
                    AND a.attname IN (
                        'source_unit_kind', 'source_unit_start', 'source_unit_end'
                    )
                """
            ).fetchall()
        }
        assert source_mapping_columns == {
            "source_unit_kind",
            "source_unit_start",
            "source_unit_end",
        }
        profile = connection.execute(
            "SELECT profile_key, dimensions, distance_metric, synthetic "
            "FROM ai.embedding_profile"
        ).fetchall()
        assert profile == [("synthetic-v1", 8, "cosine", True)]
        vector_type = connection.execute(
            """
            SELECT pg_catalog.format_type(a.atttypid, a.atttypmod)
            FROM pg_catalog.pg_attribute AS a
            JOIN pg_catalog.pg_class AS c ON c.oid = a.attrelid
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = 'ai' AND c.relname = 'policy_chunk_embedding'
                AND a.attname = 'embedding' AND NOT a.attisdropped
            """
        ).fetchone()
        assert vector_type == ("ai.vector(8)",)
        public_policy_tables = connection.execute(
            "SELECT count(*) FROM pg_catalog.pg_tables "
            "WHERE schemaname = 'public' AND tablename LIKE 'policy_%'"
        ).fetchone()
        assert public_policy_tables == (0,)

    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        checks = connection.execute(
            """
            SELECT has_schema_privilege(%s, 'ai', 'USAGE'),
                has_schema_privilege(%s, 'ai', 'CREATE'),
                has_schema_privilege(%s, 'public', 'CREATE'),
                has_table_privilege(%s, 'ai.embedding_profile', 'SELECT'),
                has_table_privilege(%s, 'ai.embedding_profile', 'INSERT'),
                has_table_privilege(%s, 'ai.policy_document', 'UPDATE'),
                has_table_privilege(%s, 'ai.policy_document_version', 'UPDATE'),
                has_column_privilege(
                    %s, 'ai.policy_document_version', 'status', 'UPDATE'
                ),
                has_column_privilege(
                    %s, 'ai.policy_document_version', 'original_bytes', 'UPDATE'
                ),
                has_column_privilege(
                    %s, 'ai.policy_processing_run', 'fencing_token', 'UPDATE'
                ),
                has_column_privilege(
                    %s, 'ai.policy_processing_run', 'source_sha256', 'UPDATE'
                ),
                has_table_privilege(%s, 'ai.policy_admin_event', 'UPDATE'),
                has_table_privilege(%s, 'ai.policy_admin_event', 'DELETE'),
                has_table_privilege(%s, 'ai.policy_admin_event', 'TRUNCATE'),
                has_table_privilege(%s, 'ai.alembic_version', 'SELECT'),
                has_function_privilege(
                    %s, 'ai.guard_policy_version_update()', 'EXECUTE'
                )
            """,
            (roles.runtime_role,) * 16,
        ).fetchone()
        assert checks == (
            True,  # ai schema usage
            False,  # no ai schema create
            False,  # no public schema create
            True,  # embedding profile select
            False,  # embedding profile insert
            False,  # no policy document update
            False,  # no table-wide policy version update
            True,  # status column update only
            False,  # source bytes immutable
            True,  # processing lease fence update
            False,  # processing source digest immutable
            False,  # business audit update
            False,  # business audit delete
            False,  # business audit truncate
            False,  # migration version table hidden
            False,  # guard function not executable
        )
        for table in policy_tables:
            assert connection.execute(
                "SELECT has_table_privilege(%s, %s, 'SELECT'), "
                "has_table_privilege(%s, %s, 'INSERT')",
                (roles.runtime_role, f"ai.{table}", roles.runtime_role, f"ai.{table}"),
            ).fetchone() == (True, True)

    for statement in (
        "UPDATE ai.policy_admin_event SET action = action",
        "DELETE FROM ai.policy_admin_event",
        "TRUNCATE ai.policy_admin_event",
        "CREATE TABLE ai.policy_forbidden_runtime_object (id integer)",
    ):
        with psycopg.connect(roles.runtime_url) as connection:
            assert_ai_test_database(connection)
            connection.commit()
            connection.autocommit = True
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(statement)


def _create_running_processing_run(
    connection: psycopg.Connection[Any],
    version_id: Any,
    stage: str,
    source_digest: bytes,
    tool_version: str,
    *,
    lease: str = "5 minutes",
) -> Any:
    run_id = uuid4()
    connection.execute(
        """
        INSERT INTO ai.policy_processing_run (
            id, policy_version_id, stage, idempotency_key, source_sha256,
            tool_version
        ) VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            run_id,
            version_id,
            stage,
            f"{stage.lower()}-test-{uuid4()}",
            source_digest,
            tool_version,
        ),
    )
    connection.execute(
        """
        UPDATE ai.policy_processing_run
        SET status = 'RUNNING', attempt = 1, fencing_token = 1,
            started_at = clock_timestamp(),
            lease_expires_at = clock_timestamp() + (%s)::interval
        WHERE id = %s
        """,
        (lease, run_id),
    )
    return run_id


def _complete_processing_run(
    connection: psycopg.Connection[Any], run_id: Any, fencing_token: int
) -> None:
    connection.execute(
        """
        UPDATE ai.policy_processing_run
        SET status = 'SUCCEEDED', lease_expires_at = NULL,
            completed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s AND fencing_token = %s
        """,
        (run_id, fencing_token),
    )


def _create_succeeded_processing_run(
    connection: psycopg.Connection[Any],
    version_id: Any,
    stage: str,
    source_digest: bytes,
    tool_version: str,
) -> Any:
    run_id = _create_running_processing_run(
        connection, version_id, stage, source_digest, tool_version
    )
    _complete_processing_run(connection, run_id, 1)
    return run_id


def _create_reviewable_policy_version(
    connection: psycopg.Connection[Any],
    document_id: Any,
    parent_version_id: Any,
    version_number: int,
    actor_id: Any,
    source_text: str,
    *,
    category: str = "synthetic-test-category",
    audience: str = "synthetic-test-only",
    display_filename: str | None = None,
) -> tuple[Any, Any]:
    source_bytes = source_text.encode()
    source_digest = hashlib.sha256(source_bytes).digest()
    version_id = uuid4()
    chunk_id = uuid4()
    connection.execute(
        """
        INSERT INTO ai.policy_document_version (
            id, document_id, version, parent_version_id, original_bytes,
            display_filename, media_type, source_sha256, uploaded_by, audience,
            parser_version, chunker_version
        ) VALUES (%s, %s, %s, %s, %s, %s, 'text/plain', %s, %s,
            %s, 'test-parser-v1', 'test-chunker-v1')
        """,
        (
            version_id,
            document_id,
            version_number,
            parent_version_id,
            source_bytes,
            display_filename or f"policy-{version_number}.txt",
            source_digest,
            actor_id,
            audience,
        ),
    )
    connection.execute(
        "INSERT INTO ai.policy_category_assignment "
        "(id, policy_version_id, category, authoritative, assigned_by) "
        "VALUES (%s, %s, %s, true, %s)",
        (uuid4(), version_id, category, actor_id),
    )
    connection.execute(
        "UPDATE ai.policy_document_version SET status = 'PROCESSING' WHERE id = %s",
        (version_id,),
    )
    _create_succeeded_processing_run(
        connection, version_id, "PARSE", source_digest, "test-parser-v1"
    )
    chunk_run_id = _create_running_processing_run(
        connection, version_id, "CHUNK", source_digest, "test-chunker-v1"
    )
    connection.execute(
        """
        INSERT INTO ai.policy_chunk (
            id, policy_version_id, processing_run_id, fencing_token,
            source_sha256, ordinal, source_unit_kind, source_unit_start,
            source_unit_end, section_path, page_start, page_end,
            source_start, source_end, chunk_text, chunk_sha256, chunker_version
        ) VALUES (%s, %s, %s, 1, %s, 1, 'line', 1, 1, 'Test / concurrent',
            NULL, NULL, 0, %s, %s, %s, 'test-chunker-v1')
        """,
        (
            chunk_id,
            version_id,
            chunk_run_id,
            source_digest,
            len(source_text),
            source_text,
            hashlib.sha256(source_text.encode()).digest(),
        ),
    )
    _complete_processing_run(connection, chunk_run_id, 1)
    connection.execute(
        "UPDATE ai.policy_document_version SET status = 'REVIEW_REQUIRED' "
        "WHERE id = %s",
        (version_id,),
    )
    return version_id, chunk_id


def _publish_policy_version_concurrently(
    roles: Any, barrier: Barrier, version_id: Any, actor_id: Any, starts_at: Any
) -> str:
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        barrier.wait(timeout=10)
        try:
            with connection.transaction():
                cursor = connection.execute(
                    """
                    UPDATE ai.policy_document_version
                    SET status = 'PUBLISHED', effective_from = %s,
                        reviewed_by = %s, reviewed_at = clock_timestamp(),
                        published_at = clock_timestamp()
                    WHERE id = %s
                    """,
                    (starts_at, actor_id, version_id),
                )
                return "published" if cursor.rowcount == 1 else "missing"
        except psycopg.errors.RaiseException as error:
            if "published policy intervals may not overlap" in str(error):
                return "overlap"
            raise


def _exercise_policy_lifecycle(roles: Any) -> None:
    document_id = uuid4()
    version_a = uuid4()
    version_b = uuid4()
    actor_id = uuid4()
    chunk_a = uuid4()
    chunk_b = uuid4()
    source_a = b"Synthetic policy version A: evidence and lifecycle test."
    source_b = b"Synthetic policy version B: evidence and lifecycle test."
    digest_a = hashlib.sha256(source_a).digest()
    digest_b = hashlib.sha256(source_b).digest()
    text_a = "Synthetic policy version A: evidence and lifecycle test."
    text_b = "Synthetic policy version B: evidence and lifecycle test."

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        connection.execute(
            "INSERT INTO ai.policy_document (id, created_by) VALUES (%s, %s)",
            (document_id, actor_id),
        )
        connection.execute(
            """
            INSERT INTO ai.policy_document_version (
                id, document_id, version, original_bytes, display_filename,
                media_type, source_sha256, uploaded_by, audience,
                parser_version, chunker_version
            ) VALUES (%s, %s, 1, %s, 'policy-a.txt', 'text/plain', %s, %s,
                'synthetic-test-only', 'test-parser-v1', 'test-chunker-v1')
            """,
            (version_a, document_id, source_a, digest_a, actor_id),
        )

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            "UPDATE ai.policy_document_version SET status = 'PUBLISHED' WHERE id = %s",
            (version_a,),
        )

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        connection.execute(
            "INSERT INTO ai.policy_category_assignment "
            "(id, policy_version_id, category, authoritative, assigned_by) "
            "VALUES (%s, %s, 'synthetic-test-category', true, %s)",
            (uuid4(), version_a, actor_id),
        )
        connection.execute(
            "UPDATE ai.policy_document_version SET status = 'PROCESSING' WHERE id = %s",
            (version_a,),
        )
        _create_succeeded_processing_run(
            connection,
            version_a,
            "PARSE",
            digest_a,
            "test-parser-v1",
        )
        chunk_run_a = _create_running_processing_run(
            connection,
            version_a,
            "CHUNK",
            digest_a,
            "test-chunker-v1",
        )
        mismatched_chunker_run = _create_running_processing_run(
            connection,
            version_a,
            "CHUNK",
            digest_a,
            "test-chunker-v2",
        )
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            """
            INSERT INTO ai.policy_chunk (
                id, policy_version_id, processing_run_id, fencing_token,
                source_sha256, ordinal, source_unit_kind, source_unit_start,
                source_unit_end, section_path, page_start, page_end,
                source_start, source_end, chunk_text, chunk_sha256, chunker_version
            ) VALUES (%s, %s, %s, 1, %s, 2, 'line', 1, 1,
                'Test / A invalid tool', NULL, NULL, 0, %s, %s, %s,
                'test-chunker-v2')
            """,
            (
                uuid4(),
                version_a,
                mismatched_chunker_run,
                digest_a,
                len(text_a),
                text_a,
                hashlib.sha256(text_a.encode()).digest(),
            ),
            match="chunk source, stage, or worker fence is invalid",
        )
        connection.execute(
            """
            INSERT INTO ai.policy_chunk (
                id, policy_version_id, processing_run_id, fencing_token,
                source_sha256, ordinal, source_unit_kind, source_unit_start,
                source_unit_end, section_path, page_start, page_end,
                source_start, source_end, chunk_text, chunk_sha256, chunker_version
            ) VALUES (%s, %s, %s, 1, %s, 1, 'line', 1, 1, 'Test / A',
                NULL, NULL, 0, %s, %s, %s, 'test-chunker-v1')
            """,
            (
                chunk_a,
                version_a,
                chunk_run_a,
                digest_a,
                len(text_a),
                text_a,
                hashlib.sha256(text_a.encode()).digest(),
            ),
        )
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            "UPDATE ai.policy_document_version SET status = 'REVIEW_REQUIRED' "
            "WHERE id = %s",
            (version_a,),
            match="policy review requires successful parse and chunk runs",
        )
        _complete_processing_run(connection, chunk_run_a, 1)
        connection.execute(
            "UPDATE ai.policy_document_version SET status = 'REVIEW_REQUIRED' "
            "WHERE id = %s",
            (version_a,),
        )
        starts_at_row = connection.execute(
            "SELECT clock_timestamp() - interval '1 day'"
        ).fetchone()
        assert starts_at_row is not None
        starts_at = starts_at_row[0]
        connection.execute(
            """
            UPDATE ai.policy_document_version
            SET status = 'PUBLISHED', effective_from = %s, reviewed_by = %s,
                reviewed_at = clock_timestamp(), published_at = clock_timestamp()
            WHERE id = %s
            """,
            (starts_at, actor_id, version_a),
        )
        connection.execute(
            """
            INSERT INTO ai.policy_document_version (
                id, document_id, version, parent_version_id, original_bytes,
                display_filename, media_type, source_sha256, uploaded_by,
                audience, parser_version, chunker_version
            ) VALUES (%s, %s, 2, %s, %s, 'policy-b.txt', 'text/plain', %s,
                %s, 'synthetic-test-only', 'test-parser-v1', 'test-chunker-v1')
            """,
            (version_b, document_id, version_a, source_b, digest_b, actor_id),
        )
        connection.execute(
            "INSERT INTO ai.policy_category_assignment "
            "(id, policy_version_id, category, authoritative, assigned_by) "
            "VALUES (%s, %s, 'synthetic-test-category', true, %s)",
            (uuid4(), version_b, actor_id),
        )
        connection.execute(
            "UPDATE ai.policy_document_version SET status = 'PROCESSING' WHERE id = %s",
            (version_b,),
        )
        _create_succeeded_processing_run(
            connection,
            version_b,
            "PARSE",
            digest_b,
            "test-parser-v1",
        )
        chunk_run_b = _create_running_processing_run(
            connection,
            version_b,
            "CHUNK",
            digest_b,
            "test-chunker-v1",
            lease="300 milliseconds",
        )
    sleep(0.4)
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            "UPDATE ai.policy_processing_run SET status = 'SUCCEEDED', "
            "lease_expires_at = NULL, completed_at = clock_timestamp() "
            "WHERE id = %s AND fencing_token = 1",
            (chunk_run_b,),
            match="expired policy processing lease cannot complete",
        )
        connection.execute(
            "UPDATE ai.policy_processing_run SET attempt = 2, fencing_token = 2, "
            "lease_expires_at = clock_timestamp() + interval '5 minutes', "
            "updated_at = clock_timestamp() WHERE id = %s AND fencing_token = 1",
            (chunk_run_b,),
        )
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            """
            INSERT INTO ai.policy_chunk (
                id, policy_version_id, processing_run_id, fencing_token,
                source_sha256, ordinal, source_unit_kind, source_unit_start,
                source_unit_end, section_path, page_start, page_end,
                source_start, source_end, chunk_text, chunk_sha256, chunker_version
            ) VALUES (%s, %s, %s, 1, %s, 1, 'line', 1, 1, 'Test / B stale',
                NULL, NULL, 0, %s, %s, %s, 'test-chunker-v1')
            """,
            (
                uuid4(),
                version_b,
                chunk_run_b,
                digest_b,
                len(text_b),
                text_b,
                hashlib.sha256(text_b.encode()).digest(),
            ),
            match="chunk source, stage, or worker fence is invalid",
        )
        connection.execute(
            """
            INSERT INTO ai.policy_chunk (
                id, policy_version_id, processing_run_id, fencing_token,
                source_sha256, ordinal, source_unit_kind, source_unit_start,
                source_unit_end, section_path, page_start, page_end,
                source_start, source_end, chunk_text, chunk_sha256, chunker_version
            ) VALUES (%s, %s, %s, 2, %s, 1, 'line', 1, 1, 'Test / B',
                NULL, NULL, 0, %s, %s, %s, 'test-chunker-v1')
            """,
            (
                chunk_b,
                version_b,
                chunk_run_b,
                digest_b,
                len(text_b),
                text_b,
                hashlib.sha256(text_b.encode()).digest(),
            ),
        )
        _complete_processing_run(connection, chunk_run_b, 2)
        connection.execute(
            "UPDATE ai.policy_document_version SET status = 'REVIEW_REQUIRED' "
            "WHERE id = %s",
            (version_b,),
        )
        boundary_row = connection.execute(
            "SELECT clock_timestamp() + interval '1 hour'"
        ).fetchone()
        assert boundary_row is not None
        boundary = boundary_row[0]
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            """
            UPDATE ai.policy_document_version
            SET status = 'PUBLISHED', effective_from = %s, reviewed_by = %s,
                reviewed_at = clock_timestamp(), published_at = clock_timestamp()
            WHERE id = %s
            """,
            (boundary, actor_id, version_b),
            match="intervals may not overlap",
        )

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        connection.execute(
            "UPDATE ai.policy_document_version SET effective_until = %s WHERE id = %s",
            (boundary, version_a),
        )

    version_c: Any
    version_d: Any
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        version_c, _ = _create_reviewable_policy_version(
            connection,
            document_id,
            version_a,
            3,
            actor_id,
            "Synthetic concurrent policy version C.",
        )
        version_d, _ = _create_reviewable_policy_version(
            connection,
            document_id,
            version_a,
            4,
            actor_id,
            "Synthetic concurrent policy version D.",
        )

    publish_barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda candidate: _publish_policy_version_concurrently(
                    roles, publish_barrier, candidate, actor_id, boundary
                ),
                (version_c, version_d),
            )
        )
    assert sorted(results) == ["overlap", "published"]
    published_racer = (version_c, version_d)[results.index("published")]

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        connection.execute(
            "UPDATE ai.policy_document_version SET status = 'WITHDRAWN', "
            "withdrawn_at = clock_timestamp() WHERE id = %s",
            (published_racer,),
        )
        connection.execute(
            """
            UPDATE ai.policy_document_version
            SET status = 'PUBLISHED', effective_from = %s, reviewed_by = %s,
                reviewed_at = clock_timestamp(), published_at = clock_timestamp()
            WHERE id = %s
            """,
            (boundary, actor_id, version_b),
        )
        connection.execute(
            "UPDATE ai.policy_document_version SET status = 'WITHDRAWN', "
            "withdrawn_at = clock_timestamp() WHERE id = %s",
            (version_b,),
        )

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        conflict_id = uuid4()
        connection.execute(
            """
            INSERT INTO ai.policy_category_conflict (
                id, category, policy_version_a_id, evidence_chunk_a_id,
                policy_version_b_id, evidence_chunk_b_id, effective_from,
                status, created_by
            ) VALUES (%s, 'synthetic-test-category', %s, %s, %s, %s, %s,
                'UNRESOLVED', %s)
            """,
            (conflict_id, version_a, chunk_a, version_b, chunk_b, starts_at, actor_id),
        )
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            """
            INSERT INTO ai.policy_category_conflict (
                id, category, policy_version_a_id, evidence_chunk_a_id,
                policy_version_b_id, evidence_chunk_b_id, effective_from,
                status, resolves_conflict_id, resolution_rationale, created_by
            ) VALUES (%s, 'synthetic-test-category', %s, %s, %s, %s, %s,
                'RESOLUTION', %s, 'Mismatched synthetic evidence.', %s)
            """,
            (
                uuid4(),
                version_a,
                chunk_b,
                version_b,
                chunk_b,
                starts_at,
                conflict_id,
                actor_id,
            ),
            match="conflict resolution does not match an open record",
        )
        connection.execute(
            """
            INSERT INTO ai.policy_category_conflict (
                id, category, policy_version_a_id, evidence_chunk_a_id,
                policy_version_b_id, evidence_chunk_b_id, effective_from,
                status, resolves_conflict_id, resolution_rationale, created_by
            ) VALUES (%s, 'synthetic-test-category', %s, %s, %s, %s, %s,
                'RESOLUTION', %s, 'Synthetic test resolution.', %s)
            """,
            (
                uuid4(),
                version_a,
                chunk_a,
                version_b,
                chunk_b,
                starts_at,
                conflict_id,
                actor_id,
            ),
        )

        run_id = uuid4()
        run_key = f"policy-test-{uuid4()}"
        connection.execute(
            """
            INSERT INTO ai.policy_processing_run (
                id, policy_version_id, stage, idempotency_key, source_sha256,
                tool_version
            ) VALUES (%s, %s, 'PARSE', %s, %s, 'idempotency-test-parser-v1')
            """,
            (run_id, version_a, run_key, digest_a),
        )
        _expect_statement_error(
            connection,
            psycopg.errors.UniqueViolation,
            """
            INSERT INTO ai.policy_processing_run (
                id, policy_version_id, stage, idempotency_key, source_sha256,
                tool_version
            ) VALUES (%s, %s, 'PARSE', %s, %s, 'idempotency-test-parser-v1')
            """,
            (uuid4(), version_a, f"policy-test-{uuid4()}", digest_a),
        )

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            "UPDATE ai.policy_processing_run SET status = 'SUCCEEDED', "
            "completed_at = clock_timestamp() WHERE id = %s",
            (run_id,),
            match="invalid policy processing status transition",
        )

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        profile_row = connection.execute(
            "SELECT id FROM ai.embedding_profile WHERE profile_key = 'synthetic-v1'"
        ).fetchone()
        assert profile_row is not None
        profile_id = profile_row[0]
        embed_run_id = uuid4()
        connection.execute(
            """
            INSERT INTO ai.policy_processing_run (
                id, policy_version_id, stage, idempotency_key, source_sha256,
                tool_version, embedding_profile_id
            ) VALUES (%s, %s, 'EMBED', %s, %s, 'synthetic-v1', %s)
            """,
            (embed_run_id, version_a, f"embed-test-{uuid4()}", digest_a, profile_id),
        )
        connection.execute(
            "UPDATE ai.policy_processing_run SET status = 'RUNNING', attempt = 1, "
            "fencing_token = 1, started_at = clock_timestamp(), "
            "lease_expires_at = clock_timestamp() + interval '5 minutes' "
            "WHERE id = %s",
            (embed_run_id,),
        )

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        _expect_statement_error(
            connection,
            psycopg.errors.DataException,
            """
            INSERT INTO ai.policy_chunk_embedding (
                id, policy_version_id, chunk_id, profile_id,
                processing_run_id, fencing_token, source_sha256,
                chunk_sha256, embedding
            ) VALUES (%s, %s, %s, %s, %s, 1, %s, %s, '[1,2]'::ai.vector)
            """,
            (
                uuid4(),
                version_a,
                chunk_a,
                profile_id,
                embed_run_id,
                digest_a,
                hashlib.sha256(text_a.encode()).digest(),
            ),
        )
        connection.execute(
            """
            INSERT INTO ai.policy_chunk_embedding (
                id, policy_version_id, chunk_id, profile_id,
                processing_run_id, fencing_token, source_sha256,
                chunk_sha256, embedding
            ) VALUES (%s, %s, %s, %s, %s, 1, %s, %s,
                '[0,1,2,3,4,5,6,7]'::ai.vector)
            """,
            (
                uuid4(),
                version_a,
                chunk_a,
                profile_id,
                embed_run_id,
                digest_a,
                hashlib.sha256(text_a.encode()).digest(),
            ),
        )
        connection.execute(
            "UPDATE ai.policy_processing_run SET status = 'SUCCEEDED', "
            "lease_expires_at = NULL, completed_at = clock_timestamp() "
            "WHERE id = %s AND fencing_token = 1",
            (embed_run_id,),
        )

        event_id = uuid4()
        connection.execute(
            "INSERT INTO ai.policy_admin_event "
            "(id, actor_id, action, document_id, policy_version_id, source_sha256) "
            "VALUES (%s, %s, 'PUBLISH', %s, %s, %s)",
            (event_id, actor_id, document_id, version_a, digest_a),
        )
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            "UPDATE ai.policy_admin_event SET action = 'WITHDRAW' WHERE id = %s",
            (event_id,),
            match="append-only",
        )
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            "DELETE FROM ai.policy_admin_event WHERE id = %s",
            (event_id,),
            match="append-only",
        )
        _expect_statement_error(
            connection,
            psycopg.errors.RaiseException,
            "UPDATE ai.policy_chunk SET chunk_text = 'changed' WHERE id = %s",
            (chunk_a,),
            match="append-only",
        )

    with pytest.raises(
        RuntimeError,
        match="Refusing to remove exact chunk source mapping while policy chunks exist",
    ):
        with psycopg.connect(roles.migration_url) as connection:
            assert_ai_test_database(connection)
            connection.commit()
            config = _alembic_config()
            command.downgrade(config, "20261227_0002")


def _expect_statement_error(
    connection: psycopg.Connection[Any],
    error_type: type[Exception],
    statement: str,
    parameters: tuple[Any, ...],
    *,
    match: str | None = None,
) -> None:
    with pytest.raises(error_type, match=match):
        with connection.transaction():
            connection.execute(statement, parameters)


def _assert_ai_schema_and_revision(
    database_url: str, expected_public_tables: set[str], expected_revision: str
) -> None:
    with psycopg.connect(database_url) as connection:
        assert_ai_test_database(connection)
        ai_schema_row = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'ai')"
        ).fetchone()
        assert ai_schema_row is not None
        assert ai_schema_row[0]
        ai_version_row = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'ai' AND table_name = 'alembic_version')"
        ).fetchone()
        assert ai_version_row is not None
        assert ai_version_row[0]
        public_tables_after = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert public_tables_after == expected_public_tables
        revision_row = connection.execute(
            "SELECT version_num FROM ai.alembic_version"
        ).fetchone()
        assert revision_row is not None
        assert revision_row[0] == expected_revision
        ai_tables = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'ai'"
            ).fetchall()
        }
        assert {
            "conversation",
            "message",
            "draft_version",
            "ai_run",
            "client_request_replay",
            "submission_attempt",
            "alembic_version",
        }.issubset(ai_tables)
        if expected_revision == "20270102_0010":
            assert {"risk_analysis_run", "risk_finding", "risk_evidence"}.issubset(
                ai_tables
            )
            indexes = {
                row[0]
                for row in connection.execute(
                    "SELECT indexname FROM pg_catalog.pg_indexes "
                    "WHERE schemaname = 'ai'"
                ).fetchall()
            }
            assert {
                "risk_analysis_global_hour_idx",
                "risk_analysis_user_hour_idx",
                "risk_analysis_concurrency_idx",
            }.issubset(indexes)


def _exercise_risk_schema(roles: Any) -> None:
    """Verify risk rows persist in ai and remain replay-safe/append-only."""

    execution_id = uuid4()
    request_id = uuid4()
    requester_id = uuid4()
    actor_id = uuid4()
    finding_id = uuid4()
    observed_at = datetime.now(UTC)
    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        connection.commit()
        connection.autocommit = True
        connection.execute(
            """
            INSERT INTO ai.risk_analysis_run (
                id, request_id, requester_id, requested_by, request_version,
                ruleset_version, input_sha256, status, risk_level, score,
                evidence_status, completed_at
            ) VALUES (%s, %s, %s, %s, 1, 'risk-rules-v1', %s, 'SUCCEEDED',
                'LOW', 0, 'complete', %s)
            """,
            (
                execution_id,
                request_id,
                requester_id,
                actor_id,
                "a" * 64,
                observed_at,
            ),
        )
        connection.execute(
            """
            INSERT INTO ai.risk_finding (
                id, execution_id, finding_code, rule_version, risk_level,
                reason, observed_at
            ) VALUES (%s, %s, 'request.context.valid', 'risk-rules-v1',
                'LOW', 'Request context was validated.', %s)
            """,
            (finding_id, execution_id, observed_at),
        )
        connection.execute(
            """
            INSERT INTO ai.risk_evidence (
                id, finding_id, evidence_kind, source_reference, observed_at,
                safe_value
            ) VALUES (%s, %s, 'REQUEST_FIELD', 'status', %s, 'PENDING')
            """,
            (uuid4(), finding_id, observed_at),
        )
        assert connection.execute(
            "SELECT status, risk_level, score FROM ai.risk_analysis_run WHERE id = %s",
            (execution_id,),
        ).fetchone() == ("SUCCEEDED", "LOW", 0)
        with pytest.raises(psycopg.errors.UniqueViolation):
            with connection.transaction():
                connection.execute(
                    """
                    INSERT INTO ai.risk_analysis_run (
                        id, request_id, requester_id, requested_by, request_version,
                        ruleset_version, input_sha256, status
                    ) VALUES (%s, %s, %s, %s, 1, 'risk-rules-v1', %s, 'RUNNING')
                    """,
                    (uuid4(), request_id, requester_id, actor_id, "a" * 64),
                )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "UPDATE ai.risk_finding SET reason = 'changed' WHERE id = %s",
                (finding_id,),
            )
            connection.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "DELETE FROM ai.risk_evidence WHERE finding_id = %s",
                (finding_id,),
            )
            connection.rollback()
        privileges = connection.execute(
            """
            SELECT has_table_privilege(%s, 'ai.risk_analysis_run', 'SELECT'),
                has_table_privilege(%s, 'ai.risk_analysis_run', 'INSERT'),
                has_column_privilege(%s, 'ai.risk_analysis_run', 'status', 'UPDATE'),
                has_column_privilege(
                    %s, 'ai.risk_analysis_run', 'request_id', 'UPDATE'
                ),
                has_table_privilege(%s, 'ai.risk_finding', 'UPDATE'),
                has_table_privilege(%s, 'ai.risk_finding', 'DELETE'),
                has_table_privilege(%s, 'ai.risk_evidence', 'TRUNCATE')
            """,
            (roles.runtime_role,) * 7,
        ).fetchone()
        assert privileges == (True, True, True, False, False, False, False)

        retry_request_id = uuid4()
        retry_hash = "b" * 64
        for _attempt in range(2):
            connection.execute(
                """
                INSERT INTO ai.risk_analysis_run (
                    id, request_id, requester_id, requested_by, request_version,
                    ruleset_version, input_sha256, status, safe_failure_code,
                    completed_at
                ) VALUES (%s, %s, %s, %s, 1, 'risk-rules-v1', %s, 'FAILED',
                    'temporary_provider_failure', %s)
                """,
                (
                    uuid4(),
                    retry_request_id,
                    requester_id,
                    actor_id,
                    retry_hash,
                    observed_at,
                ),
            )
        retry_execution_id = uuid4()
        connection.execute(
            """
            INSERT INTO ai.risk_analysis_run (
                id, request_id, requester_id, requested_by, request_version,
                ruleset_version, input_sha256, status
            ) VALUES (%s, %s, %s, %s, 1, 'risk-rules-v1', %s, 'RUNNING')
            """,
            (retry_execution_id, retry_request_id, requester_id, actor_id, retry_hash),
        )
        connection.execute(
            """
            UPDATE ai.risk_analysis_run SET status = 'SUCCEEDED', risk_level = 'LOW',
                score = 10, evidence_status = 'partial', completed_at = %s
            WHERE id = %s
            """,
            (observed_at, retry_execution_id),
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            with connection.transaction():
                connection.execute(
                    """
                    INSERT INTO ai.risk_analysis_run (
                        id, request_id, requester_id, requested_by, request_version,
                        ruleset_version, input_sha256, status
                    ) VALUES (%s, %s, %s, %s, 1, 'risk-rules-v1', %s, 'RUNNING')
                    """,
                    (uuid4(), retry_request_id, requester_id, actor_id, retry_hash),
                )

    with pytest.raises(
        RuntimeError,
        match="Refusing to remove retry support while risk execution attempts",
    ):
        command.downgrade(_alembic_config(), "20270102_0008")
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        assert connection.execute(
            "SELECT version_num FROM ai.alembic_version"
        ).fetchone() == ("20270102_0010",)


def _exercise_risk_repository(roles: Any) -> None:
    """Verify stable input identity, replay, evidence persistence and retry."""

    now = datetime.now(UTC)
    request_id = uuid4()
    requester_id = uuid4()
    actor_id = uuid4()
    context = ResolvedRiskContext(
        request=RiskRequestContext(
            requestId=request_id,
            requesterId=requester_id,
            requestVersion=2,
            status="PENDING",
            type="EXPENSE",
            category="Travel",
            reason="Synthetic workshop travel",
            amount="450.00",
            submittedAt=now,
            validUntil=now + timedelta(seconds=20),
        ),
        history=HistoricalAggregate(
            lookbackDays=365,
            sampleCount=4,
            comparableAmountCount=4,
            sameAmountCount=1,
            exactReasonMatchCount=0,
            sampleTruncated=False,
            medianAmount="100.00",
            maximumAmount="300.00",
            windowStart=now - timedelta(days=365),
            windowEnd=now,
        ),
    )
    citation = EvidenceCitation(
        policy_document_id=uuid4(),
        document_name="synthetic-travel-policy.txt",
        policy_version_id=uuid4(),
        policy_version=1,
        source_sha256="a" * 64,
        chunk_id=uuid4(),
        chunk_sha256="b" * 64,
        section_path="Travel/Expenses",
        page_start=1,
        page_end=1,
        source_start=0,
        source_end=70,
        authoritative=True,
        text=(
            "AegisCore-Risk-Rule/1; type=EXPENSE; amount-max=125.00; "
            "amount-unit=request-payload-unit"
        ),
    )
    policy = RetrievalResult(RetrievalStatus.SUPPORTED, (citation,))
    policy_evidence = RiskEvidence(
        kind=RiskEvidenceKind.POLICY_CHUNK,
        reference=f"policy-chunk:{citation.chunk_id}",
        observedAt=now,
        value=citation.text,
        policyDocumentId=citation.policy_document_id,
        policyVersionId=citation.policy_version_id,
        policyVersion=citation.policy_version,
        sourceSha256=citation.source_sha256,
        chunkId=citation.chunk_id,
        chunkSha256=citation.chunk_sha256,
        section=citation.section_path,
        pageStart=citation.page_start,
        pageEnd=citation.page_end,
    )
    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        repository = RiskAnalysisRepository(connection)
        claim = repository.begin_or_replay(context, policy, requested_by=actor_id)
        assert claim.replay is None
        with pytest.raises(RiskExecutionInProgress):
            repository.begin_or_replay(context, policy, requested_by=actor_id)
        finding = RiskFinding(
            code="policy.amount.explicit_limit_exceeded",
            ruleVersion="risk-rules-v1",
            level=RiskLevel.MEDIUM,
            reason="The synthetic request exceeds one exact policy citation.",
            evidence=(policy_evidence,),
            executionId=claim.execution_id,
            observedAt=now,
        )
        response = build_risk_response(
            execution_id=claim.execution_id,
            request_id=request_id,
            request_version=2,
            findings=(finding,),
            evidence_status="complete",
        )
        completed = repository.complete(response, now=now)
        assert completed == response
        refreshed_context = ResolvedRiskContext(
            request=context.request.model_copy(
                update={"valid_until": now + timedelta(seconds=25)}
            ),
            history=context.history,
        )
        replay = repository.begin_or_replay(
            refreshed_context, policy, requested_by=uuid4()
        )
        assert replay.execution_id == claim.execution_id
        assert replay.input_sha256 == claim.input_sha256
        assert replay.replay == response

        changed_context = ResolvedRiskContext(
            request=context.request.model_copy(update={"amount": "451.00"}),
            history=context.history,
        )
        failed_claim = repository.begin_or_replay(
            changed_context, policy, requested_by=actor_id
        )
        assert failed_claim.replay is None
        with pytest.raises(ValueError, match="failure code"):
            repository.fail(failed_claim.execution_id, "raw provider message")
        assert repository.fail(failed_claim.execution_id, "provider.timeout")
        retry_claim = repository.begin_or_replay(
            changed_context, policy, requested_by=actor_id
        )
        assert retry_claim.replay is None
        assert retry_claim.execution_id != failed_claim.execution_id
        persisted = repository.complete(
            build_risk_response(
                execution_id=retry_claim.execution_id,
                request_id=request_id,
                request_version=2,
                findings=(),
                evidence_status="partial",
            ),
            now=now,
        )
        assert persisted.execution_id == retry_claim.execution_id
        assert (
            repository.begin_or_replay(
                changed_context, policy, requested_by=actor_id
            ).replay
            == persisted
        )


def _exercise_risk_rate_limits(roles: Any) -> None:
    """Verify hourly, global and active-run admission limits in PostgreSQL."""

    now = datetime.now(UTC)
    policy = RetrievalResult(RetrievalStatus.INSUFFICIENT_EVIDENCE, ())

    def context(request_id: UUID, amount: str = "100.00") -> ResolvedRiskContext:
        return ResolvedRiskContext(
            request=RiskRequestContext(
                requestId=request_id,
                requesterId=uuid4(),
                requestVersion=1,
                status="PENDING",
                type="EXPENSE",
                category="Travel",
                reason="Synthetic rate limit fixture",
                amount=amount,
                submittedAt=now,
                validUntil=now + timedelta(seconds=20),
            ),
            history=HistoricalAggregate(
                lookbackDays=365,
                sampleCount=0,
                comparableAmountCount=0,
                sameAmountCount=0,
                exactReasonMatchCount=0,
                sampleTruncated=False,
                medianAmount=None,
                maximumAmount=None,
                windowStart=now - timedelta(days=365),
                windowEnd=now,
            ),
        )

    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        repository = RiskAnalysisRepository(connection)

        user = uuid4()
        first = context(uuid4())
        first_claim = repository.begin_or_replay(
            first,
            policy,
            requested_by=user,
            user_hourly_limit=1,
            global_hourly_limit=1000,
            max_concurrent_per_user=10,
        )
        first_response = build_risk_response(
            execution_id=first_claim.execution_id,
            request_id=first.request.request_id,
            request_version=first.request.request_version,
            findings=(),
            evidence_status="insufficient",
        )
        repository.complete(first_response, now=now)
        assert repository.check_rate_limit(
            user,
            request_id=first.request.request_id,
            request_version=first.request.request_version,
            user_hourly_limit=1,
            global_hourly_limit=1000,
            max_concurrent_per_user=10,
        )
        assert (
            repository.begin_or_replay(
                first,
                policy,
                requested_by=user,
                user_hourly_limit=1,
                global_hourly_limit=1000,
                max_concurrent_per_user=10,
            ).replay
            == first_response
        )
        changed = context(first.request.request_id, "101.00")
        with pytest.raises(RiskRateLimited, match="user risk analysis limit"):
            repository.begin_or_replay(
                changed,
                policy,
                requested_by=user,
                user_hourly_limit=1,
                global_hourly_limit=1000,
                max_concurrent_per_user=10,
            )

        global_count_row = connection.execute(
            "SELECT count(*) FROM ai.risk_analysis_run "
            "WHERE created_at >= clock_timestamp() - interval '1 hour'"
        ).fetchone()
        assert global_count_row is not None
        global_count = global_count_row[0]
        # The count query starts an implicit transaction because this fixture
        # connection is not in autocommit mode. Commit it before subsequent
        # repository calls and, especially, before independent workers start.
        connection.commit()
        global_limit = int(global_count) + 1
        repository.begin_or_replay(
            context(uuid4()),
            policy,
            requested_by=uuid4(),
            user_hourly_limit=10,
            global_hourly_limit=global_limit,
            max_concurrent_per_user=10,
        )
        with pytest.raises(RiskRateLimited, match="global risk analysis limit"):
            repository.begin_or_replay(
                context(uuid4()),
                policy,
                requested_by=uuid4(),
                user_hourly_limit=10,
                global_hourly_limit=global_limit,
                max_concurrent_per_user=10,
            )

        concurrent_user = uuid4()
        active = context(uuid4())
        repository.begin_or_replay(
            active,
            policy,
            requested_by=concurrent_user,
            user_hourly_limit=10,
            global_hourly_limit=1000,
            max_concurrent_per_user=2,
        )
        with pytest.raises(RiskRateLimited, match="concurrent risk analysis limit"):
            repository.check_rate_limit(
                concurrent_user,
                request_id=uuid4(),
                request_version=1,
                user_hourly_limit=10,
                global_hourly_limit=1000,
                max_concurrent_per_user=1,
            )

        raced_user = uuid4()
        gate = Barrier(2)
        connection.commit()

        def claim_concurrently(request_id: UUID) -> str:
            with psycopg.connect(
                roles.runtime_url, connect_timeout=5
            ) as concurrent_connection:
                assert_ai_test_database(concurrent_connection)
                concurrent_connection.execute("SET lock_timeout = '5s'")
                concurrent_connection.execute("SET statement_timeout = '15s'")
                concurrent_connection.commit()
                concurrent_repository = RiskAnalysisRepository(concurrent_connection)
                try:
                    gate.wait(timeout=10)
                except BrokenBarrierError as error:
                    raise AssertionError(
                        "both admission workers did not reach the race barrier"
                    ) from error
                try:
                    concurrent_repository.begin_or_replay(
                        context(request_id),
                        policy,
                        requested_by=raced_user,
                        user_hourly_limit=1,
                        global_hourly_limit=1000,
                        max_concurrent_per_user=2,
                    )
                except RiskRateLimited:
                    return "limited"
                return "admitted"

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(claim_concurrently, request_id)
                for request_id in (uuid4(), uuid4())
            ]
            try:
                outcomes = [future.result(timeout=20) for future in futures]
            except TimeoutError as error:
                raise AssertionError(
                    "atomic rate-limit admission exceeded its 20-second test bound"
                ) from error
        assert sorted(outcomes) == ["admitted", "limited"]


def _assert_runtime_role_is_restricted(
    roles: Any, *, include_policy_tables: bool = False
) -> None:
    assert roles.migration_role != roles.runtime_role
    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        assert connection.info.user == roles.runtime_role
        checks = connection.execute(
            """
            SELECT has_database_privilege(%s, current_database(), 'CREATE'),
                has_schema_privilege(%s, 'public', 'CREATE'),
                has_schema_privilege(%s, 'ai', 'CREATE'),
                has_schema_privilege(%s, 'ai', 'USAGE'),
                has_table_privilege(%s, 'ai.alembic_version', 'SELECT'),
                has_table_privilege(%s, 'ai.conversation', 'SELECT'),
                has_table_privilege(%s, 'ai.conversation', 'DELETE'),
                has_table_privilege(%s, 'ai.conversation', 'TRUNCATE'),
                has_table_privilege(%s, 'public.ai_migration_scope_sentinel', 'SELECT')
            """,
            (roles.runtime_role,) * 9,
        ).fetchone()
        assert checks == (False, False, False, True, False, True, False, False, False)
        accessed_tables = {
            row[0]
            for row in connection.execute(
                """
                SELECT c.relname
                FROM pg_catalog.pg_class AS c
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = 'ai' AND c.relkind = 'r' AND (
                    has_table_privilege(%s, c.oid, 'SELECT')
                    OR has_table_privilege(%s, c.oid, 'INSERT')
                    OR has_table_privilege(%s, c.oid, 'UPDATE')
                )
                """,
                (roles.runtime_role,) * 3,
            ).fetchall()
        }
        expected_accessed_tables = {
            "conversation",
            "message",
            "draft_version",
            "ai_run",
            "client_request_replay",
            "submission_attempt",
        }
        if include_policy_tables:
            expected_accessed_tables.update(
                {
                    "policy_document",
                    "policy_document_version",
                    "policy_category_assignment",
                    "policy_category_conflict",
                    "policy_processing_run",
                    "policy_chunk",
                    "policy_chunk_embedding",
                    "policy_answer_evidence",
                    "policy_explanation_run",
                    "policy_admin_event",
                    "embedding_profile",
                    "policy_extracted_unit",
                    "risk_analysis_run",
                    "risk_finding",
                    "risk_evidence",
                }
            )
        assert accessed_tables == expected_accessed_tables
        allowed_update_columns = {
            "ai.conversation": {
                "status",
                "updated_at",
                "idle_expires_at",
                "row_version",
            },
            "ai.draft_version": {"status"},
            "ai.ai_run": {
                "status",
                "fencing_token",
                "lease_expires_at",
                "started_at",
                "completed_at",
                "safe_failure_code",
                "updated_at",
            },
            "ai.client_request_replay": {"status", "response", "expires_at"},
            "ai.submission_attempt": {"status", "express_response", "updated_at"},
        }
        columns_by_table = {
            "ai.conversation": {"owner_id", "status", "updated_at", "row_version"},
            "ai.draft_version": {"fields", "status"},
            "ai.ai_run": {"provider_version", "status", "fencing_token"},
            "ai.client_request_replay": {"request_fingerprint", "status"},
            "ai.submission_attempt": {"exact_payload", "status"},
        }
        if include_policy_tables:
            allowed_update_columns["ai.risk_analysis_run"] = {
                "status",
                "risk_level",
                "score",
                "evidence_status",
                "safe_failure_code",
                "completed_at",
            }
            columns_by_table["ai.risk_analysis_run"] = {
                "request_id",
                "input_sha256",
                "status",
            }
        for table, columns in columns_by_table.items():
            for column in columns:
                actual = connection.execute(
                    "SELECT has_column_privilege(%s, %s, %s, 'UPDATE')",
                    (roles.runtime_role, table, column),
                ).fetchone()
                assert actual == (column in allowed_update_columns[table],)
        role_options = connection.execute(
            """
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolinherit
            FROM pg_catalog.pg_roles WHERE rolname = %s
            """,
            (roles.runtime_role,),
        ).fetchone()
        assert role_options == (False, False, False, False, False)
        assert connection.execute("SHOW search_path").fetchone() == ("pg_catalog, ai",)


def _assert_migration_role_is_schema_scoped(roles: Any) -> None:
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        checks = connection.execute(
            """
            SELECT has_database_privilege(%s, current_database(), 'CREATE'),
                has_schema_privilege(%s, 'ai', 'CREATE'),
                has_schema_privilege(%s, 'public', 'CREATE'),
                has_table_privilege(%s, 'public.ai_migration_scope_sentinel', 'SELECT')
            """,
            (roles.migration_role,) * 4,
        ).fetchone()
        assert checks == (False, True, False, False)
        role_options = connection.execute(
            """
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolinherit
            FROM pg_catalog.pg_roles WHERE rolname = %s
            """,
            (roles.migration_role,),
        ).fetchone()
        assert role_options == (False, False, False, False, False)


def _assert_migration_cannot_mutate_outside_ai(roles: Any) -> None:
    with psycopg.connect(roles.migration_url) as connection:
        assert_ai_test_database(connection)
        connection.commit()
        connection.autocommit = True
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("CREATE SCHEMA ai_forbidden_migration_scope")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "CREATE TABLE public.ai_forbidden_migration_table (id integer)"
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "ALTER TABLE public.ai_migration_scope_sentinel "
                "ADD COLUMN forbidden integer"
            )
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        sentinel = connection.execute(
            "SELECT marker FROM public.ai_migration_scope_sentinel WHERE id = 1"
        ).fetchone()
        columns = connection.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public'
                AND table_name = 'ai_migration_scope_sentinel'
            ORDER BY ordinal_position
            """
        ).fetchall()
        assert sentinel == ("preserve",)
        assert columns == [("id",), ("marker",)]
