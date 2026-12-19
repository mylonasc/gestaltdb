# GraphML-oriented improvements — #588

Reviewed against b3ea9d1. Target `integration/graphml-oriented-improvements`. Keep feature engineering external and framework dependencies optional. The revised scope below supersedes the original drafts.

## P0 — Tensor export and pinned staging (#120)

`sampling/batch.py` already exports NumPy, Arrow, PyG, DGL and tf_gnns batches with local COO and compact IDs. Audit copies, casts, contiguity and owner lifetime per converter before adding APIs.

- Measure bytes copied and synchronized step time on a named workload. Distinguish sharing CPU buffers from copying into pinned memory and transferring to GPU.
- Test contiguous int32/int64 COO and CSR, IDs and boolean masks. Evaluate existing array DLPack support with PyTorch, JAX and TensorFlow; document required copies and unsupported layouts.
- Gate new export paths and optional pinned pools on measured improvement. Test repeated draws, read-only memmaps, worker exit and delayed transfers; never recycle buffers before consumers finish.

## P0 — Extend AsyncBatchFeeder for finite training epochs

`sampling/feeder.py` already provides a bounded background queue, backpressure, context management and producer error forwarding. Extend it rather than adding another queue.

- Support ordered finite iteration, clean exhaustion and explicit cancellation. Verify early exit, full queues, blocked consumers and producer/consumer exceptions without hanging or losing errors. Document shutdown limits for non-cooperative producers.
- Bound queued and in-flight batches separately. Integrate optional staging when available under #120, respecting transfer completion.
- Compare synchronous and prefetched runs using the same seeded draws and simulated compute. Report overlap, step time and peak memory; require evidence before adding workers.

## P0 — Add fixed and bucketed padding with safe sink indices

`SampledSubgraphBatch` already has local endpoints, compact IDs and counts. Packed graph offsets and temporal masks do not provide static shapes.

- Opt into fixed capacities or configured buckets. Reserve a dummy node within capacity for padded endpoints. Emit valid `n_node`, `n_edge`, boolean `node_mask` and `edge_mask`; exclude dummy rows from sidecar gathers and losses.
- Raise on overflow by default; allow explicit spill to a larger bucket. Never silently truncate. Preserve existing unpadded behavior.
- Test empty, exact-fit and overflow cases, bounds and reduction parity including real node zero. Verify no retracing within a bucket after warmup using JAX JIT or torch.compile.

## P1 — Validate snapshot-bound node and edge feature sidecars

