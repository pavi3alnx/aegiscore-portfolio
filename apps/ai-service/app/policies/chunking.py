"""Deterministic, source-mapped chunks for administrator-reviewed policies."""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.policies.parser import ParsedUnit, UnitKind, validate_sha256

CHUNKER_VERSION = "policy-chunker-v1"
NORMALIZER_VERSION = "nfc-lf-v1"
_CHUNK_NAMESPACE = UUID("70b97ab7-8f4a-4d06-9d8e-a95ec61899d2")
_MAX_CHUNK_CHARS = 10_000
_MAX_OVERLAP_CHARS = 2_000
_MAX_CHUNKS = 10_000
_MAX_TOTAL_CHARS = 5_242_880


class ChunkingError(ValueError):
    """The parser output cannot be mapped into bounded deterministic chunks."""


@dataclass(frozen=True)
class ChunkingLimits:
    """Versioned deterministic limits; values may only lower safety ceilings."""

    max_chars: int = 1_800
    overlap_chars: int = 200
    max_chunks: int = _MAX_CHUNKS
    max_total_chars: int = _MAX_TOTAL_CHARS

    def __post_init__(self) -> None:
        if not 1 <= self.max_chars <= _MAX_CHUNK_CHARS:
            raise ValueError("chunk size is outside the compiled safety ceiling")
        if not 0 <= self.overlap_chars < self.max_chars:
            raise ValueError("chunk overlap must be smaller than chunk size")
        if not 1 <= self.max_chunks <= _MAX_CHUNKS:
            raise ValueError("chunk count is outside the compiled safety ceiling")
        if not 1 <= self.max_total_chars <= _MAX_TOTAL_CHARS:
            raise ValueError("document text is outside the compiled safety ceiling")


