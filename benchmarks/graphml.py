"""Compare CPU sampling and sidecar gathers with simulated compute overlap."""

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import platform
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
import tracemalloc
import zlib

import numpy as np

from benchmarks.sampler import SyntheticGraph
from gestaltdb.sampling import AsyncBatchFeeder, SamplerEngine, SamplerSnapshot


def measure(snapshot, seeds, nodes, edges, seed, depth, compute_ms):
    engine = SamplerEngine(snapshot, seed=seed)
    sampling = gather = 0.0

    def batches():
        nonlocal sampling, gather
        for ids in seeds:
            start = perf_counter()
            batch = engine.sample_subgraph(ids, fanouts=[8])
            sampled = perf_counter()
            x = nodes[batch.node_ids_global]
            e = edges[batch.edge_ids_global]
            sampling += sampled - start
            gather += perf_counter() - sampled
            yield batch, x, e

    stream = batches()
    source = AsyncBatchFeeder(stream.__next__, max_prefetch=depth) if depth else nullcontext(stream)
    checksum = count = 0
    start = perf_counter()
    with source as epoch:
        for batch, x, e in epoch:
            count += len(e)
            for array in (batch.senders, batch.receivers, x, e):
                checksum = zlib.crc32(array, checksum)
            if compute_ms:
                sleep(compute_ms / 1000)
    elapsed = perf_counter() - start
    return dict(depth=depth, checksum=checksum, edges=count, sampling_s=sampling,
                gather_s=gather, wall_s=elapsed, step_ms=1000 * elapsed / len(seeds),
                batches_per_s=len(seeds) / elapsed, sampled_edges_per_s=count / sampling)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--steps', type=int, default=50)
    parser.add_argument('--depth', type=int, default=2)
    parser.add_argument('--compute-ms', type=float, default=2)
    args = parser.parse_args()
    if min(args.steps, args.depth) < 1 or not np.isfinite(args.compute_ms) or args.compute_ms < 0:
        parser.error('steps and depth must be positive; compute-ms must be finite and nonnegative')
    graph = SyntheticGraph(num_nodes=2000, num_edges=20000, num_relations=4, seed=args.seed)
    rng = np.random.default_rng(args.seed)
    with TemporaryDirectory() as tmp:
        snapshot = SamplerSnapshot.build(graph, Path(tmp) / 'snapshot')
        seeds = rng.integers(snapshot.num_edges, size=(args.steps, 32))
        nodes = rng.random((snapshot.num_nodes, 64), dtype=np.float32)
        edges = rng.random((snapshot.num_edges, 16), dtype=np.float32)
        results = []
        for depth in (0, args.depth):
            def run(rows):
                return measure(snapshot, rows, nodes, edges, args.seed, depth, args.compute_ms)

            run(seeds[:3])
            result = run(seeds)
            # Trace a separate pass to avoid distorting overlap timings.
            tracemalloc.start()
            try:
                run(seeds)
                result['peak_traced_bytes'] = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            results.append(result)
        if results[0]['checksum'] != results[1]['checksum']:
            raise RuntimeError('prefetch changed the sampled workload')
        print(json.dumps(dict(config=vars(args), python=platform.python_version(),
                              numpy=np.__version__, runs=results), indent=2))


if __name__ == '__main__':
    main()
