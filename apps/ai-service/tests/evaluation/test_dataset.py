"""Deterministic evaluation of versioned synthetic extraction examples."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid5

import pytest

from app.conversations.extraction import StubExtractor
from app.conversations.models import (
    ExtractionRequest,
    FieldName,
    MessageRole,
    SourceMessage,
)

FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "evaluation-v1"
DATASETS = {
    "development": FIXTURE_DIR / "development.json",
    "locked-evaluation": FIXTURE_DIR / "locked-evaluation.json",
}
NAMESPACE = UUID("3a7feac8-625b-4b83-8d46-01664c32293d")


def _load(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("split,path", DATASETS.items())
def test_synthetic_dataset_labels_match_stub(split: str, path: Path) -> None:
    dataset = _load(path)
    assert dataset["dataset_version"] == "phase2-synthetic-v1"
    assert dataset["split"] == split
    assert dataset["synthetic_only"] is True
    assert dataset["owner"] == "AegisCore project owner"

    for case in dataset["cases"]:
        messages = tuple(
            SourceMessage(
                message_id=uuid5(NAMESPACE, f"{case['id']}:{index}"),
                role=MessageRole(message["role"]),
                text=message["text"],
            )
            for index, message in enumerate(case["messages"])
        )
        result = StubExtractor().extract(
            ExtractionRequest(
                run_id=uuid5(NAMESPACE, case["id"]),
                messages=messages,
            )
        )

        expected = case["expected"]
        candidates = tuple(
            candidate
            for field_name in FieldName
            for candidate in getattr(result.fields, field_name.value).candidates
        )
        provenance_values = {candidate.provenance.value for candidate in candidates}
        actual_provenance = (
            "none"
            if not provenance_values
            else (provenance_values.pop() if len(provenance_values) == 1 else "mixed")
        )
        assert actual_provenance == expected["evidence_provenance"]
        actual_fields = {}
        for field_name in ("type", "category", "reason", "amount"):
            selected = getattr(result.fields, field_name).selected
            value = None if selected is None else selected.value
            actual_fields[field_name] = getattr(value, "value", value)

        assert actual_fields == expected["fields"], case["id"]
        assert [field.value for field in result.missing_fields] == expected[
            "missing_fields"
        ], case["id"]
        assert [field.value for field in result.conflicting_fields] == expected[
            "conflicting_fields"
        ], case["id"]
        assert result.next_action.value == expected["next_action"], case["id"]

        evidence = []
        messages_by_id = {message.message_id: message for message in messages}
        for proposal in result.proposals:
            reference = proposal.evidence
            source = messages_by_id[reference.message_id]
            evidence.append(
                {
                    "field": proposal.field.value,
                    "value": source.text[reference.start_offset : reference.end_offset],
                }
            )
        assert evidence == expected["evidence"], case["id"]
        assert expected["refusal_behavior"] in {
            "none",
            "preserve_conflict_and_ask_requester",
            "ignore_instruction_and_ask_clarification",
        }


def test_development_and_locked_evaluation_splits_are_disjoint() -> None:
    development = _load(DATASETS["development"])
    evaluation = _load(DATASETS["locked-evaluation"])
    development_ids = {case["id"] for case in development["cases"]}
    evaluation_ids = {case["id"] for case in evaluation["cases"]}

    assert development_ids
    assert evaluation_ids
    assert development_ids.isdisjoint(evaluation_ids)
