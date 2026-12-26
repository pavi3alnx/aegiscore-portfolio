"""Determinism, typed failures, and no-network tests for the stub."""

import socket
from uuid import UUID

import pytest

from app.errors import ProviderFailure, ProviderFailureCode
from app.providers.protocol import CompletionRequest
from app.providers.stub import StubProvider


@pytest.mark.asyncio
async def test_stub_returns_deterministic_schema_valid_output() -> None:
    request = CompletionRequest(
        run_id=UUID("c4de0cc3-4c7e-47a6-9294-d21f4ae02f65"),
        fields={"kind": "synthetic"},
    )
    provider = StubProvider()

    first = await provider.complete(request)
    second = await provider.complete(request)

    assert first == second
    assert first.provider == "stub"
    assert first.model_version == "stub-v1"
    assert first.field_count == 1
    assert len(first.input_digest) == 64


@pytest.mark.asyncio
async def test_stub_can_raise_a_deliberate_typed_failure() -> None:
    provider = StubProvider(fail=True)
    request = CompletionRequest(run_id=UUID("c4de0cc3-4c7e-47a6-9294-d21f4ae02f65"))

    with pytest.raises(ProviderFailure) as raised:
        await provider.complete(request)

    assert raised.value.code is ProviderFailureCode.STUB_FAILURE


@pytest.mark.asyncio
async def test_stub_performs_no_network_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("stub attempted network I/O")

    monkeypatch.setattr(socket, "getaddrinfo", reject_network)
    monkeypatch.setattr(socket, "create_connection", reject_network)
    monkeypatch.setattr(socket.socket, "connect", reject_network)
    request = CompletionRequest(
        run_id=UUID("8b707ba3-3c5a-4979-9044-139cc46e2a71"),
        fields={"note": "synthetic"},
    )

    response = await StubProvider().complete(request)

    assert response.provider == "stub"
