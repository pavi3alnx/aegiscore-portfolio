"""Bounded parser and deterministic chunk orchestration for policy drafts."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

from psycopg import Connection

from app.policies.chunking import chunk_policy_units
from app.policies.ingestion_repository import (
    IngestionStateConflict,
    PolicyIngestionRepository,
)
from app.policies.parser import ParserTask
from app.policies.repository import ChunkRunContext, PolicyChunkRepository
from app.policies.spool import ParserSpool, ParserSpoolBusy


class PolicyIngestionService:
    """Resume parse and chunk work without crossing a database lease fence."""

    def __init__(
        self,
        connection_factory: Callable[[], Connection[Any]],
        spool: ParserSpool,
        *,
        parse_lease_seconds: int,
        wait_seconds: int,
    ) -> None:
        self._connection_factory = connection_factory
        self._spool = spool
        self._parse_lease_seconds = parse_lease_seconds
        self._wait_seconds = wait_seconds
        self._spool_lock = threading.Lock()

    def process_version(self, version_id: UUID) -> None:
        """Try to advance a version; another active spool owner is left alone."""

        if not self._spool_lock.acquire(blocking=False):
            return
        try:
            with self._connection_factory() as connection:
                connection.autocommit = True
                repository = PolicyIngestionRepository(connection)
                try:
                    parse_state = repository.parse_state(version_id)
                    current = self._reconcile_spool(repository)
                    if parse_state.status == "SUCCEEDED":
                        self._run_chunk_stage(connection, repository, version_id)
                        return
                    if current is not None:
                        if current.policy_version_id != version_id:
                            return
                        if (
                            current.run_id == parse_state.run_id
                            and current.fencing_token == parse_state.fencing_token
                            and parse_state.status == "RUNNING"
                            and parse_state.lease_active
                        ):
                            task = current
                        else:
                            return
                    else:
                        claim = repository.claim_parse(
                            version_id, lease_seconds=self._parse_lease_seconds
                        )
                        if claim is None:
                            parse_state = repository.parse_state(version_id)
                            if parse_state.status == "SUCCEEDED":
                                self._run_chunk_stage(
                                    connection, repository, version_id
                                )
                            return
                        task = claim.parser_task()
                        try:
                            self._spool.stage(task, claim.source_bytes)
                        except ParserSpoolBusy:
                            # Keep the lease recoverable; the occupied spool may
                            # belong to another live policy run.
                            return

                    result = self._wait_for_result(task)
                    if result is None:
                        return
                    if result.status == "FAILED":
                        retryable = result.failure_code in ("TIMEOUT", "WORKER_ERROR")
                        repository.finish_parse_failure(
                            task,
                            result.failure_code or "WORKER_ERROR",
                            retryable=retryable,
                        )
                        self._ack_and_cleanup(task, "DISCARDED")
                        return
                    repository.finish_parse_success(task, result.units)
                    self._ack_and_cleanup(task, "ACCEPTED")
                    self._run_chunk_stage(connection, repository, version_id)
                except (ParserSpoolBusy, IngestionStateConflict):
                    return
        finally:
            self._spool_lock.release()

    def _reconcile_spool(
        self, repository: PolicyIngestionRepository
    ) -> ParserTask | None:
        task = self._spool.current_task()
        if task is None:
            return None
        try:
            state = repository.parse_state(task.policy_version_id)
        except IngestionStateConflict:
            state = None
        if (
            state is not None
            and state.run_id == task.run_id
            and state.fencing_token == task.fencing_token
            and state.status == "RUNNING"
            and state.lease_active
        ):
            return task
        self._ack_and_cleanup(task, "DISCARDED")
        return None

    def _wait_for_result(self, task: ParserTask) -> Any | None:
        deadline = time.monotonic() + self._wait_seconds
        while time.monotonic() < deadline:
            try:
                return self._spool.read_result(task)
            except FileNotFoundError:
                time.sleep(0.25)
        return None

    def _ack_and_cleanup(self, task: ParserTask, disposition: str) -> None:
        self._spool.acknowledge(task, disposition)  # type: ignore[arg-type]
        deadline = time.monotonic() + self._wait_seconds
        while time.monotonic() < deadline and self._spool.has_output(task.run_id):
            time.sleep(0.25)
        if not self._spool.has_output(task.run_id):
            self._spool.finish_terminal_cleanup(task, verified_terminal=True)

    def _run_chunk_stage(
        self,
        connection: Connection[Any],
        repository: PolicyIngestionRepository,
        version_id: UUID,
    ) -> None:
        claimed = repository.claim_chunk(version_id, lease_seconds=120)
        if claimed is None:
            repository.finish_review_ready(version_id)
            return
        run_id, fence = claimed
        state = repository.parse_state(version_id)
        units = repository.load_units(version_id)
        try:
            chunks = chunk_policy_units(
                units,
                policy_version_id=version_id,
                source_sha256=state.source_sha256,
            )
            PolicyChunkRepository(connection).persist(
                ChunkRunContext(
                    run_id=run_id,
                    policy_version_id=version_id,
                    source_sha256=state.source_sha256,
                    fencing_token=fence,
                ),
                chunks,
            )
        except Exception:
            repository.finish_chunk_failure(
                version_id, run_id, fence, "CHUNK_PROCESSING_FAILED"
            )
            return
        if not repository.finish_review_ready(version_id):
            raise IngestionStateConflict("policy version could not enter review")
