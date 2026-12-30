"""Time metadata on a correction whose supersession targets share a wide commit."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from gestaltdb.graphdb import GraphDB, Node
from gestaltdb.versioning import NodeVersionWrite, VersionOperation

from .temporal_decode_trace import trace_temporal_decodes
from .temporal_lookup_scaling import MISSING


def _run(width: int, targets: int, repeats: int) -> dict:
    with TemporaryDirectory() as tmp, GraphDB.create(Path(tmp) / "graph", backend="lmdb", serializer="json") as graph:
        seed = graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node(f"n{i}"), (0, None)) for i in range(width)
        ])
        correction = graph.temporal.commit_versions([
            NodeVersionWrite(VersionOperation.CORRECT, v.logical_id, (0, None),
                             node=Node(v.logical_id), supersedes_version_id=v.version_id)
            for v in seed.versions[:targets]
        ], metadata={"probe": "linked"})
        with graph.transaction() as tx:
            assert tx.temporal.get_versions_through_batch(MISSING[:1], correction.commit_id)[MISSING[0]] is None
        samples = []
        for _ in range(repeats):
            with graph.transaction() as tx:
                start = perf_counter_ns()
                data = tx.temporal.get_temporal_commit_metadata(correction.commit_id)
                samples.append((perf_counter_ns() - start) / 1e6)
                assert data == {"probe": "linked"}
        with graph.transaction() as tx, trace_temporal_decodes() as trace:
            assert tx.temporal.get_temporal_commit_metadata(correction.commit_id) == {"probe": "linked"}
        work = trace.report()
        return {
            "width": width, "targets": targets, "median_ms": median(samples),
            "decoded_envelopes": work["decoded_envelopes"],
            "target_envelope_reads": sum(work["lookup_envelope_reads"].values()),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--widths", type=int, nargs="+", default=[128, 2240])
    parser.add_argument("--targets", type=int, default=2)
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()
    if min(args.targets, args.repeats) < 1 or min(args.widths) < args.targets:
        parser.error("require positive targets and repeats, and at least that many versions in each commit")
    print(json.dumps([_run(width, args.targets, args.repeats) for width in args.widths], indent=2))


if __name__ == "__main__":
    main()
