"""Compare Synirmos publication against two GestaltDB source trees (issue #89)."""

from __future__ import annotations

import argparse
import cProfile
from contextlib import ExitStack, contextmanager
from functools import wraps
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns, thread_time_ns
from unittest.mock import patch

if __package__:
    from .temporal_decode_trace import trace_temporal_decodes
else:
    from temporal_decode_trace import trace_temporal_decodes


@contextmanager
def publication_spans():
    """Attach synchronous boundary timings only to this benchmark worker.

    Every call still runs the original implementation once, with unchanged
    arguments and results. Inclusive spans can overlap; `wall - thread CPU`
    includes both blocking and scheduler waits and is not an I/O timer.
    """
    from gestaltdb._graph import temporal_indexes, temporal_reads, temporal_writes
    from gestaltdb.kvstores import LMDBTransactionStore
    from synirmos.staging import store as staging
    from synirmos.storage.backends import gestaltdb_writes

    totals: dict[str, list[int]] = {}
    phase = None

    with ExitStack() as patches:
        def instrument(owner, attr, label, *, static=False, active_phase=None):
            original = getattr(owner, attr)

            @wraps(original)
            def measured(*args, **kwargs):
                nonlocal phase
                name = label if isinstance(label, str) else label(*args, **kwargs)
                bucket = totals.setdefault(name, [0, 0, 0])
                previous_phase = phase
                if active_phase is not None:
                    phase = active_phase
                wall = perf_counter_ns()
                cpu = thread_time_ns()
                try:
                    return original(*args, **kwargs)
                finally:
                    bucket[2] += thread_time_ns() - cpu
                    bucket[1] += perf_counter_ns() - wall
                    bucket[0] += 1
                    phase = previous_phase

            patches.enter_context(patch.object(owner, attr, staticmethod(measured) if static else measured))

        instrument(gestaltdb_writes.GestaltGraphWriter, "write", "writer.write")
        instrument(gestaltdb_writes._Admission, "destination", "admission.destination")
        instrument(gestaltdb_writes._Admission, "audit", "admission.audit")
        instrument(staging.StagingStore, "stage", "staging.stage", active_phase="staging")
        instrument(staging.StagingStore, "review", "staging.review", active_phase="staging")
        instrument(staging.StagingStore, "_read_all", "staging.read_all")
        instrument(staging.StagingStore, "_rewrite", "staging.rewrite", active_phase="staging")
        instrument(staging, "_check_record", "staging.validate_row")
        instrument(temporal_writes.TemporalCommitter, "commit_direct", "temporal.commit")
        instrument(temporal_writes.TemporalCommitter, "version_id_exists", "temporal.version_id_exists")
        # Wrap the import used by the committer, not the original definition.
        instrument(temporal_writes, "reserve_temporal_sequence", "sequence.reserve", active_phase="sequence")
        instrument(os, "fsync", lambda *_a, **_kw: f"{phase}.fsync" if phase else "other.python_fsync")
        instrument(LMDBTransactionStore, "commit", "lmdb.transaction_commit")
        instrument(temporal_indexes, "ensure_temporal_indexes", "index.gate", active_phase="gate")
        instrument(temporal_indexes, "persist_index_state", "index.persist")
        instrument(temporal_indexes, "visibility_checksum", lambda *_a, **kw: (
            "index.checksum_publish" if kw.get("pending_marker") is not None
            else "index.checksum_gate" if phase == "gate" else "index.checksum_other"
        ))
        instrument(temporal_reads.TemporalReader, "system_horizon", "temporal.system_horizon")
        instrument(temporal_reads.TemporalReader, "get_commit_cached", "temporal.validate_commit")
        instrument(temporal_reads.TemporalReader, "decode_version", "temporal.decode_envelope")
        instrument(temporal_reads.TemporalReader, "copy_payload", "temporal.copy_payload", static=True)
        yield totals


