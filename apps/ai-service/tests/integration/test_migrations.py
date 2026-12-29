from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import sleep
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from alembic.config import Config
from psycopg import sql

from alembic import command
from app.db.identity import assert_ai_test_database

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
        isolated_ai_test_database, public_tables_before, "20261229_0004"
    )
    _assert_runtime_role_is_restricted(
        isolated_ai_test_roles, include_policy_tables=True
    )
    _assert_policy_schema_and_privileges(isolated_ai_test_roles)
    _assert_pgvector_bootstrap(isolated_ai_test_roles)

    # A second upgrade at head must be a safe no-op before downgrade coverage.
    command.upgrade(config, "head")
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20261229_0004"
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
        isolated_ai_test_database, public_tables_before, "20261229_0004"
    )
    _assert_runtime_role_is_restricted(
        isolated_ai_test_roles, include_policy_tables=True
    )
    _assert_policy_schema_and_privileges(isolated_ai_test_roles)
    _assert_pgvector_bootstrap(isolated_ai_test_roles)
    _exercise_policy_lifecycle(isolated_ai_test_roles)
    with pytest.raises(
        RuntimeError,
        match="Refusing to remove exact chunk source mapping while policy chunks exist",
    ):
        command.downgrade(config, "20261229_0003")
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20261229_0004"
    )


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
                )
            """,
            (roles.runtime_role, roles.runtime_role),
        ).fetchone()
        assert function_acl == (True, False, False)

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
        "policy_admin_event",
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
            (roles.runtime_role,) * 15,
        ).fetchone()
        assert checks == (
            True,
            False,
            False,
            True,
            False,
            False,
            True,
            False,
            True,
            False,
            False,
            False,
            False,
            False,
            False,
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
            'synthetic-test-only', 'test-parser-v1', 'test-chunker-v1')
        """,
        (
            version_id,
            document_id,
            version_number,
            parent_version_id,
            source_bytes,
            f"policy-{version_number}.txt",
            source_digest,
            actor_id,
        ),
    )
    connection.execute(
        "INSERT INTO ai.policy_category_assignment "
        "(id, policy_version_id, category, authoritative, assigned_by) "
        "VALUES (%s, %s, 'synthetic-test-category', true, %s)",
        (uuid4(), version_id, actor_id),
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
                    "policy_admin_event",
                    "embedding_profile",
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
