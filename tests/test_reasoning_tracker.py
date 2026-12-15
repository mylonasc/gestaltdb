"""Check the reasoning register, tracker references and GitHub expectations offline."""

from copy import deepcopy
import importlib
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def tracker(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "planning/reasoning-engine"))
    return importlib.import_module("review_register")


def test_register_has_all_original_ids_and_verified_evidence(tracker):
    review = tracker.load_review()
    assert [row[0] for row in review.features] == [f"GR-{n:03}" for n in range(1, 137)]
    assert set(row[2] for row in review.features) == set(tracker.STATUSES)
    assert len(review.roadmap) == 35
    assert any(
        row[0] == "#451" and "Closed" in row[1] and "HSA-05 deferred" in row[1]
        for row in review.roadmap
    )
    assert review.roadmap[11][3] == "2026-10-21T06:47:24Z"
    assert review.roadmap[-1][0] == "#409"


def test_table_parser_does_not_swallow_later_diaries(tracker):
    text = "## Ledger\n\n| ID | Outcome |\n| --- | --- |\n| RE-01 | Delivered |\n\n### Later\n\n| Wrong | Table |\n"
    assert tracker.table(text, "## Ledger") == [("ID", "Outcome"), ("RE-01", "Delivered")]


@pytest.mark.parametrize("old,new", [
    ("| GR-002 |", "| GR-001 |"),
    ("| GR-001 | Stable entity & relationship IDs | Available |", "| GR-001 | Stable entity & relationship IDs | Complete |"),
    ("| Available | F,H |", "| Available | UNKNOWN |"),
    ("`tests/test_reasoning_arrow.py`", "`tests/missing_evidence.py`"),
])
def test_markdown_identity_status_and_evidence_errors_fail(tracker, monkeypatch, old, new):
    original_read = Path.read_text
    epic = ROOT / "EPIC_REASONING_ENGINE.md"
    text = epic.read_text()
    assert old in text

    def changed_read(path, *args, **kwargs):
        return text.replace(old, new, 1) if path == epic else original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", changed_read)
    with pytest.raises(AssertionError):
        tracker.load_review()


def test_live_tracking_expects_closed_parent_and_release_child(tracker):
    tracking = importlib.import_module("check_tracking")
    snapshot = tracking.load()
    tracking.check_offline(snapshot)
    states = tracking.expected_states(snapshot)
    assert states["156"] == "closed"
    assert states["385"] == "closed"
    assert states["194"] == "closed"
    assert all(states[str(n)] == "closed" for n in range(391, 397))
    assert 385 in snapshot["expected_sub_issues"]["156"]


def test_tracking_rejects_stale_review_identity(tracker):
    tracking = importlib.import_module("check_tracking")
    snapshot = deepcopy(tracking.load())
    snapshot["reviewed_at"] = "2026-10-25T00:00:00Z"
    with pytest.raises(AssertionError):
        tracking.check_offline(snapshot)


def test_roadmap_validation_without_workbook(tracker):
    checker = importlib.import_module("check_roadmap")
    checker.main()


@pytest.mark.parametrize("path", ["EPIC_REASONING_ENGINE.md", "docs/ontology.rst"])
def test_tracker_link_drift_is_detected(tracker, monkeypatch, path):
    checker = importlib.import_module("check_roadmap")
    plan = json.loads((ROOT / "planning/reasoning-engine/roadmap.json").read_text())
    url = plan["feature_tracker_url"]
    original_read = Path.read_text

    def changed_read(file, *args, **kwargs):
        text = original_read(file, *args, **kwargs)
        return text.replace(url, "https://example.org/old-tracker") if file == ROOT / path else text

    monkeypatch.setattr(Path, "read_text", changed_read)
    with pytest.raises(AssertionError, match=f"Feature tracker link drift: {path}"):
        checker.check_tracker_link(ROOT, url)