def _load_synirmos_benchmark(checkout: Path):
    spec = spec_from_file_location("_synirmos_benchmark_reads", checkout / "scripts/benchmark_reads.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load Synirmos's scripts/benchmark_reads.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _worker(args):
    import gestaltdb
    import lmdb
    import synirmos

    if Path(gestaltdb.__file__).resolve().parent != (args.expect_source / "src/gestaltdb").resolve():
        raise RuntimeError(f"wrong GestaltDB import: {gestaltdb.__file__}")
    if Path(synirmos.__file__).resolve().parent != (args.synirmos / "src/synirmos").resolve():
        raise RuntimeError(f"wrong Synirmos import: {synirmos.__file__}")
    bench = _load_synirmos_benchmark(args.synirmos)
    profile = cProfile.Profile(timer=thread_time_ns, timeunit=1e-9) if args.mode == "cprofile" else None
    with TemporaryDirectory(dir=args.scratch, prefix="temporal-publish-") as tmp, ExitStack() as stack:
        spans = stack.enter_context(publication_spans()) if args.mode == "spans" else {}
        trace = stack.enter_context(trace_temporal_decodes(synirmos=True)) if args.mode == "decode" else None
        if profile is not None:
            stack.enter_context(profile)
        wall = perf_counter_ns()
        cpu = thread_time_ns()
        result = bench.publish_workload(Path(tmp), sentences=args.sentences)
        cpu = thread_time_ns() - cpu
        wall = perf_counter_ns() - wall
    if profile is not None:
        profile.dump_stats(str(args.profile_file))
    return {
        "gestaltdb_source": str(gestaltdb.__file__),
        "synirmos_source": str(synirmos.__file__),
        "python": sys.version.split()[0],
        "lmdb": lmdb.__version__,
        "sentences": args.sentences,
        "chunks": result["chunks"],
        "publications": result["publication_count"],
        "evidence_records": result["evidence_records"],
        "activation_id": result["activation_id"],
        "publish_s": result["publish_seconds"],  # identical timer boundary to benchmark_reads.py
        "workload_wall_s": wall / 1e9,
        "workload_cpu_s": cpu / 1e9,
        "workload_off_cpu_s": (wall - cpu) / 1e9,
        "profile_file": str(args.profile_file) if profile is not None else None,
        "decode_trace": trace.report() if trace is not None else None,
        "spans": {
            name: {"calls": count, "wall_s": elapsed / 1e9, "cpu_s": thread / 1e9,
                   "off_cpu_s": (elapsed - thread) / 1e9}
            for name, (count, elapsed, thread) in sorted(spans.items())
        },
    }


def _comparison(args):
    runs = []
    pairs = []
    for pair in range(1, args.pairs + 1):
        samples = {}
        order = ("baseline", "candidate") if pair % 2 else ("candidate", "baseline")
        for label in order:
            source = getattr(args, label).resolve()
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(source / "src"), str(args.synirmos / "src"))),
                       PYTHONHASHSEED="0")
            invocation = [sys.executable, str(Path(__file__).resolve()), "--expect-source", str(source),
                          "--synirmos", str(args.synirmos), "--sentences", str(args.sentences), "--mode", args.mode]
            if args.scratch:
                invocation.extend(["--scratch", str(args.scratch)])
            if args.mode == "cprofile":
                profile_file = args.profile_dir / f"pair-{pair}-{label}.prof"
                invocation.extend(["--profile-file", str(profile_file)])
            run = json.loads(subprocess.check_output(invocation, text=True, env=env))
            samples[label] = run
            runs.append({"pair": pair, "label": label, **run})
            print(f"pair {pair} {label}: {run['publish_s']:.3f}s publication", file=sys.stderr, flush=True)
        pairs.append({
            "pair": pair,
            **{k: samples["candidate"][k] - samples["baseline"][k]
               for k in ("publish_s", "workload_wall_s", "workload_cpu_s", "workload_off_cpu_s")},
        })

    equivalent = ("chunks", "publications", "evidence_records", "activation_id", "python", "lmdb")
    if any(any(run[k] != runs[0][k] for k in equivalent) for run in runs):
        raise RuntimeError("workload shape or runtime differed across runs")
    deltas = [pair["publish_s"] for pair in pairs]
    return {
        "mode": args.mode,
        "scratch": str(args.scratch) if args.scratch else None,
        "paired_publish_delta_s": deltas,
        "median_paired_publish_delta_s": statistics.median(deltas),
        "paired_deltas_s": pairs,
        "runs": runs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synirmos", type=Path, required=True, help="Synirmos checkout and benchmark source")
    parser.add_argument("--baseline", type=Path, help="baseline GestaltDB checkout")
    parser.add_argument("--candidate", type=Path, help="candidate GestaltDB checkout")
    parser.add_argument("--scratch", type=Path, help="place disposable databases on a chosen filesystem")
    parser.add_argument("--sentences", type=int, default=150)
    parser.add_argument("--pairs", type=int, default=2, help="fresh process/database per run; even pairs reverse order")
    parser.add_argument("--mode", choices=("plain", "spans", "cprofile", "decode"), default="plain")
    parser.add_argument("--profile-dir", type=Path, help="where to save per-worker .prof files in cprofile mode")
    parser.add_argument("--expect-source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--profile-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.synirmos = args.synirmos.resolve()
    if args.scratch is not None:
        args.scratch = args.scratch.resolve()
        if not args.scratch.is_dir():
            parser.error("--scratch must be an existing directory")
    if args.sentences < 1 or args.pairs < 1:
        parser.error("--sentences and --pairs must be positive")
    if args.expect_source is None:
        if args.baseline is None or args.candidate is None:
            parser.error("--baseline and --candidate are required")
        if args.mode == "cprofile":
            if args.profile_dir is None:
                parser.error("--profile-dir is required in cprofile mode")
            args.profile_dir = args.profile_dir.resolve()
            args.profile_dir.mkdir(parents=True, exist_ok=True)
    print(json.dumps(_worker(args) if args.expect_source else _comparison(args), indent=2))


if __name__ == "__main__":
    main()
