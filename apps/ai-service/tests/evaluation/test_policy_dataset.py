"""Validate the versioned, synthetic policy retrieval evaluation corpus."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest

FIXTURE_DIR = Path(__file__).parents[1] / "fixtures" / "policy-v1"
DATASETS = {
    "development": FIXTURE_DIR / "development.json",
    "locked-evaluation": FIXTURE_DIR / "locked-evaluation.json",
}


def _load(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("split,path", DATASETS.items())
def test_policy_dataset_has_valid_synthetic_labels(split: str, path: Path) -> None:
    dataset = _load(path)
    assert dataset["dataset_version"] == "phase3-policy-retrieval-v1"
    assert dataset["split"] == split
    assert dataset["synthetic_only"] is True
    assert dataset["owner"] == "AegisCore project owner"
    assert dataset["documents"]
    assert dataset["cases"]

    document_keys: set[str] = set()
    document_versions: set[tuple[str, int]] = set()
    for document in dataset["documents"]:
        assert document["key"] not in document_keys
        document_keys.add(document["key"])
        version_key = (document["document_key"], document["version"])
        assert version_key not in document_versions
        document_versions.add(version_key)
        assert document["version"] >= 1
        assert document["text"].strip()
        assert hashlib.sha256(document["text"].encode()).hexdigest()
        assert document["category"].strip()
        assert document["audience"].startswith("synthetic-")
        start = datetime.fromisoformat(
            document["effective_from"].replace("Z", "+00:00")
        )
        assert start.utcoffset() is not None
        if document["effective_until"] is not None:
            end = datetime.fromisoformat(
                document["effective_until"].replace("Z", "+00:00")
            )
            assert end.utcoffset() is not None and end > start

    case_ids: set[str] = set()
    for case in dataset["cases"]:
        assert case["id"] not in case_ids
        case_ids.add(case["id"])
        assert case["query"].strip()
        assert case["category"].strip()
        assert case["audiences"]
        assert case["expected_status"] in {"supported", "insufficient_evidence"}
        assert (
            datetime.fromisoformat(case["as_of"].replace("Z", "+00:00")).utcoffset()
            is not None
        )
        assert set(case["expected_document_keys"]).issubset(document_keys)
        if case["expected_status"] == "supported":
            assert case["expected_document_keys"]
        else:
            assert not case["expected_document_keys"]


def test_policy_development_and_locked_splits_are_disjoint() -> None:
    development = _load(DATASETS["development"])
    evaluation = _load(DATASETS["locked-evaluation"])
    development_cases = {case["id"] for case in development["cases"]}
    evaluation_cases = {case["id"] for case in evaluation["cases"]}
    development_documents = {document["key"] for document in development["documents"]}
    evaluation_documents = {document["key"] for document in evaluation["documents"]}
    development_hashes = {
        hashlib.sha256(document["text"].encode()).hexdigest()
        for document in development["documents"]
    }
    evaluation_hashes = {
        hashlib.sha256(document["text"].encode()).hexdigest()
        for document in evaluation["documents"]
    }

    assert development_cases and evaluation_cases
    assert development_cases.isdisjoint(evaluation_cases)
    assert development_documents.isdisjoint(evaluation_documents)
    assert development_hashes.isdisjoint(evaluation_hashes)
