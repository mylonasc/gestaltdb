"""Native LMDB probe comparing single-ID history loops vs batch lookup (GH #635)."""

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

from .temporal_decode_trace import trace_temporal_decodes


_LMDB_OPTIONS = {"map_size": 512 * 1024 * 1024}


def _backend_config(name: str) -> tuple[str, dict[str, object]]:
    if name == "pyrex-tx":
        return "pyrex", {"transactional": True}
    return "lmdb", dict(_LMDB_OPTIONS)


def _seed(path: Path, backend_name: str, commits: int, width: int) -> list[str]:
    backend, options = _backend_config(backend_name)
    existing: list[str] = []
    with GraphDB.create(
        path, backend=backend, serializer="json", backend_options=options
    ) as graph:
        for c in range(commits):
            writes = []
            for i in range(width):
                lid = f"node-{c}-{i}"
                existing.append(lid)
                writes.append(
                    NodeVersionWrite.assertion(
                        Node(lid, {"commit": c, "ordinal": i, "pad": "x" * 128}),
                        (0, None),
                    )
                )
            graph.temporal.commit_versions(writes)
    return existing


def _run_loop(tx: GraphDB, ids: list[str]) -> int:
    count = 0
    for lid in ids:
        for _ in tx.temporal.iter_node_versions(lid):
            count += 1
    return count


def _run_batch(tx: GraphDB, ids: list[str]) -> int:
    count = 0
    for _ in tx.temporal.iter_node_versions_batch(ids):
        count += 1
    return count


def _measure(graph: GraphDB, ids: list[str], *, batch: bool, repeats: int) -> dict[str, object]:
    runner = _run_batch if batch else _run_loop
    samples: list[float] = []
    expected_count = 0
    for _ in range(repeats):
        with graph.transaction() as tx:
            start = perf_counter_ns()
            expected_count = runner(tx, ids)
            samples.append((perf_counter_ns() - start) / 1e6)

    horizon_calls = 0
    orig_horizon = TemporalReader.system_horizon

    def count_horizon(reader, *args, **kwargs):
        nonlocal horizon_calls
        horizon_calls += 1
        return orig_horizon(reader, *args, **kwargs)

    with (
        patch.object(TemporalReader, "system_horizon", count_horizon),
        trace_temporal_decodes() as trace,
        graph.transaction() as tx,
    ):
        assert runner(tx, ids) == expected_count

    return {
        "mode": "batch" if batch else "single_loop",
        "requested_ids": len(ids),
        "matched_versions": expected_count,
        "median_ms": round(median(samples), 3),
        "system_horizon_calls": horizon_calls,
        "decoded_envelopes": trace.report()["decoded_envelopes"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("lmdb", "pyrex-tx"), default="lmdb")
    parser.add_argument("--commits", type=int, default=4)
    parser.add_argument("--width", type=int, default=1000)
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()

    _, options = _backend_config(args.backend)
    with TemporaryDirectory(dir=args.scratch) as root:
        db_path = Path(root) / "graph"
        existing = _seed(db_path, args.backend, args.commits, args.width)
        fresh_ids = [f"fresh-{i}" for i in range(args.batch_size)]
        existing_ids = existing[: args.batch_size]
        results = []
        with GraphDB.open(db_path, backend_options=options) as graph:
            for label, ids in (("fresh_ids", fresh_ids), ("existing_ids", existing_ids)):
                single = _measure(graph, ids, batch=False, repeats=args.repeats)
                batched = _measure(graph, ids, batch=True, repeats=args.repeats)
                speedup = round(single["median_ms"] / max(batched["median_ms"], 1e-6), 2)
                results.append({
                    "backend": args.backend,
                    "workload": label,
                    "commits": args.commits,
                    "commit_width": args.width,
                    "single_loop": single,
                    "batch": batched,
                    "speedup_x": speedup,
                })
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
