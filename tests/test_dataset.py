"""Проверка тестового набора из 40 синтетических обращений."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

DATASET_PATH = Path(__file__).resolve().parents[1] / "data" / "test_cases.json"
URGENCY_LEVELS = {"low", "normal", "high", "critical"}
EXPECTED_COUNTS = {
    "обычное": 10,
    "повторное": 7,
    "срочное": 5,
    "многотемное": 5,
    "неполное": 5,
    "некорректное": 4,
    "массовое": 4,
}


@pytest.fixture(scope="module")
def dataset() -> dict:
    return json.loads(DATASET_PATH.read_text(encoding="utf-8"))


def test_dataset_exists_and_has_40_cases(dataset: dict) -> None:
    assert len(dataset["cases"]) == 40
    assert dataset.get("version")


def test_categories_match_spec(dataset: dict) -> None:
    counts = Counter(case["category"] for case in dataset["cases"])
    assert dict(counts) == EXPECTED_COUNTS
    assert dataset["categories"] == EXPECTED_COUNTS


def test_ids_are_unique(dataset: dict) -> None:
    ids = [case["id"] for case in dataset["cases"]]
    assert len(ids) == len(set(ids))


def test_expected_shape(dataset: dict) -> None:
    for case in dataset["cases"]:
        expected = case["expected"]
        assert expected["urgency"] in URGENCY_LEVELS, case["id"]
        assert isinstance(expected["topics"], list), case["id"]
        assert all(isinstance(topic, str) and topic for topic in expected["topics"]), case["id"]
        assert isinstance(expected["multiple_topics"], bool), case["id"]
        assert isinstance(expected["missing_info"], bool), case["id"]
        assert isinstance(expected["requires_review"], bool), case["id"]
        if expected["multiple_topics"]:
            assert len(expected["topics"]) >= 2, case["id"]
        if case["category"] != "некорректное":
            assert case["text"].strip(), case["id"]


def test_duplicates_reference_existing_cases(dataset: dict) -> None:
    ids = {case["id"] for case in dataset["cases"]}
    duplicates = [case for case in dataset["cases"] if case["expected"]["duplicate_of"]]
    assert len(duplicates) >= 7
    for case in duplicates:
        assert case["expected"]["duplicate_of"] in ids
        assert case["expected"]["duplicate_of"] != case["id"]


def test_urgent_cases_require_review(dataset: dict) -> None:
    for case in dataset["cases"]:
        expected = case["expected"]
        if expected["urgency"] in {"high", "critical"}:
            assert expected["requires_review"] is True, case["id"]
