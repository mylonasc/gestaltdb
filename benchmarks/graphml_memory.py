"""Linux two-worker sidecar smoke test under a private data-segment limit."""

import json
from multiprocessing import get_context
from pathlib import Path
import resource
from tempfile import TemporaryDirectory

import numpy as np

from benchmarks.sampler import SyntheticGraph
from gestaltdb.sampling import SamplerEngine, SamplerSnapshot
from gestaltdb.sampling.sidecars import bind_features, feature_rows, open_features


def memory():
    fields = {}
    for line in Path('/proc/self/smaps_rollup').read_text().splitlines():
        if line.startswith(('Private_', 'Shared_', 'Pss:', 'Rss:')):
            key, value, _ = line.split()
            fields[key.rstrip(':')] = int(value)
    return fields


def worker(root, mapped, barrier, output):
    data = next(line for line in Path('/proc/self/status').read_text().splitlines()
                if line.startswith('VmData:'))
    limit = int(data.split()[1]) * 1024 + 32 * 1024**2
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    if soft != resource.RLIM_INFINITY and soft < limit:
        raise RuntimeError('worker data limit already below requested budget')
    resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))
    before = memory()
    snapshot = SamplerSnapshot.load(root / 'snapshot', mmap=mapped)
    table = open_features(snapshot, 'edge', root / 'edge.npy')
    engine = SamplerEngine(snapshot, seed=42)
    batch = engine.sample_subgraph([0, 1, 2], fanouts=[4])
    ids = batch.edge_ids_global
    np.testing.assert_array_equal(table[ids, 0], ids)
    barrier.wait(timeout=30)
    after = memory()
    barrier.wait(timeout=30)
    output.put(dict(mmap=mapped, before_kib=before, after_kib=after,
                    data_limit_bytes=limit, feature_bytes=table.nbytes, edges=len(ids)))


def main():
    ctx = get_context('spawn')
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        graph = SyntheticGraph(num_nodes=2048, num_edges=16384, num_relations=4, seed=42)
        snapshot = SamplerSnapshot.build(graph, root / 'snapshot')
        path = root / 'edge.npy'
        table = np.lib.format.open_memmap(path, mode='w+', dtype=np.float32,
                                          shape=(snapshot.num_edges, 1024))
        table[:, 0] = np.arange(snapshot.num_edges)
        table.flush()
        del table
        bind_features(snapshot, 'edge', path, rows=feature_rows(snapshot, 'edge'))
        results = []
        for mapped in (False, True):
            barrier = ctx.Barrier(2)
            output = ctx.Queue()
            workers = [ctx.Process(target=worker, args=(root, mapped, barrier, output))
                       for _ in range(2)]
            for process in workers:
                process.start()
            for process in workers:
                process.join()
            if any(process.exitcode != 0 for process in workers):
                raise RuntimeError('sidecar worker failed')
            results.extend(output.get(timeout=5) for _ in workers)
            output.close()
        print(json.dumps(dict(cache='warm after build and checksum scans',
                              extra_data_mib=32, workers=results), indent=2))


if __name__ == '__main__':
    main()
