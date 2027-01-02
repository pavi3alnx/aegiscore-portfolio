from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest

from app.policies.chunking import (
    CHUNKER_VERSION,
    ChunkingError,
    ChunkingLimits,
    chunk_policy_units,
)
from app.policies.parser import ParsedUnit


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_chunks_are_deterministic_and_preserve_section_and_paragraph_ranges() -> None:
    version_id = uuid4()
    source_hash = _digest("synthetic source")
    units = (
        ParsedUnit(
            kind="paragraph",
            source_index=1,
            section_path="Travel",
            text="Travel",
        ),
        ParsedUnit(
            kind="paragraph",
            source_index=2,
            section_path="Travel",
            text="Requests need an itemized business reason.",
        ),
        ParsedUnit(
            kind="paragraph",
            source_index=3,
            section_path="Travel > Meals",
            text="Meals are limited to the published allowance.",
        ),
    )

    first = chunk_policy_units(
        units, policy_version_id=version_id, source_sha256=source_hash
    )
    replay = chunk_policy_units(
        units, policy_version_id=version_id, source_sha256=source_hash
    )

    assert first == replay
    assert [item.ordinal for item in first] == list(range(1, len(first) + 1))
    assert first[0].id == replay[0].id
    assert first[0].chunker_version == CHUNKER_VERSION
    assert first[0].section_path == "Travel"
    assert (
        first[0].source_unit_kind,
        first[0].source_unit_start,
        first[0].source_unit_end,
    ) == (
        "paragraph",
        1,
        2,
    )
    assert first[-1].section_path == "Travel > Meals"
    assert (first[-1].source_unit_start, first[-1].source_unit_end) == (3, 3)


def test_long_txt_line_chunks_keep_exact_character_offsets_and_overlap() -> None:
    source = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda"
    unit = ParsedUnit(
        kind="line",
        source_index=1,
        section_path="",
        text=source,
        source_start=0,
        source_end=len(source),
    )
    chunks = chunk_policy_units(
        (unit,),
        policy_version_id=uuid4(),
        source_sha256=_digest(source),
        limits=ChunkingLimits(max_chars=24, overlap_chars=6),
    )

    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.source_unit_kind == "line"
        assert chunk.source_start is not None and chunk.source_end is not None
        assert source[chunk.source_start : chunk.source_end] == chunk.text
        assert len(chunk.text) <= 24
    second_start = chunks[1].source_start
    first_end = chunks[0].source_end
    assert second_start is not None and first_end is not None
    assert second_start < first_end


def test_pdf_pages_are_never_coalesced_and_citations_keep_exact_page() -> None:
    units = (
        ParsedUnit(kind="page", source_index=2, text="Second page evidence"),
        ParsedUnit(kind="page", source_index=3, text="Third page evidence"),
    )
    chunks = chunk_policy_units(
        units, policy_version_id=uuid4(), source_sha256=_digest("pdf bytes")
    )

    assert [(item.page_start, item.page_end) for item in chunks] == [(2, 2), (3, 3)]
    assert [(item.source_unit_start, item.source_unit_end) for item in chunks] == [
        (2, 2),
        (3, 3),
    ]


def test_unicode_and_line_endings_use_versioned_deterministic_normalization() -> None:
    units = (
        ParsedUnit(
            kind="paragraph",
            source_index=1,
            section_path="Terms",
            text="Cafe\u0301\r\n policy",
        ),
    )
    chunk = chunk_policy_units(
        units, policy_version_id=uuid4(), source_sha256=_digest("docx bytes")
    )[0]

    assert chunk.text == "Caf\u00e9\n policy"
    assert chunk.chunk_sha256 == _digest(chunk.text)


def test_chunk_bounds_include_overlap_and_split_only_at_safe_whitespace() -> None:
    source = " ".join(f"policyword{index:03d}" for index in range(100))
    unit = ParsedUnit(
        kind="line",
        source_index=1,
        section_path="",
        text=source,
        source_start=0,
        source_end=len(source),
    )
    limits = ChunkingLimits(max_chars=96, overlap_chars=12)
    chunks = chunk_policy_units(
        (unit,), policy_version_id=uuid4(), source_sha256=_digest(source), limits=limits
    )

    assert len(chunks) > 5
    assert all(0 < len(item.text) <= limits.max_chars for item in chunks)
    assert all(
        not item.text.startswith(" ") and not item.text.endswith(" ") for item in chunks
    )
    for index in range(len(chunks) - 1):
        next_start = chunks[index + 1].source_start
        prior_end = chunks[index].source_end
        assert next_start is not None and prior_end is not None
        assert next_start < prior_end


def test_invalid_order_empty_units_and_unsafe_limits_fail_closed() -> None:
    first = ParsedUnit(kind="page", source_index=2, text="evidence")
    reversed_unit = ParsedUnit(kind="page", source_index=1, text="older evidence")
    with pytest.raises(ChunkingError, match="strictly ordered"):
        chunk_policy_units(
            (first, reversed_unit),
            policy_version_id=uuid4(),
            source_sha256=_digest("source"),
        )
    with pytest.raises(ChunkingError, match="no units"):
        chunk_policy_units(
            (), policy_version_id=uuid4(), source_sha256=_digest("source")
        )
    with pytest.raises(ValueError, match="smaller than chunk size"):
        ChunkingLimits(max_chars=32, overlap_chars=32)
    with pytest.raises(ValueError, match="safety ceiling"):
        ChunkingLimits(max_chars=10_001, overlap_chars=10)


def test_chunk_ids_are_scoped_to_exact_policy_version() -> None:
    source_hash = _digest("same source")
    unit = ParsedUnit(kind="page", source_index=1, text="same content")
    first_version = uuid4()
    first = chunk_policy_units(
        (unit,), policy_version_id=first_version, source_sha256=source_hash
    )[0]
    second = chunk_policy_units(
        (unit,), policy_version_id=uuid4(), source_sha256=source_hash
    )[0]

    assert first.chunk_sha256 == second.chunk_sha256
    assert first.id != second.id
