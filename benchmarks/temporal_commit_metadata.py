"""Measure metadata-only commit reads after a same-scope history lookup (GH #616)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from gestaltdb.graphdb import GraphDB

from .temporal_decode_trace import trace_temporal_decodes
from .temporal_lookup_scaling import AUDIT_VALUE, TARGET, _seed


def _measure(graph, target, *, pinned, primed, repeats):
    def open_scope():
        if pinned:
            return graph.current_read_view(capture_provenance=False)
        return graph.transaction()

    def prepare(scoped):
        if primed:
            version, = scoped.temporal.iter_node_versions(TARGET)
            assert version.version_id == target.version_id

    def metadata(scoped):
        commit = scoped.temporal.get_commit_cached(target.commit_id)
        return None if commit is None else commit.metadata["probe"]

    samples = []
    for _ in range(repeats):
        with open_scope() as scoped:
            prepare(scoped)
            start = perf_counter_ns()
            value = metadata(scoped)
            samples.append((perf_counter_ns() - start) / 1e6)
            assert value == AUDIT_VALUE
    with open_scope() as scoped:
        prepare(scoped)
        with trace_temporal_decodes() as trace:
            assert metadata(scoped) == AUDIT_VALUE
    return {
        "scope": "snapshot" if pinned else "writer",
        "history_primed": primed,
        "median_ms": median(samples),
        "decoded_envelopes": trace.report()["decoded_envelopes"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--widths", type=int, nargs="+", default=[1, 128, 2240])
    parser.add_argument("--repeats", type=int, default=9)
    args = parser.parse_args()
    if min(*args.widths, args.repeats) < 1:
        parser.error("widths and repeats must be positive")
    results = []
    for width in args.widths:
        with (
            TemporaryDirectory() as tmp,
            GraphDB.create(Path(tmp) / "graph", backend="lmdb", serializer="json") as graph,
        ):
            target = _seed(graph, 1, width)
            for pinned in (True, False):
                for primed in (False, True):
                    result = _measure(graph, target, pinned=pinned, primed=primed, repeats=args.repeats)
                    results.append({"commit_width": width, **result})
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
