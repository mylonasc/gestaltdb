# Single-GPU GraphML reference workload

Use a separate process per backend on a machine with one NVIDIA GPU (device
0), `nvidia-smi`, GestaltDB, Keras 3, `tf_gnns` and the selected GPU runtime.
Tested with Keras 3.14.1, tf_gnns 0.3.2, torch 2.12.0, TensorFlow 2.21.0 and
JAX 0.10.1. From the repository root:

```sh
KERAS_BACKEND=torch python -m benchmarks.graphml_backends --markdown torch.md > torch.json
KERAS_BACKEND=jax XLA_PYTHON_CLIENT_PREALLOCATE=false python -m benchmarks.graphml_backends --markdown jax.md > jax.json
KERAS_BACKEND=tensorflow TF_FORCE_GPU_ALLOW_GROWTH=true python -m benchmarks.graphml_backends --markdown tf.md > tf.json
```

If TensorFlow cannot find `nvvm/libdevice/libdevice.10.bc`, set
`XLA_FLAGS=--xla_gpu_cuda_data_dir=/path/to/cuda` to the directory containing
`nvvm`. Do this before starting Python.

The default workload draws 32 seed edges per step, fanout 8, on a synthetic
2,000-node, 20,000-edge graph with four relations (seed 42). Each draw is
padded to 640 nodes and 640 edges. A node-only `tf_gnns` SparseGCN and a
Keras edge-attributed message-passing network regress the first eight of
64 input channels. Only real nodes contribute to loss. The latter model
also gathers 16 edge channels. Compare edge checksums across backends,
not losses: initializers and numerical kernels differ.

Five warmup steps per model precede 100 measured steps. Times include
host dispatch, device placement with synchronization, then Keras training
through host loss retrieval. Keras `jit_compile=False` is explicit; this
is a portability check, not a tuned ranking. Device-wide busy samples every
100 ms include unrelated work and may be sparse or absent. Increase `--steps`
for utilization studies. JSON contains raw sample counts, versions and rates.