`sampling/snapshot.py` already supports RAM and memmap arrays, compact/external IDs and snapshot metadata. Sparse adjacency and mapped positive membership shipped (#428, #430). Partitioning and cache design remain in #121.

- Expose read-only ordered mappings for external feature rows. Bind sidecars to snapshot identity, format, row counts and ordered mapping checksums, reusing existing manifest data where sufficient. Compact IDs are snapshot-local; distinguish temporal edge versions.
- Reject stale, reordered or mismatched tables before gathering. Verify aligned node and edge gathers after reload and across workers, including repeated edge IDs across versions.
- Exercise RAM and mapped topology with disk-backed features under a constrained memory budget. Report private versus shared memory and cache conditions; identify any per-worker full copies.

## P2 — Extend message-flow blocks and benchmark single-GPU training

`LayeredSampleBatch.to_blocks` and `to_pyg_blocks` in `sampling/engine.py` already expose bipartite local COO, source/destination frames, edge IDs and relation IDs. Extend these and `benchmarks/sampler.py` rather than defining a competing schema.

- Document neighbor-to-input orientation and sidecar indexing. Add aligned optional temporal metadata, separate frame counts and applicable masks. Test duplicate draws, empty layers and temporal alignment. Property predicates (#118) are independent.
- Establish a synchronous baseline early for #120. Use fixed seeds, dataset and environment metadata, warmup and synchronized timings. Report edges/s, batches/s, node/edge gathers, host copies, H2D, model time, total step time and GPU utilization separately.
- Compare optimizations against that baseline. Exercise node-only and edge-attributed tf_gnns models with Keras 3 on JAX, PyTorch and TensorFlow where supported. Record unsupported combinations explicitly. Emit JSON and Markdown for regression comparisons.

---

# Original proposals (historical only)

These five feature request drafts are designed to evolve gestaltdb into a high-throughput single-machine, single-GPU substrate for graph ML frameworks (PyG, Jraph, DGL, and Keras 3 / tf_gnns), while intentionally keeping bespoke GNN feature engineering outside the core database.

Where applicable, these proposals build directly on existing tracked roadmap issues in mylonasc/gestaltdb (#118, #120, and #121).

Issue 1: Zero-Copy Tensor Export & Pinned-Memory Staging

Title: feat(sampler): add DLPack zero-copy export, contiguous CSR/COO output, and pinned-memory staging

Priority: P0

Related GitHub Issue: Builds on #120 (PropEnh-07)

Motivation

Even when SamplerSnapshot / SamplerEngine produces subgraphs quickly on CPU, single-GPU training loops typically stall when batches are marshaled through Python objects or unpinned NumPy arrays before host-to-device (H2D) transfer. Supporting zero-copy export across PyTorch, JAX, and TensorFlow keeps gestaltdb completely framework-agnostic while eliminating redundant host copies.

Proposed Scope

Add DLPack export for sampled subgraph index, ID, and mask buffers (int32 / int64 contiguous arrays).

Provide an optional pinned (page-locked) host-memory buffer pool for asynchronous H2D copies (non_blocking=True / CUDA streams).

Ensure CSR (indptr, indices) and COO (senders, receivers) outputs are contiguous and consistently typed so downstream runtimes do not need to re-index or cast on GPU.

Acceptance Criteria

Sampled batches export directly to PyTorch, JAX, and TensorFlow tensors via DLPack without intermediate Python list conversions or redundant host copies.

Optional pinned staging reuses preallocated buffers across steps with documented lifecycle and ownership semantics.

Unit tests verify shape, dtype, contiguity, and memory safety under repeated draws.

Non-Goals

Does not include GNN-specific feature transforms, normalization, or embedding lifecycle management.

Issue 2: Asynchronous Double-Buffered Prefetch Pipeline

Title: feat(sampler): add async double-buffered prefetch iterator for single-GPU training overlap

Priority: P0

Related GitHub Issue: Complements #120 and #121

Motivation

Synchronous sampling inside the training loop leaves the GPU idle during CPU graph traversal and batch assembly. A bounded background prefetcher overlaps CPU sampling for batch N+1 with GPU compute for batch N, which is essential for saturating a single GPU regardless of the downstream ML framework.

Proposed Scope

Implement a bounded ring-buffer / queue prefetcher driven by GIL-releasing or multi-worker background producers on top of SamplerSnapshot.

Integrate optional pinned-memory staging buffers so ready batches can be handed off directly to the training loop.

Provide clean backpressure, error propagation, and deterministic shutdown/cleanup (preventing zombie workers or unbounded RAM growth).

Acceptance Criteria

Background prefetch overlaps sampling latency with a simulated GPU step loop, demonstrating reduced end-to-end step time vs. synchronous iteration.

Memory stays bounded by the configured queue depth (prefetch_factor).

Graceful shutdown on early loop termination or exception.

Issue 3: Static-Shape / Bucketed Padding Mode with Safe Sink-Node Convention

Title: feat(sampler): support static-shape and bucketed padding with safe sink-node indexing and explicit masks

Priority: P0

Related GitHub Issue: Complements #120

Motivation

Variable node and edge counts per sampled batch trigger frequent recompilations in jax.jit and torch.compile, severely degrading throughput in compiled GNN runtimes (including Jraph and Keras 3 / tf_gnns). Naive zero-padding can also silently corrupt real node aggregations if padded edges default to index 0.

Proposed Scope

Add an optional padding mode to sampled subgraph outputs supporting:

Fixed-capacity padding (user-specified max_nodes, max_edges), or

Bucketed padding (e.g., rounding up to powers of 2 or configured bucket ceilings).

Enforce a safe sink-node convention: padded edges must point to a dedicated dummy sink-node index (e.g., max_nodes - 1) so segment reductions never pollute valid node states.

Emit explicit n_node and n_edge valid counts alongside boolean node_mask and edge_mask arrays.

Acceptance Criteria

Sampled batches conform to exact target/bucket shapes with valid sink-node dummy indices (no out-of-bounds scatter/gather and no corruption of index 0).

Overflow handling (when a draw exceeds max_nodes/max_edges) is explicit and configurable (raise, truncate, or spill to a larger bucket).

Verified with a minimal jax.jit / torch.compile loop showing zero per-batch recompilations within a bucket.

Issue 4: Memory-Mapped Out-of-Core Snapshots & Stable Node/Edge Sidecar ID Contract

Title: feat(snapshot): add mmap-backed CSR snapshots and stable node/edge ID mappings for external sidecar features

Priority: P1

Related GitHub Issue: Builds on #121 (PropEnh-08)

Motivation

Single-machine graphs frequently exceed VRAM and sometimes host RAM while fitting comfortably on local NVMe storage. In addition, GNN feature engineering is largely domain-specific and best kept in external columnar/tensor stores (e.g., Arrow, Polars, or mmap slabs). gestaltdb should keep topology compact and out-of-core while exposing stable node and edge ID mappings so external sidecar feature tables can join cleanly—supporting both node-centric models and edge-attributed MPNNs (graph_nets style).

Proposed Scope

Store snapshot CSR/CSC topology arrays in contiguous binary mmap-friendly files alongside the snapshot manifest.

Support keeping compact topology in RAM while external/large feature slabs remain disk-backed (or cached in a bounded read-only LRU cache).

Export stable, read-only mappings between canonical graph entity IDs and compact snapshot integer IDs for both nodes (0..N-1) and edges (0..E-1), with snapshot version/checksum metadata for staleness checks.

Ensure multi-worker read safety without duplicating the full snapshot in RAM per worker.

Acceptance Criteria

Snapshots larger than a constrained memory budget can be sampled via mmap without loading the entire dataset into heap memory.

External sidecar node and edge feature arrays indexed by snapshot IDs remain deterministically aligned across repeated reads and worker processes.

Snapshot manifest records version/checksum metadata to detect mismatched sidecar tables.

Non-Goals

Does not turn GraphDB into a feature store or embedding training engine; bespoke feature engineering stays external.

Issue 5: Minimal Subgraph / MFG Output Contract & Multi-Backend Reference Benchmark

Title: feat(bench): add minimal MFG/subgraph handoff schema (with optional edge metadata) and single-GPU benchmark

Priority: P2

Related GitHub Issue: Connects #118, #120, and #121

Motivation

Without an end-to-end benchmark, it is easy to optimize database internals when Python marshaling or H2D transfer is the dominant bottleneck. A minimal, documented subgraph/MFG (Message-Flow Graph) contract decouples gestaltdb from any single ML library, while using tf_gnns as a multi-backend reference consumer lets maintainers validate the contract across JAX, PyTorch, and TensorFlow through one shared interface.

Proposed Scope

Document and expose a minimal per-layer MFG / subgraph block output format containing:

Compact local topology (senders/receivers or CSR indptr/indices),

Global snapshot node IDs and edge IDs for external sidecar feature gathers,

Valid counts and optional masks (n_node, n_edge, node_mask, edge_mask),

Optional edge_type and timestamp array passthroughs (aligning with #118) so downstream frameworks can prototype heterogeneous and temporal MPNNs without extra DB complexity.

Add a reproducible single-machine benchmark script measuring:

Raw sampling throughput (edges/sec, batches/sec).

Sidecar node/edge feature gather + H2D transfer latency.

Step time and GPU utilization using tf_gnns (e.g., SparseGCN and a graph_nets-style edge-attributed MPNN block) as a multi-backend reference consumer across JAX, PyTorch, and TensorFlow.

Acceptance Criteria

Benchmark runs reproducibly on a single machine with fixed random seeds and reports separate timings for sampling, sidecar gather/transfer, and model step execution.

Outputs a JSON/Markdown summary suitable for tracking performance regressions across PRs.
