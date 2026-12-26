"""Deterministic in-process provider used by Phase 1 tests and development."""

import hashlib
import json

from app.errors import ProviderFailure, ProviderFailureCode
from app.providers.protocol import CompletionRequest, CompletionResponse


class StubProvider:
    """A deterministic provider that never performs network or database I/O."""

    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Return a stable synthetic response or a deliberate typed failure."""

        if self._fail:
            raise ProviderFailure(ProviderFailureCode.STUB_FAILURE)

        canonical = json.dumps(
            request.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        digest = hashlib.sha256(canonical).hexdigest()
        return CompletionResponse(
            provider="stub",
            model_version="stub-v1",
            run_id=request.run_id,
            field_count=len(request.fields),
            input_digest=digest,
        )
