"""Synchronized tf_gnns SparseGCN training and PyTorch host handoff audit.

Run with KERAS_BACKEND=torch in a CUDA environment with tf_gnns and Keras 3.
Each variant replays the same seeds and model initialization. Synchronization
is deliberate: this measures individual stages, not pipelined throughput.
"""

import argparse
from importlib.metadata import version
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np

from benchmarks.sampler import SyntheticGraph
from gestaltdb.sampling import SamplerEngine, SamplerSnapshot


def run(snapshot, seeds, nodes, edges, args, mode):
    import keras
    import torch
    from tf_gnns.models.gcn import SparseGCN

    keras.utils.set_random_seed(args.seed)
    engine = SamplerEngine(snapshot, seed=args.seed)
    model = SparseGCN(hidden_units=[32], output_units=8, dropout_rate=0.0)
    pool = {}
    times = []
    total_edges = payload = 0
    for i, ids in enumerate(seeds):
        start = perf_counter()
        batch = engine.sample_subgraph(ids, fanouts=[8])
        sampled = perf_counter()
        arrays = dict(nodes=nodes[batch.node_ids_global], senders=batch.senders,
                      receivers=batch.receivers, edge_weights=edges[batch.edge_ids_global])
        gathered = perf_counter()
        if mode == 'dlpack':
            host = {key: torch.from_dlpack(a) for key, a in arrays.items()}
        else:
            host = {key: torch.from_numpy(a) for key, a in arrays.items()}
        if any(t.data_ptr() != arrays[k].ctypes.data for k, t in host.items()):
            raise RuntimeError('unexpected host copy')
        if mode == 'pinned':
            # Previous step is fully synchronized before this slot is reused.
            for key, tensor in host.items():
                if key not in pool or pool[key].numel() < tensor.numel():
                    pool[key] = torch.empty(2 * tensor.numel(), dtype=tensor.dtype, pin_memory=True)
                host[key] = pool[key][:tensor.numel()].view_as(tensor).copy_(tensor)
        staged = perf_counter()
        inputs = {key: t.to('cuda', non_blocking=True) for key, t in host.items()}
        torch.cuda.synchronize()
        transferred = perf_counter()
        if i == 0:
            model(inputs)
            model.to('cuda')
            optimizer = torch.optim.SGD(model.parameters(), lr=0.001)
        optimizer.zero_grad(set_to_none=True)
        logits = model(inputs, training=True)['nodes']
        if not logits.is_cuda:
            raise RuntimeError('model output is not on CUDA')
        loss = logits.square().mean()
        loss.backward()
        optimizer.step()
        torch.cuda.synchronize()
        end = perf_counter()
        if i >= args.warmup:
            times.append([sampled-start, gathered-sampled, staged-gathered,
                          transferred-staged, end-transferred, end-start])
            total_edges += batch.n_edges
            payload += sum(a.nbytes for a in arrays.values())
    if not torch.isfinite(loss):
        raise RuntimeError('nonfinite training loss')
    names = ['sample', 'gather', 'host', 'h2d', 'train', 'step']
    means = dict(zip(names, np.mean(times, axis=0) * 1000))
    return dict(mode=mode, mean_ms=means, edges=total_edges, h2d_bytes=payload,
                staging_bytes=payload if mode == 'pinned' else 0,
                sampled_edges_per_s=total_edges * 1000 / (args.steps * means['sample']),
                steps_per_s=1000 / means['step'], final_loss=loss.item())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--steps', type=int, default=50)
    parser.add_argument('--warmup', type=int, default=5)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--markdown', type=Path)
    args = parser.parse_args()
    if min(args.steps, args.warmup) < 1:
        parser.error('steps and warmup must be positive')
    os.environ.setdefault('KERAS_BACKEND', 'torch')
    import keras
    import torch
    if keras.backend.backend() != 'torch' or not torch.cuda.is_available():
        parser.error('requires KERAS_BACKEND=torch and a CUDA device')
    graph = SyntheticGraph(num_nodes=2000, num_edges=20000, num_relations=4, seed=args.seed)
    rng = np.random.default_rng(args.seed)
    with TemporaryDirectory() as tmp:
        snapshot = SamplerSnapshot.build(graph, Path(tmp) / 'snapshot')
        nodes = rng.random((snapshot.num_nodes, 64), dtype=np.float32)
        edges = rng.random(snapshot.num_edges, dtype=np.float32)
        seeds = rng.integers(snapshot.num_edges, size=(args.steps + args.warmup, 32))
        runs = [run(snapshot, seeds, nodes, edges, args, mode)
                for mode in ('numpy', 'dlpack', 'pinned')]
    for result in runs[1:]:
        if result['edges'] != runs[0]['edges'] or not np.isclose(result['final_loss'], runs[0]['final_loss']):
            raise RuntimeError('training replay diverged')
    report = dict(gpu=torch.cuda.get_device_name(), torch=torch.__version__, keras=keras.__version__,
                  tf_gnns=version('tf-gnns'), seed=args.seed, warmup=args.warmup, steps=args.steps,
                  runs=runs)
    print(json.dumps(report, indent=2))
    if args.markdown:
        lines = [f"SparseGCN on {report['gpu']} (mean milliseconds, {args.steps} steps)", '',
                 '| mode | sample | gather | host | H2D | train | step |',
                 '|---|---:|---:|---:|---:|---:|---:|']
        for result in runs:
            row = ' | '.join(f'{ms:.4f}' for ms in result['mean_ms'].values())
            lines.append(f"| {result['mode']} | {row} |")
        args.markdown.write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
