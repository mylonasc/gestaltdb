"""Read and validate the authoritative Markdown register without network access."""

from dataclasses import dataclass
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
STATUSES = ("Available", "Partial", "Experimental", "Deferred")


@dataclass(frozen=True)
class Review:
    timestamp: str
    revision: str
    features: tuple[tuple[str, ...], ...]
    roadmap: tuple[tuple[str | None, ...], ...]


def table(text, heading):
    section = text.split(heading + "\n", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        if line.startswith("| "):
            if not line.startswith("| ---"):
                rows.append(tuple(cell.strip() for cell in line.strip("|").split("|")))
        elif rows:
            break
    return rows


def load_review(root=ROOT):
    text = (root / "EPIC_REASONING_ENGINE.md").read_text(encoding="utf-8")
    timestamp = re.search(r"\*\*Reviewed at:\*\* (\S+)", text).group(1)
    revision = re.search(r"\*\*Reviewed source:\*\* \[`([0-9a-f]{40})`\]", text).group(1)
    features = tuple(table(text, "## 7. Live 136-feature register")[1:])
    assert [row[0] for row in features] == [f"GR-{n:03}" for n in range(1, 137)], "GR IDs must be unique and ordered"
    evidence = set()
    for key, implementation, tests in table(text, "## 6. Evidence catalogue for the live register")[1:]:
        assert key not in evidence, f"Duplicate evidence key: {key}"
        evidence.add(key)
        for path in re.findall(r"`([^`]+)`", implementation + tests):
            assert (root / path).is_file(), f"Missing evidence: {path}"
    for row in features:
        assert len(row) == 5 and row[2] in STATUSES, row
        assert row[4] and all(key in evidence for key in row[3].split(",")), row
    ledger = table(text, "### RE delivery ledger (replaces “implementation started” diaries)")[1:]
    assert [row[0] for row in ledger] == [f"RE-{n:02}" for n in range(1, 28)], "RE delivery IDs must be unique and ordered"
    index = table(text, "## 5. Completed feature issue index and original dependencies")[1:]
    dependencies = {row[0]: row[3] for row in index}
    roadmap = []
    for feature, merged, pr_commit, outcome in ledger:
        roadmap.append((feature, "Closed / delivered scoped outcome", outcome,
                        merged, pr_commit.replace("`", ""), dependencies[feature]))
    pending = table(text, "## 4. Pending work and deliberate deferrals")[1:]
    for issue, state, remaining in pending:
        number = re.search(r"#\d+", issue).group()
        roadmap.append((number, state, remaining, "Reviewed " + timestamp, None, "See remaining scope"))
    return Review(timestamp, revision, features, tuple(roadmap))
