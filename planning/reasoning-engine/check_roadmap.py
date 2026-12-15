"""Validate the reviewed register locally; never writes or calls GitHub."""

import hashlib
import json
from pathlib import Path
import re
from review_register import load_review


def check_tracker_link(root, url):
    """Check the external tracker references locally, not the sheet contents."""
    assert re.fullmatch(r"https://docs\.google\.com/spreadsheets/d/[\w-]+/edit(?:\?usp=sharing)?", url), url
    for path, link in (
        ("EPIC_REASONING_ENGINE.md", f"]({url})"),
        ("docs/ontology.rst", f"<{url}>`_"),
    ):
        assert link in (root / path).read_text(encoding="utf-8"), f"Feature tracker link drift: {path}"


def main():
    here = Path(__file__).resolve().parent
    root = here.parent.parent
    plan = json.loads((here / "roadmap.json").read_text())
    issues = json.loads((here / "issues.json").read_text())
    check_tracker_link(root, plan["feature_tracker_url"])

    for name, expected in plan["source_sha256"].items():
        path = here / name if name == "source-assessment.md" else root / name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected, name

    review = load_review(root)
    register_ids = [int(row[0].removeprefix("GR-")) for row in review.features]
    assert plan["status_authority"] == "EPIC_REASONING_ENGINE.md"
    assert plan["reviewed_source"] == review.revision and plan["reviewed_at"] == review.timestamp
    assert all(item["status"] == "integrated" for item in plan["delivery"].values())
    for key, _, _, _, pr_commit, _ in review.roadmap[:27]:
        delivery = plan["delivery"][key]
        assert pr_commit == f"#{delivery['pr']} / {delivery['integration_commit']}", (key, "Delivery metadata drift")

    epics = {item["id"]: item for item in plan["epics"]}
    features = {item["id"]: item for item in plan["features"]}
    assert len(epics) == len(plan["epics"]) == 5
    assert len(features) == len(plan["features"]) == 27
    assert set(epics) == set(issues["epics"])
    assert set(features) == set(issues["features"])
    numbers = [issues["roadmap"], *issues["epics"].values(), *issues["features"].values()]
    assert len(set(numbers)) == len(numbers), "Duplicate issue number"

    all_items = epics | features
    visited, active = set(), set()

    def visit(key):
        assert key not in active, f"Dependency cycle at {key}"
        if key in visited:
            return
        active.add(key)
        item = all_items[key]
        assert len(item["depends"]) == len(set(item["depends"]))
        for dep in item["depends"]:
            assert dep in all_items, (key, dep)
            visit(dep)
        active.remove(key)
        visited.add(key)

    for key in all_items:
        visit(key)
    for feature in features.values():
        assert feature["epic"] in epics
        assert feature["acceptance"] and feature["gr"]
        assert set(feature["depends"]) <= features.keys()
    expected_epics = list(epics)
    for index, epic in enumerate(epics.values()):
        assert epic["depends"] == ([] if not index else [expected_epics[index - 1]])

    coverage = set(plan["baseline_preserve_gr"])
    coverage.update(g for f in features.values() for g in f["gr"])
    assert coverage == set(register_ids), f"Coverage mismatch: {coverage ^ set(register_ids)}"
    assert plan["integration_branch"] == "feature/onto-dev-epic-2"
    assert plan["baseline"] == "c71f0433fc40251b7dcec08b60370e80b40d36d8"
    audit = json.loads((here / "baseline-review.json").read_text())
    assert audit["baseline"] == plan["baseline"]
    audited = []
    for group in audit["groups"]:
        assert group["status"] in {"available", "partial", "not-implemented", "deferred"}
        assert group["note"] and group["evidence"]
        audited.extend(group["gr"])
        for evidence in group["evidence"]:
            assert (root / evidence).is_file(), evidence
    assert sorted(audited) == register_ids, "Audit must cover each GR exactly once"
    markdown = (root / "EPIC_REASONING_ENGINE.md").read_text()
    rows = re.findall(
        r"^\| (RE-\d{2}) \| \[#(\d+)\]\([^)]+\) \| [^|]+ \| ([^|]+) \|$",
        markdown, re.MULTILINE,
    )
    assert len(rows) == len(features), "Markdown feature index is incomplete"
    for key, number, dependencies in rows:
        assert int(number) == issues["features"][key], key
        expected = features[key]["depends"]
        actual = [] if dependencies == "None" else [
            "RE-" + value.strip() for value in dependencies.split(",")
        ]
        assert actual == expected, (key, actual, expected)
    print("Validated: feature tracker references, historical source hashes, Markdown register/evidence/review identity, "
          "136 GR IDs, 5 epics, 27 delivered features and dependency DAG.")


if __name__ == "__main__":
    main()
