"""Measure fixed temporal version lookups as unrelated LMDB history grows."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import statistics
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from uuid import UUID

import gestaltdb
from gestaltdb.graphdb import GraphDB, Node
from gestaltdb.versioning import NodeVersionWrite

if __package__:
    from .temporal_decode_trace import trace_temporal_decodes
else:
    from temporal_decode_trace import trace_temporal_decodes


TARGET = "target"
MISSING = tuple(str(UUID(int=i)) for i in range(1, 5))
AUDIT_VALUE = "lookup-scaling"


def _seed(graph, commits, width):
    target = None
    for ordinal in range(commits):
        logical_ids = [f"filler-{ordinal}-{i}" for i in range(width)]
        if ordinal == 0:
            logical_ids[0] = TARGET
        commit = graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node(name, {"nested": {"values": [1, 2, 3]}}), (0, None))
            for name in logical_ids
        ], metadata={"probe": AUDIT_VALUE})
        if ordinal == 0:
            target = commit.versions[0]
    return target


def _scenario(root, commits, width, repeats):
    with TemporaryDirectory(dir=root, prefix="temporal-lookup-") as tmp:
        with GraphDB.create(
            Path(tmp) / "graph", backend="lmdb", serializer="json",
            backend_options={"map_size": 512 * 1024 * 1024},
        ) as graph:
            target = _seed(graph, commits, width)
            target_id = target.version_id

            def lookup(tx, keys):
                result = tx.temporal.get_versions_through_batch(keys, commits)
                return tuple(None if result[key] is None else result[key].version_id for key in keys)

            def logical(tx):
                return tuple(result.version_id for result in tx.temporal.iter_node_versions(TARGET))

            def history_then_audit(tx):
                version, = tx.temporal.iter_node_versions(TARGET)
                commit = tx.temporal.get_temporal_commit(version.commit_id)
                assert commit is not None
                return version.version_id, commit.metadata["probe"]

            cases = (
                ("version_hit", lambda tx: lookup(tx, (target_id,)), (target_id,)),
                ("version_miss", lambda tx: lookup(tx, MISSING[:1]), (None,)),
                ("version_four_misses", lambda tx: lookup(tx, MISSING), (None,) * 4),
                ("version_mixed", lambda tx: lookup(tx, (target_id, MISSING[0])), (target_id, None)),
                ("logical_history", logical, (target_id,)),
                ("history_then_audit", history_then_audit, (target_id, AUDIT_VALUE)),
            )
            rows = []
            for name, action, expected in cases:
                samples = []
                first_miss = None
                if name == "version_miss":
                    with graph.transaction() as tx, trace_temporal_decodes() as trace:
                        assert action(tx) == expected
                    first_miss = trace.report()
                for _ in range(repeats):
                    with graph.transaction() as tx:
                        start = perf_counter_ns()
                        actual = action(tx)
                        samples.append((perf_counter_ns() - start) / 1e6)
                        assert actual == expected
                with graph.transaction() as tx, trace_temporal_decodes() as trace:
                    assert action(tx) == expected
                rows.append({
                    "case": name,
                    "p50_ms": statistics.median(samples),
                    "p95_ms_nearest_rank": sorted(samples)[math.ceil(0.95 * repeats) - 1],
                    "fresh_transaction": trace.report(),
                    **({"first_miss": first_miss} if first_miss is not None else {}),
                })

            # Holding the same writer is a control, not the application path:
            # individual Synirmos write batches each open a fresh transaction.
            with graph.transaction() as tx:
                assert lookup(tx, MISSING[:1]) == (None,)
                with trace_temporal_decodes() as trace:
                    assert lookup(tx, MISSING[:1]) == (None,)
            return {
                "commits": commits, "versions_per_commit": width, "total_versions": commits * width,
                "cases": rows, "same_transaction_second_miss": trace.report(),
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--commits", type=int, nargs="+", default=[32, 128, 512, 1024])
    parser.add_argument("--widths", type=int, nargs="+", default=[1, 16, 64])
    parser.add_argument("--width-sweep-commits", type=int, default=128)
    parser.add_argument("--repeats", type=int, default=15)
    args = parser.parse_args()
    if min(*args.commits, *args.widths, args.width_sweep_commits, args.repeats) < 1:
        parser.error("sizes and repeats must be positive")
    scenarios = dict.fromkeys([(commits, 1) for commits in args.commits]
                              + [(args.width_sweep_commits, width) for width in args.widths])
    print(json.dumps({
        "repeats": args.repeats,
        "source": str(Path(gestaltdb.__file__).resolve()),
        "timing_boundary": "unwrapped lookup only, with a fresh LMDB writer transaction already open",
        "scenarios": [_scenario(args.scratch, commits, width, args.repeats) for commits, width in scenarios],
    }, indent=2))


if __name__ == "__main__":
    main()
