"""Run in a fresh process per KERAS_BACKEND (torch, jax, tensorflow).

Single CUDA GPU, tf_gnns and Keras 3 required. The fixed-capacity workload
uses one graph per optimizer step and excludes padded nodes from the loss.
"""

import argparse
from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter
import zlib

import numpy as np

from benchmarks.sampler import SyntheticGraph
from gestaltdb.sampling import SamplerEngine, SamplerSnapshot


def transfer(backend):
    if backend == 'jax':
        import jax
        gpu = jax.devices('gpu')[0]

        def move(arrays):
            return jax.block_until_ready(jax.device_put(arrays, gpu))
    elif backend == 'torch':
        import torch

        def move(arrays):
            result = {k: torch.from_numpy(v).cuda(non_blocking=True) for k, v in arrays.items()}
            torch.cuda.synchronize()
            return result
    else:
        import tensorflow as tf
        if not tf.config.list_physical_devices('GPU'):
            raise RuntimeError('TensorFlow requires a visible GPU')

        def move(arrays):
            with tf.device('/GPU:0'):
                result = {k: tf.convert_to_tensor(v) for k, v in arrays.items()}
                if not all('GPU' in v.device for v in result.values()):
                    raise RuntimeError('expected GPU-resident graph tensors')
                tf.test.experimental.sync_devices()
                return result
    return move


def build_model(kind):
    import keras
    from keras import ops
    from tf_gnns.models.gcn import SparseGCN

    class Reference(keras.Model):
        def __init__(self):
            super().__init__()
            if kind == 'gcn':
                self.gcn = SparseGCN(hidden_units=[32], output_units=8, dropout_rate=0.0)
            else:
                self.message = keras.layers.Dense(32, activation='relu')
                self.update = keras.layers.Dense(8)

        def build(self, input_shape):
            # Keras shape inference may substitute arbitrary integers for COO IDs.
            shapes = {key: shape[1:] for key, shape in input_shape.items()}
            if kind == 'gcn':
                self.gcn.build(shapes)
            else:
                width = shapes['nodes'][-1]
                self.message.build((None, 2 * width + shapes['edges'][-1]))
                self.update.build((None, width + 32))
            super().build(input_shape)

        def call(self, inputs, training=False):
            graph = {k: v[0] for k, v in inputs.items()}
            x, s, r = graph['nodes'], graph['senders'], graph['receivers']
            if kind == 'gcn':
                out = self.gcn(dict(nodes=x, senders=s, receivers=r), training=training)['nodes']
            else:
                pairs = [ops.take(x, s, axis=0), ops.take(x, r, axis=0), graph['edges']]
                messages = self.message(ops.concatenate(pairs, axis=1))
                accumulated = ops.segment_sum(messages, r, num_segments=x.shape[0])
                out = self.update(ops.concatenate([x, accumulated], axis=1))
            return ops.expand_dims(out, 0)

    model = Reference()
    model.compile(optimizer=keras.optimizers.SGD(0.001),
                  loss=keras.losses.MeanSquaredError(reduction='mean_with_sample_weight'),
                  jit_compile=False)
    return model