class PolicyChunk(BaseModel):
    """Immutable text and exact parser-unit provenance for one review chunk."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: UUID
    policy_version_id: UUID
    ordinal: int = Field(ge=1, le=_MAX_CHUNKS)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    chunker_version: str = Field(min_length=1, max_length=64)
    source_unit_kind: UnitKind
    source_unit_start: int = Field(ge=1)
    source_unit_end: int = Field(ge=1)
    section_path: str = Field(max_length=1_000)
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)
    source_start: int | None = Field(default=None, ge=0)
    source_end: int | None = Field(default=None, ge=1)
    text: str = Field(min_length=1, max_length=_MAX_CHUNK_CHARS)
    chunk_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_mapping(self) -> PolicyChunk:
        if self.source_unit_end < self.source_unit_start:
            raise ValueError("source unit range is reversed")
        if self.source_unit_kind == "page":
            if (
                self.source_unit_start != self.source_unit_end
                or self.page_start != self.source_unit_start
                or self.page_end != self.source_unit_end
                or self.source_start is not None
                or self.source_end is not None
            ):
                raise ValueError("page chunks require one exact page mapping")
        elif self.page_start is not None or self.page_end is not None:
            raise ValueError("non-page chunks cannot have page mappings")
        if self.source_unit_kind == "line":
            if self.source_start is None or self.source_end is None:
                raise ValueError("line chunks require exact source offsets")
            if self.source_end <= self.source_start:
                raise ValueError("line source offsets are reversed")
        elif self.source_start is not None or self.source_end is not None:
            raise ValueError("only line chunks can carry character offsets")
        if hashlib.sha256(self.text.encode("utf-8")).hexdigest() != self.chunk_sha256:
            raise ValueError("chunk digest does not match its exact text")
        return self


@dataclass(frozen=True)
class _UnitSpan:
    unit: ParsedUnit
    start: int
    end: int


@dataclass(frozen=True)
class _UnitGroup:
    kind: UnitKind
    section_path: str
    units: tuple[_UnitSpan, ...]
    text: str


def _normalized_unit_text(unit: ParsedUnit) -> str:
    text = unit.text.replace("\r\n", "\n").replace("\r", "\n")
    # TXT offsets refer to original Python string positions. Keep those code
    # points intact; PDF/DOCX units have page/paragraph provenance instead.
    return text if unit.kind == "line" else unicodedata.normalize("NFC", text)


def _validated_units(
    units: Iterable[ParsedUnit], limits: ChunkingLimits
) -> tuple[ParsedUnit, ...]:
    result = tuple(units)
    if not result:
        raise ChunkingError("parser output contains no units")
    if len(result) > _MAX_CHUNKS * 10:
        raise ChunkingError("parser output contains too many source units")
    prior_index = 0
    total_chars = 0
    for unit in result:
        if unit.source_index <= prior_index:
            raise ChunkingError("parser source units must be strictly ordered")
        prior_index = unit.source_index
        text = _normalized_unit_text(unit)
        if not text.strip():
            raise ChunkingError("empty parser units cannot enter review")
        total_chars += len(text)
        if unit.kind == "line" and (
            unit.source_start is None or unit.source_end is None
        ):
            raise ChunkingError("TXT line unit is missing exact source offsets")
    if total_chars > limits.max_total_chars:
        raise ChunkingError("normalized document text exceeds its limit")
    return result


def _groups(units: tuple[ParsedUnit, ...]) -> tuple[_UnitGroup, ...]:
    groups: list[_UnitGroup] = []
    selected: list[ParsedUnit] = []
    key: tuple[UnitKind, str, int | None] | None = None

    def flush() -> None:
        if not selected:
            return
        kind = selected[0].kind
        section = selected[0].section_path
        separator = "\n" if kind == "line" else "\n\n"
        spans: list[_UnitSpan] = []
        pieces: list[str] = []
        offset = 0
        for index, unit in enumerate(selected):
            text = _normalized_unit_text(unit)
            if index:
                pieces.append(separator)
                offset += len(separator)
            pieces.append(text)
            spans.append(_UnitSpan(unit=unit, start=offset, end=offset + len(text)))
            offset += len(text)
        groups.append(
            _UnitGroup(
                kind=kind,
                section_path=section,
                units=tuple(spans),
                text="".join(pieces),
            )
        )
        selected.clear()

    for unit in units:
        unit_key = (
            unit.kind,
            unit.section_path,
            unit.source_index if unit.kind == "page" else None,
        )
        if key is not None and unit_key != key:
            flush()
        selected.append(unit)
        key = unit_key
    flush()
    return tuple(groups)


def _chunk_end(text: str, start: int, limits: ChunkingLimits) -> int:
    target = min(len(text), start + limits.max_chars)
    if target == len(text):
        return target
    lower = start + max(1, int(limits.max_chars * 0.65))
    candidates = [text.rfind(mark, lower, target) for mark in ("\n", " ", "\t")]
    boundary = max(candidates)
    return boundary if boundary > start else target


def _overlapping_units(
    group: _UnitGroup, start: int, end: int
) -> tuple[_UnitSpan, ...]:
    selected = tuple(
        unit for unit in group.units if unit.end > start and unit.start < end
    )
    if not selected:
        raise ChunkingError("chunk has no parser-unit provenance")
    return selected


def _source_offsets(
    units: tuple[_UnitSpan, ...], start: int, end: int
) -> tuple[int, int] | None:
    if units[0].unit.kind != "line":
        return None
    first = units[0]
    last = units[-1]
    assert first.unit.source_start is not None
    assert last.unit.source_start is not None
    local_start = max(0, start - first.start)
    local_end = min(len(last.unit.text), end - last.start)
    source_start = first.unit.source_start + local_start
    source_end = last.unit.source_start + local_end
    if source_end <= source_start:
        raise ChunkingError("chunk line offsets do not cover text")
    return source_start, source_end


def chunk_policy_units(
    units: Iterable[ParsedUnit],
    *,
    policy_version_id: UUID,
    source_sha256: str,
    limits: ChunkingLimits | None = None,
) -> tuple[PolicyChunk, ...]:
    """Create reproducible chunks with stable IDs and exact source-unit ranges."""

    validate_sha256(source_sha256)
    effective = limits or ChunkingLimits()
    normalized = _validated_units(units, effective)
    output: list[PolicyChunk] = []
    for group in _groups(normalized):
        start = 0
        while start < len(group.text):
            end = _chunk_end(group.text, start, effective)
            raw = group.text[start:end]
            leading = len(raw) - len(raw.lstrip())
            trailing = len(raw) - len(raw.rstrip())
            content_start = start + leading
            content_end = end - trailing
            if content_end <= content_start:
                raise ChunkingError("chunk boundary produced empty text")
            text = group.text[content_start:content_end]
            mapped_units = _overlapping_units(group, content_start, content_end)
            unit_start = mapped_units[0].unit.source_index
            unit_end = mapped_units[-1].unit.source_index
            page_start = unit_start if group.kind == "page" else None
            page_end = unit_end if group.kind == "page" else None
            offsets = _source_offsets(mapped_units, content_start, content_end)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            ordinal = len(output) + 1
            stable_id = uuid5(
                _CHUNK_NAMESPACE,
                f"{policy_version_id}:{source_sha256}:{CHUNKER_VERSION}:{ordinal}:{digest}",
            )
            output.append(
                PolicyChunk(
                    id=stable_id,
                    policy_version_id=policy_version_id,
                    ordinal=ordinal,
                    source_sha256=source_sha256,
                    chunker_version=CHUNKER_VERSION,
                    source_unit_kind=group.kind,
                    source_unit_start=unit_start,
                    source_unit_end=unit_end,
                    section_path=group.section_path,
                    page_start=page_start,
                    page_end=page_end,
                    source_start=None if offsets is None else offsets[0],
                    source_end=None if offsets is None else offsets[1],
                    text=text,
                    chunk_sha256=digest,
                )
            )
            if len(output) > effective.max_chunks:
                raise ChunkingError("document creates too many chunks")
            if end == len(group.text):
                break
            next_start = max(start + 1, end - effective.overlap_chars)
            if next_start <= start:
                raise ChunkingError("chunker failed to advance")
            start = next_start
    if not output:
        raise ChunkingError("document produced no reviewable chunks")
    return tuple(output)
