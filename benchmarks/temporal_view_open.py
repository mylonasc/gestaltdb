"""LMDB temporal view setup with fixed first/latest commits and unrelated history."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from gestaltdb._graph.temporal_keys import _TEMPORAL_COMMIT_PREFIX, _TEMPORAL_RECORD_PREFIX, _TEMPORAL_VISIBLE_PREFIX
from gestaltdb.graphdb import GraphDB, Node
from gestaltdb.kvstores import LMDBReadSnapshotStore
from gestaltdb.versioning import NodeVersionWrite

from .temporal_decode_trace import trace_temporal_decodes


def _open(graph, selection, expected):
    with graph.current_read_view(capture_provenance=False) as snapshot:
        start = perf_counter_ns()
        with snapshot.temporal.open_read_view(
            snapshot, manifest=snapshot.manifest, database_id=snapshot.database_id, valid_time=0, **selection,
        ) as view:
            elapsed = (perf_counter_ns() - start) / 1e6
            assert view.commit_horizon == expected
            return elapsed


def _count(graph, selection, expected):
    counters = Counter()
    get = LMDBReadSnapshotStore.get_metadata
    prefixes = {
        _TEMPORAL_COMMIT_PREFIX: "descriptor_reads",
        _TEMPORAL_VISIBLE_PREFIX: "marker_reads",
        _TEMPORAL_RECORD_PREFIX: "envelope_reads",
    }

    def read(store, key):
        for prefix, label in prefixes.items():
            if key.startswith(prefix):
                counters[label] += 1
                break
        return get(store, key)

    with patch.object(LMDBReadSnapshotStore, "get_metadata", read), trace_temporal_decodes() as trace:
        _open(graph, selection, expected)
    observed = trace.report()
    counters["commit_cache_lookups"] = sum(value["commit_reads"] for value in observed["visits_by_path"].values())
    counters["envelope_decodes"] = observed["decoded_envelopes"]
    return dict(counters)


def _write(graph, offset, width):
    return graph.temporal.commit_versions([
        NodeVersionWrite.assertion(Node(f"node-{offset}-{ordinal}", {"values": [1, 2, 3]}), (0, None))
        for ordinal in range(width)
    ])


def _scenario(path, commits, width, repeats):
    with GraphDB.create(path, backend="lmdb", serializer="json") as graph:
        first = _write(graph, 0, 1)
        for i in range(1, commits - 1):
            _write(graph, i, width)
        _write(graph, commits - 1, 1)
    for mode, selection in (
        ("latest", {}), ("through-first", {"through_commit": first.commit_id}),
        ("time-first", {"system_time": first.system_time}),
    ):
        expected = commits if mode == "latest" else first.commit_id
        # Each mode starts with a new handle. Count separately from timing.
        with GraphDB.open(path) as graph:
            first_ms = _open(graph, selection, expected)
            repeat_ms = median(_open(graph, selection, expected) for _ in range(repeats))
        with GraphDB.open(path) as graph:
            first_work = _count(graph, selection, expected)
            repeated_work = _count(graph, selection, expected)
        yield {
            "mode": mode, "commits": commits, "unrelated_commit_width": width,
            "first_ms": first_ms, "repeated_median_ms": repeat_ms,
            "first_work": first_work, "repeated_work": repeated_work,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commits", type=int, nargs="+", default=[32, 128, 1024])
    parser.add_argument("--widths", type=int, nargs="+", default=[1, 8, 16])
    parser.add_argument("--width-sweep-commits", type=int, default=128)
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    if min(*args.commits, args.width_sweep_commits) < 3 or min(*args.widths, args.repeats) < 1:
        parser.error("commit counts must be at least three; widths and repeats must be positive")
    fixtures = dict.fromkeys([(n, 1) for n in args.commits] + [(args.width_sweep_commits, w) for w in args.widths])
    with TemporaryDirectory(dir=args.scratch) as root:
        results = [row for n, w in fixtures for row in _scenario(Path(root) / f"{n}-{w}", n, w, args.repeats)]
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
