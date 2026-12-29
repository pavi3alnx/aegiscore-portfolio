"""Provider-free embedding orchestration for published policy versions."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from psycopg import Connection

from app.policies.embedding_repository import (
    EmbeddingCommitResult,
    EmbeddingStateConflict,
    PolicyEmbeddingRepository,
)
from app.policies.embeddings import (
    EmbeddingError,
    EmbeddingProvider,
    SyntheticEmbeddingProvider,
)


@dataclass(frozen=True)
class EmbeddingProcessResult:
    status: str
    run_id: UUID | None
    embedded_count: int
    replayed: bool


class PolicyEmbeddingService:
    """Run the single configured synthetic profile without external calls."""

    def __init__(
        self,
        connection: Connection[object],
        provider: EmbeddingProvider | None = None,
        *,
        lease_seconds: int = 60,
    ) -> None:
        self._repository = PolicyEmbeddingRepository(connection)
        self._provider = provider or SyntheticEmbeddingProvider()
        self._lease_seconds = lease_seconds

    def process_version(self, policy_version_id: UUID) -> EmbeddingProcessResult:
        claim = self._repository.claim_version(
            policy_version_id, lease_seconds=self._lease_seconds
        )
        if claim is None:
            status = self._repository.run_status(policy_version_id)
            if status is None:
                raise EmbeddingStateConflict("embedding run is unavailable")
            return EmbeddingProcessResult(
                status=status[0],
                run_id=status[1],
                embedded_count=status[2],
                replayed=True,
            )
        try:
            vectors = self._provider.embed(tuple(chunk.text for chunk in claim.chunks))
            persisted: EmbeddingCommitResult = self._repository.complete(claim, vectors)
        except EmbeddingError:
            self._repository.fail(
                claim, retryable=False, safe_code="INVALID_EMBEDDING_OUTPUT"
            )
            raise
        return EmbeddingProcessResult(
            status="SUCCEEDED",
            run_id=persisted.run_id,
            embedded_count=persisted.embedded_count,
            replayed=persisted.replayed,
        )