def measure(kind, snapshot, seeds, nodes, edges, args):
    move = transfer(os.environ['KERAS_BACKEND'])
    import keras
    keras.utils.set_random_seed(args.seed)
    model = build_model(kind)
    engine = SamplerEngine(snapshot, seed=args.seed)
    timings = []
    monitor = None
    count = checksum = 0
    try:
        for i, seed_edges in enumerate(seeds):
            if i == args.warmup:
                monitor = subprocess.Popen([
                    'nvidia-smi', '-i', '0', '--query-gpu=utilization.gpu',
                    '--format=csv,noheader,nounits', '--loop-ms=100',
                ], stdout=subprocess.PIPE, text=True)
            start = perf_counter()
            batch = engine.sample_subgraph(seed_edges, fanouts=[8])
            sampled = perf_counter()
            frame = batch.to_padded(max_nodes=640, max_edges=640)
            arrays = dict(senders=frame.senders.astype(np.int32), receivers=frame.receivers.astype(np.int32),
                          weights=frame.node_mask.astype(np.float32))
            prepared = perf_counter()
            arrays['nodes'] = frame.gather_nodes(nodes)
            if kind == 'mpnn':
                arrays['edges'] = frame.gather_edges(edges)
            gathered = perf_counter()
            tensors = move({k: v[None] for k, v in arrays.items()})
            transferred = perf_counter()
            weights = tensors.pop('weights')
            if i == 0:
                model(tensors)
            # Synthetic regression target from the input; train_on_batch returns host metrics.
            model.reset_metrics()
            loss = float(model.train_on_batch(tensors, tensors['nodes'][:, :, :8], sample_weight=weights))
            end = perf_counter()
            if not np.isfinite(loss):
                raise RuntimeError('nonfinite training loss')
            if i >= args.warmup:
                count += batch.n_edges
                checksum = zlib.crc32(batch.edge_ids_global, checksum)
                timings.append([sampled-start, prepared-sampled, gathered-prepared,
                                transferred-gathered, end-transferred, end-start])
    finally:
        if monitor is not None:
            monitor.terminate()
            output, _ = monitor.communicate()
    utilization = [int(line) for line in output.splitlines() if line.isdecimal()]
    columns = ['sample', 'prepare', 'gather', 'h2d', 'train', 'step']
    means = dict(zip(columns, np.mean(timings, axis=0) * 1000))
    return dict(model=kind, mean_ms=means, final_loss=loss, edges=count, checksum=checksum,
                steps_per_s=1000 / means['step'], sampled_edges_per_s=count * 1000 / (args.steps * means['sample']),
                gpu_samples=len(utilization), device_busy_percent=np.mean(utilization) if utilization else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--steps', type=int, default=100)
    parser.add_argument('--warmup', type=int, default=5)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--markdown', type=Path)
    args = parser.parse_args()
    backend = os.environ.get('KERAS_BACKEND')
    if backend not in ('torch', 'tensorflow', 'jax') or min(args.steps, args.warmup) < 1:
        parser.error('select KERAS_BACKEND=torch, tensorflow or jax and positive step counts')
    gpu = subprocess.check_output(['nvidia-smi', '-i', '0', '--query-gpu=name',
                                   '--format=csv,noheader'], text=True).strip()
    graph = SyntheticGraph(num_nodes=2000, num_edges=20000, num_relations=4, seed=args.seed)
    rng = np.random.default_rng(args.seed)
    with TemporaryDirectory() as tmp:
        snapshot = SamplerSnapshot.build(graph, Path(tmp) / 'snapshot')
        nodes = rng.random((snapshot.num_nodes, 64), dtype=np.float32)
        edges = rng.random((snapshot.num_edges, 16), dtype=np.float32)
        seeds = rng.integers(snapshot.num_edges, size=(args.steps + args.warmup, 32))
        results = [measure(kind, snapshot, seeds, nodes, edges, args) for kind in ('gcn', 'mpnn')]
    if results[0]['checksum'] != results[1]['checksum']:
        raise RuntimeError('model runs used different draws')
    print(json.dumps(dict(backend=backend, gpu=gpu, seed=args.seed, warmup=args.warmup, steps=args.steps,
                          versions={k: version(k) for k in (backend, 'keras', 'tf-gnns', 'numpy')},
                          runs=results), indent=2))
    if args.markdown:
        lines = [f'{backend} on {gpu}, {args.steps} steps (mean ms)', '',
                 '| model | sample | prepare | gather | H2D | train | step | device busy % |',
                 '|---|---:|---:|---:|---:|---:|---:|---:|']
        for result in results:
            times = ' | '.join(f'{v:.4f}' for v in result['mean_ms'].values())
            lines.append(f"| {result['model']} | {times} | {result['device_busy_percent']} |")
        args.markdown.write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
