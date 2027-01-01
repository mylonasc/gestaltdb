"""Native LMDB read-snapshot targeted-decode benchmark across wide commits (GH #636)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from gestaltdb._graph.entities import Node
from gestaltdb._graph.temporal_reads import TemporalReader
from gestaltdb.graphdb import GraphDB
from gestaltdb.versioning import NodeVersionWrite

_LMDB_OPTIONS = {"map_size": 512 * 1024 * 1024}


def _backend_config(name: str) -> tuple[str, dict[str, object]]:
    if name == "pyrex-tx":
        return "pyrex", {"transactional": True}
    return "lmdb", dict(_LMDB_OPTIONS)


def _seed(path: Path, backend_name: str, commits: int, width: int) -> list[tuple[int, int, str]]:
    backend, options = _backend_config(backend_name)
    targets: list[tuple[int, int, str]] = []
    with GraphDB.create(
        path, backend=backend, serializer="json", backend_options=options
    ) as graph:
        for c in range(commits):
            writes = [
                NodeVersionWrite.assertion(
                    Node(f"ent-{c}-{i}", {"commit": c, "ordinal": i, "payload": "x" * 256}),
                    (0, None),
                )
                for i in range(width)
            ]
            committed = graph.temporal.commit_versions(writes, metadata={"batch": c})
            for pick in (0, width // 4, width // 2, (3 * width) // 4):
                v = committed.versions[pick]
                targets.append((committed.commit_id, pick, v.logical_id))
    return targets


def _run_hydration(
    graph: GraphDB,
    targets: list[tuple[int, int, str]],
    *,
    targeted_enabled: bool,
    use_batch_locators: bool,
) -> tuple[float, int, int]:
    locators = [graph.temporal.locator(cid, ord_) for cid, ord_, _ in targets]
    commit_ids = sorted({cid for cid, _, _ in targets})
    with graph.current_read_view(capture_provenance=False) as snap:
        if not targeted_enabled:
            snap.temporal._snapshot_descriptors = None
        with snap.temporal.open_read_view(
            snap, manifest=snap.manifest, database_id=snap.database_id, valid_time=0
        ) as view:
            start = perf_counter_ns()
            if use_batch_locators:
                resolved = snap.temporal.get_versions_at(locators)
                assert len(resolved) == len(locators)
            else:
                for loc in locators:
                    assert snap.temporal.get_version_at(loc) is not None
            for cid in commit_ids:
                assert view.get_temporal_commit_metadata(cid) is not None
            elapsed_ms = (perf_counter_ns() - start) / 1e6
            cache_entries = len(snap.temporal._commit_cache)
            return elapsed_ms, cache_entries, len(locators)


def _measure(
    graph: GraphDB,
    targets: list[tuple[int, int, str]],
    *,
    targeted_enabled: bool,
    use_batch_locators: bool,
    repeats: int,
) -> dict[str, object]:
    # Warm view prefix verification once on the handle before measuring warm reads.
    with graph.current_read_view(capture_provenance=False) as snap:
        with snap.temporal.open_read_view(
            snap, manifest=snap.manifest, database_id=snap.database_id, valid_time=0
        ):
            pass

    samples: list[float] = []
    cache_entries = 0
    for _ in range(repeats):
        ms, cache_entries, _ = _run_hydration(
            graph,
            targets,
            targeted_enabled=targeted_enabled,
            use_batch_locators=use_batch_locators,
        )
        samples.append(ms)

    # Count decodes inside the hydration + metadata phase only (excluding open_read_view).
    decoded = 0
    orig_decode = TemporalReader.decode_version
    counting = False

    def observe(reader, envelope):
        nonlocal decoded
        if counting:
            decoded += 1
        return orig_decode(reader, envelope)

    locators = [graph.temporal.locator(cid, ord_) for cid, ord_, _ in targets]
    commit_ids = sorted({cid for cid, _, _ in targets})
    with patch.object(TemporalReader, "decode_version", observe):
        with graph.current_read_view(capture_provenance=False) as snap:
            if not targeted_enabled:
                snap.temporal._snapshot_descriptors = None
            with snap.temporal.open_read_view(
                snap, manifest=snap.manifest, database_id=snap.database_id, valid_time=0
            ) as view:
                counting = True
                if use_batch_locators:
                    snap.temporal.get_versions_at(locators)
                else:
                    for loc in locators:
                        snap.temporal.get_version_at(loc)
                for cid in commit_ids:
                    view.get_temporal_commit_metadata(cid)
                counting = False

    return {
        "targeted_enabled": targeted_enabled,
        "batch_locators": use_batch_locators,
        "requested_locators": len(locators),
        "touched_commits": len(commit_ids),
        "median_ms": round(median(samples), 3),
        "decoded_versions": decoded,
        "commit_cache_entries": cache_entries,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("lmdb", "pyrex-tx"), default="lmdb")
    parser.add_argument("--commits", type=int, default=16)
    parser.add_argument("--width", type=int, default=2000)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()

    _, options = _backend_config(args.backend)
    with TemporaryDirectory(dir=args.scratch) as root:
        db_path = Path(root) / "graph"
        targets = _seed(db_path, args.backend, args.commits, args.width)
        with GraphDB.open(db_path, backend_options=options) as graph:
            baseline = _measure(
                graph, targets, targeted_enabled=False, use_batch_locators=False, repeats=args.repeats
            )
            targeted_single = _measure(
                graph, targets, targeted_enabled=True, use_batch_locators=False, repeats=args.repeats
            )
            targeted_batch = _measure(
                graph, targets, targeted_enabled=True, use_batch_locators=True, repeats=args.repeats
            )
    summary = {
        "backend": args.backend,
        "commits": args.commits,
        "commit_width": args.width,
        "baseline_full_commit": baseline,
        "targeted_get_version_at": targeted_single,
        "targeted_get_versions_at": targeted_batch,
        "decode_reduction_x": round(
            baseline["decoded_versions"] / max(targeted_single["decoded_versions"], 1), 1
        ),
        "speedup_single_x": round(
            baseline["median_ms"] / max(targeted_single["median_ms"], 1e-6), 2
        ),
        "speedup_batch_x": round(
            baseline["median_ms"] / max(targeted_batch["median_ms"], 1e-6), 2
        ),
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
