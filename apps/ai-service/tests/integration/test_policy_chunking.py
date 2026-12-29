from __future__ import annotations

import hashlib
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from app.db.identity import assert_ai_test_database
from app.policies.chunking import CHUNKER_VERSION, PolicyChunk, chunk_policy_units
from app.policies.parser import ParsedUnit
from app.policies.repository import (
    ChunkRunContext,
    PolicyChunkRepository,
    StaleChunkRun,
)

pytestmark = pytest.mark.integration


def _start_chunk_run(
    connection: psycopg.Connection[Any], source: bytes
) -> tuple[ChunkRunContext, tuple[PolicyChunk, ...]]:
    source_hash = hashlib.sha256(source).hexdigest()
    document_id = uuid4()
    version_id = uuid4()
    run_id = uuid4()
    actor_id = uuid4()
    decoded = source.decode("utf-8")
    units: list[ParsedUnit] = []
    offset = 0
    for line_number, line in enumerate(decoded.splitlines(keepends=True), start=1):
        text = line.rstrip("\r\n")
        if text.strip():
            units.append(
                ParsedUnit(
                    kind="line",
                    source_index=line_number,
                    section_path="",
                    text=text,
                    source_start=offset,
                    source_end=offset + len(text),
                )
            )
        offset += len(line)

    with connection.transaction():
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
            ) VALUES (
                %s, %s, 1, %s, 'synthetic-policy.txt', 'text/plain', %s, %s,
                'synthetic-test-only', 'policy-parser-v1', %s
            )
            """,
            (
                version_id,
                document_id,
                source,
                bytes.fromhex(source_hash),
                actor_id,
                CHUNKER_VERSION,
            ),
        )
        connection.execute(
            """
            INSERT INTO ai.policy_processing_run (
                id, policy_version_id, stage, idempotency_key, source_sha256,
                tool_version
            ) VALUES (%s, %s, 'CHUNK', %s, %s, %s)
            """,
            (
                run_id,
                version_id,
                f"chunk-run-{run_id}",
                bytes.fromhex(source_hash),
                CHUNKER_VERSION,
            ),
        )
        connection.execute(
            """
            UPDATE ai.policy_processing_run
            SET status = 'RUNNING', attempt = 1, fencing_token = 1,
                lease_expires_at = clock_timestamp() + interval '5 minutes',
                started_at = clock_timestamp(), updated_at = clock_timestamp()
            WHERE id = %s
            """,
            (run_id,),
        )

    context = ChunkRunContext(
        run_id=run_id,
        policy_version_id=version_id,
        source_sha256=source_hash,
        fencing_token=1,
    )
    chunks = chunk_policy_units(
        units, policy_version_id=version_id, source_sha256=source_hash
    )
    return context, chunks


def test_persisted_chunks_keep_exact_source_and_replay_safely(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    assert_ai_test_database(ai_runtime_connection)
    source = (
        b"Travel Policy\nRequests require a business purpose.\n"
        b"Receipts are required for meals.\n"
    )
    context, chunks = _start_chunk_run(ai_runtime_connection, source)
    repository = PolicyChunkRepository(ai_runtime_connection)

    first = repository.persist(context, chunks)
    replay = repository.persist(context, chunks)
    loaded = repository.load_chunks_for_admin_review(context.policy_version_id)

    assert not first.replayed
    assert replay.replayed
    assert first.chunks == replay.chunks == loaded == chunks
    assert [chunk.ordinal for chunk in loaded] == list(range(1, len(loaded) + 1))
    assert all(
        hashlib.sha256(chunk.text.encode("utf-8")).hexdigest() == chunk.chunk_sha256
        for chunk in loaded
    )
    status = ai_runtime_connection.execute(
        "SELECT status FROM ai.policy_processing_run WHERE id = %s", (context.run_id,)
    ).fetchone()
    assert status == ("SUCCEEDED",)


def test_stale_chunk_fence_writes_no_partial_rows(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    assert_ai_test_database(ai_runtime_connection)
    context, chunks = _start_chunk_run(ai_runtime_connection, b"One synthetic line.\n")
    stale = ChunkRunContext(
        run_id=context.run_id,
        policy_version_id=context.policy_version_id,
        source_sha256=context.source_sha256,
        fencing_token=context.fencing_token + 1,
    )
    repository = PolicyChunkRepository(ai_runtime_connection)

    with pytest.raises(StaleChunkRun, match="fence is stale"):
        repository.persist(stale, chunks)

    count = ai_runtime_connection.execute(
        "SELECT count(*) FROM ai.policy_chunk WHERE policy_version_id = %s",
        (context.policy_version_id,),
    ).fetchone()
    status = ai_runtime_connection.execute(
        "SELECT status FROM ai.policy_processing_run WHERE id = %s", (context.run_id,)
    ).fetchone()
    assert count == (0,)
    assert status == ("RUNNING",)
