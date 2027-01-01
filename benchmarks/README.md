# GestaltDB Benchmarking Suite

This directory contains the modular benchmarking and profiling suite for GestaltDB. It includes microbenchmarks, multi-dimensional matrix runners, LSM compaction stress tests, GNN sampler comparisons, embedded and external database shootouts, parameter tuning sweeps, and profile breakdown tools.

---

## Directory Layout

```
benchmarks/
├── README.md               # This documentation
├── __init__.py             # Package declaration
├── __main__.py             # Module entry point (`python -m benchmarks`)
├── cli.py                  # Unified CLI dispatcher
│
├── common/                 # Reusable building blocks and shared logic
│   ├── __init__.py         # Re-exports common helpers
│   ├── timing.py           # Wall-clock timers, reservoir sampling, CPU affinity
│   ├── datasets.py         # Deterministic graph generators (synthetic, star, typed path)
│   ├── storage.py          # Backend opening, serializer factories, dependency checks
│   ├── reporting.py        # Base row builders, rate metrics, CSV/JSONL result writers
│   └── workloads.py        # GestaltDB traversal and query implementations
│
├── quick.py                # Single-run ingestion & sampling microbenchmark
├── matrix.py               # Matrix runner across backends, sizes, cores, and ingest modes
├── compaction.py           # LSM overwrite & compaction pressure benchmark
├── sampler.py              # SamplerEngine array sampler vs baseline graph traversal
├── temporal.py             # Temporal storage/query/sampling/reasoning hardening smoke
├── pyrex_point_reads.py     # Native/adapter/decoded warmed reads across PyRex versions
├── ontology.py             # Isolated ontology solvers, staged costs and footprint
├── embedded.py             # Embedded graph databases: GestaltDB vs LatticeDB vs LadybugDB
├── external.py             # External graph databases: GestaltDB vs Neo4j, Memgraph, ArcadeDB, AGE
├── arcadedb.py             # Focused comparison between GestaltDB and ArcadeDB embedded
├── tuning.py               # RocksDB tuning parameter sweep
├── profiling.py            # Ingestion phase bottleneck breakdown with cProfile
└── plotting.py             # SVG visualization generator for benchmark summaries
```

---

## Installation & Requirements

Install GestaltDB with the dependencies required for your benchmarking target:

```bash
# Core backends and fast columnar ingestion (RocksDB, LevelDB, Arrow, Polars)
uv sync --extra fast-ingest --extra rocksdb --extra leveldb

# External graph database engines (Neo4j, Memgraph, ArcadeDB, Apache AGE)
uv sync --extra external-bench

# Everything needed for development and benchmarks
uv sync --extra all
```

---

## Running Benchmarks

For PyRex point-read regressions, run the standalone module in isolated
dependency environments and alternate versions across fresh processes:

```bash
python -m benchmarks.pyrex_point_reads --cpu 2 > reads.json
```

It checks native, store-adapter and decoded graph reads before timing and
reports every sample for both default and transactional PyRex. CPU pinning
is optional; choose an allowed CPU. See `docs/performance.rst` for methodology
and recorded results. This warmed-hit probe does not measure cold-cache IO,
Cypher, ingestion or concurrent throughput, and correctness tests impose no
wall-clock performance threshold.

### Synirmos temporal publication regression probe

[`temporal_publication_probe.py`](temporal_publication_probe.py) runs just the
publication phase of Synirmos's `scripts/benchmark_reads.py` (Synirmos #89).
Use a Synirmos checkout with that script and its normal LMDB-enabled Python
environment. Point `BASELINE` at a clean GestaltDB checkout or source archive
(for v0.18.1, `2c4b7aa`) and run from the candidate GestaltDB checkout:

```bash
probe=("$SYNIRMOS/.venv/bin/python" benchmarks/temporal_publication_probe.py
       --synirmos "$SYNIRMOS" --baseline "$BASELINE" --candidate "$PWD"
       --scratch /tmp/opencode)
"${probe[@]}" --pairs 3 > publication-plain.json
"${probe[@]}" --pairs 2 --sentences 75 --mode spans > publication-spans.json
"${probe[@]}" --pairs 1 --sentences 25 --mode cprofile \
    --profile-dir /tmp/opencode/temporal-publication-prof > publication-profile.json
```

- **Plain** uses Synirmos's original publication timer and also reports worker
  wall and thread CPU time around the whole workload. It alternates baseline
  and candidate across fresh processes and databases and checks that the
  corpus and runtime match. Keep both builds on the same filesystem with no
  competing benchmarks. `paired_deltas_s` is candidate minus baseline, so
  positive means slower. Use `--sentences 8 --pairs 1` for a smoke run.
- **Spans** attaches temporary wrappers to the actual Synirmos writer and
  staging store, GestaltDB temporal internals, and LMDB transaction commits.
  Read the call counts alongside CPU and wall time. Staging row validation,
  destination admission, visibility checks, copies, sequence `fsync`, staging
  `fsync`, and LMDB commit are separate measurements. Spans include nested
  work and must not be added together. Wall minus thread CPU time includes
  scheduler waits; it is not a direct measure of disk latency.
- **cProfile** writes thread-CPU call graphs. Open a `.prof` file with
  `python -m pstats FILE`; start with `sort cumulative` and `stats 25`, then use
  `callers` to find the source of an expensive call. Profiled wall time is not
  comparable to plain wall time. Use the profile to identify work and rerun
  plain mode to verify its impact.

Nothing changes the durability settings or skips validation. An optional
matched run on a RAM-backed filesystem (e.g. `--scratch /dev/shm` on Linux)
can help distinguish storage waits from CPU work but is not representative of
durable production writes. For a suspected slowdown, first see whether it
survives reversing run order; then check whether it is in CPU time or waits
and whether the operation counts changed. All databases and staging files are
disposable.

**Investigation run (2026-12-26).** With Synirmos `bd69703`, the first
full-benchmark comparison suggested a 4.49 s publication slowdown. The
publication-only probe on ext4, pinned to one CPU, did not reproduce it:
150-chunk baseline → candidate was 41.648 → 39.848 s in baseline-first order
and 42.011 → 40.233 s in candidate-first order. Mean worker thread CPU time
fell from 40.56 to 38.83 s, accounting for nearly all the improvement.

At 75 chunks the instrumented runs still did 98,716 native envelope decodes
and 8,625 Synirmos staging-row validations on both builds. Calls to
`copy_payload` fell from 22,000 to 17,936. Commit and sync counts did not
change. Staging rereads the complete ledger from `stage`, `review`, and
`find`; temporal commit validation and staging rereads were much larger costs
than visibility checks on this write workload. Neither the original cause
of the one-off 4.49 s delta nor performance on other workloads can be inferred
from these runs.

### Where publication repeatedly decodes history

Use `decode` mode to count distinct and repeated envelopes by call path on the
Synirmos workload. The native lookup probe needs only GestaltDB and LMDB:

```bash
"${probe[@]}" --pairs 1 --sentences 75 --mode decode > publication-decodes.json
python benchmarks/temporal_lookup_scaling.py --scratch /tmp/opencode > lookup-scaling.json
```

`decode` traces one disposable database per worker, counts a decoded envelope
by commit and ordinal, and records the original lookup results. It saves no
payloads; use it for work counts, not wall-clock comparisons. The native
probe sweeps commit count separately from versions per commit. It keeps one
version in the target's history and times only the lookup in each already-open
LMDB writer transaction, separately from the traced run. Its same-transaction
control shows whether the bounded decode cache saves decoding on a repeat;
even when it does, the miss path still visits the entire prefix.

**Diagnosis:** In Synirmos `bd69703`, writer `_fresh` batch-checks incoming
version IDs for retries. A miss in the derived version index does not prove
absence: GestaltDB `TemporalReader._get_versions_through_batch` scans the
canonical commit prefix to distinguish a new ID from an omitted index entry.
It does one scan per batch, not per ID. All 609 queried IDs in the 75-chunk
trace were new. On both builds, that path accounted for **80,026 / 98,716**
envelope decodes. On the 150-chunk candidate it accounted for
**317,767 / 359,275**; 303 batches visited 46,056 historical commits in total.
Separate write transactions get separate decode caches.

On the native probe (small JSON payloads, RAM-backed scratch), a single miss
in a fresh transaction decoded 32 → 1,024 envelopes and went from about
1.2 → 65 ms median as unrelated history grew from 32 to 1,024 one-version
commits. At a fixed 128 commits, going from 1 to 64 versions per commit
increased miss work from 128 to 8,192 decodes. A batch of four misses, or a
batch with both a hit and a miss, still does one prefix scan. The secondary
application cost is endpoint audit loading: 76 full reads of one 224-version
commit added 17,024 decodes at 75 chunks. The native `history_then_audit`
control showed an extra decode of that commit before #616: the two reads
requested different supersession-validation modes backed by separate entries.

Do not replace a missing locator with an authoritative “not found.” The
omitted-locator test in `tests/test_temporal_batched_resolution.py` requires
fail-closed behavior. A useful first change to benchmark is amortizing new-ID
admission across larger compatible batches, with unchanged retry and
publication semantics. Evaluate any new durable lookup structure separately
against omission, rebuild, recovery, and write-amplification tests. A
metadata-only audit handoff is a separate, smaller optimization.

**#627: commit-cache accounting.** Before this change, every newly decoded
commit walked all retained entries to recalculate the serialized byte total.
The cache now updates that total on insertion, FIFO eviction, and
invalidation, with unchanged scope, limits, and validation. Against v0.18.2,
a focused LMDB rerun (15 samples, RAM-backed scratch) measured a median miss
of 64.1 → 37.5 ms at 1,024 one-version commits and 180.2 → 171.4 ms at 128
commits with 64 versions each. Decode counts were unchanged. One paired
75-chunk Synirmos run moved from 12.18 to 12.02 s. The canonical history scan
still scales with the number and width of commits.

### Bounded reuse for verified writer misses (#627, experimental)

```bash
for flag in 0 1; do
  GESTALTDB_EXPERIMENTAL_TEMPORAL_CATALOG=$flag uv run --extra lmdb \
    python benchmarks/temporal_lookup_scaling.py --scratch /tmp/opencode \
    --commits 32 128 1024 4352 --widths 1 64 --repeats 5 > "admission-$flag.json"
done
```

The experiment is off by default. It only applies to strict misses with usable
indexes in stock-JSON LMDB writer transactions. It remembers version IDs and
record digests from successful canonical validation, not negative results or
index coverage. Every warm miss still rechecks the current snapshot's markers,
descriptors, and envelopes. A changed descriptor takes the full path. A missing
derived locator is still not evidence of absence.

Each handle retains at most 4,096 catalogs and 8 MiB of accounted retained
objects (not an RSS bound). When full, it keeps existing entries rather than
evicting entries needed early in the next ascending scan. Uncached commits
continue to decode normally. The benchmark reports first vs. warm decode work,
strict-miss commit visits, LMDB envelope reads, and accounted catalog bytes.
This does not make lookups independent of history or change publication/rebuild.

In a five-sample local comparison, a warm miss at 1,024 one-version commits
went from 32.7 to 2.2 ms and from 1,024 decodes to zero. Above the catalog cap,
4,352 one-version commits went from 140.8 to 16.9 ms and from 4,352 to 256
decodes. The 1,024-commit check still visited 1,024 commits and read 1,024
envelopes, with 591 KiB of accounted catalog objects. A mixed indexed hit and
miss at that size went from 32.8 to 2.3 ms and still decoded the hit.

In one instrumented 24-file Synirmos replay, retry checks went from 3.74 to
0.42 s, but total time only fell from 22.76 to 21.77 s. Some decodes moved to
destination checks, because the faster miss scan no longer preloads those
commits into the transaction's decoded cache. This is a one-pair diagnostic,
not a release performance claim.

The same effect persisted on a 120-file replay with #616 and Synirmos #251:
retry checks went from 41.85 to 2.93 s, while destination checks increased
from 9.13 to 23.67 s. Total instrumented time went from 130.01 to 105.12 s.
The runs agreed on repository commit, graph summary and counts, index readiness,
gaps, and captured blobs. This was one bounded pair, not a production speedup.

Targeted writer reads reuse the same bounded proof. They recheck all current
envelopes but decode only the selected version. The metadata-only accessor
can use the proof when a commit has no supersession links; with links, it falls
back to a normal validated commit read. In a focused 2,240-version commit probe
after a prior strict miss, a fresh writer's single version plus metadata read
went from 2,240 to one envelope decode (38.8 to 4.1 ms median of seven).

In one additional run of that 120-file fixture with Synirmos calling the
metadata-only accessor for write admission, destination checks fell from
23.67 to 17.36 s versus the catalog-only arm. Commit-metadata checks rose from
19.20 to 26.73 s (partly inside destination checks; do not sum the stages).
Total time went from 105.12 to 109.94 s, with essentially the same envelope
decode count (1,408,223 vs. 1,408,528). The graph summary, counts, index readiness,
gaps, and captured blobs still agreed. Keep both alternatives experimental;
this run does not justify shipping the targeted extension or enabling it by
default. Measure the supersession metadata fallback before further changes.

The targeted arm did 108,592 additional decodes inside write-side audit
metadata reads versus catalog-only: 82,880 in nested supersession-target
lookups and 25,712 in the metadata read itself. An indexed
target lookup was decoding its whole containing commit after the selected
destination read stopped populating that commit's decoded cache.

```bash
GESTALTDB_EXPERIMENTAL_TEMPORAL_CATALOG=1 uv run --extra lmdb \
  python -m benchmarks.temporal_linked_metadata
```

For two correction links pointing into one 2,240-version commit, the grouped
experiment went from 2,242 to four decodes and from 35.0 to 2.1 ms median of
seven. It still reads all 2,240 target-commit envelopes once per batch. It
validates the selected records against the index, preserves missing-locator
fallback, and uses full validation for groups over the selected-read limits.

The grouped arm of the same 120-file instrumented replay finished in 95.09 s,
compared with 109.94 s for the prior targeted arm and 105.12 s for catalog-only.
Versus the prior targeted arm, native decodes fell from 1,408,528 to 1,138,344;
destination checks fell from 17.36 to 13.09 s, and metadata checks from 26.73
to 22.11 s (nested stages). Summary, graph counts, gaps, index readiness, and
captured blobs matched the off arm. Keep the experiment opt-in and confirm
with repeated uninstrumented replays before making a release claim.

After #630 merged, two uninstrumented pairs kept the same GestaltDB and
Synirmos source in both arms and toggled only the catalog flag. Each pair
used fresh LMDB workspaces on one pinned CPU; the other pair reversed the
order on another physical core. Using `repo_graph_explorer.build` with
`max_files=120` and `commits=0` against Synirmos checkout `bfe23891`, the
off/on wall times were 108.86/68.76 s and 107.73/72.27 s. Both used the
explorer from `223db0d`, Synirmos `97c2b30`, and the local adaptation of
write admission to the metadata-only accessor. Graph counts and summary,
index readiness, gaps, and captured blobs matched in all four runs. This
measures one workload with the integration, not a general release speedup.

### Native LMDB / transactional PyRex batch logical-history lookup (#635)

```bash
uv run --extra lmdb python -m benchmarks.temporal_batch_history \
  --backend lmdb --commits 4 --width 2000 --batch-size 2000 --repeats 3
uv run --extra rocksdb python -m benchmarks.temporal_batch_history \
  --backend pyrex-tx --commits 4 --width 1000 --batch-size 1000 --repeats 3
```

Compares per-ID `iter_node_versions(lid)` loops against
`iter_node_versions_batch(ids)` inside one writer transaction for fresh IDs and
existing IDs across wide commits. Local 3-repeat medians:
- LMDB (`4×2,000`, `2,000` IDs): `fresh_ids` `3,785.05 → 36.91 ms` (102.6×);
  `existing_ids` `7,526.03 → 85.14 ms` (88.4×); `system_horizon` `2,000 → 1`.
- Transactional PyRex/RocksDB (`4×1,000`, `1,000` IDs): `fresh_ids`
  `2,131.87 → 21.23 ms` (100.4×); `existing_ids` `4,187.64 → 41.67 ms`
  (100.5×); `system_horizon` `1,000 → 1`.

### Native LMDB / transactional PyRex read-snapshot targeted version decode (#636)

```bash
uv run --extra lmdb python -m benchmarks.temporal_snapshot_targeted_reads \
  --backend lmdb --commits 16 --width 2000 --repeats 5
uv run --extra rocksdb python -m benchmarks.temporal_snapshot_targeted_reads \
  --backend pyrex-tx --commits 16 --width 2000 --repeats 5
```

Measures warm pinned `GraphReadView` hydration of 64 targeted locators plus 16
commit-metadata reads across 16 wide commits (2,000 versions each), comparing
full-commit fallback against targeted snapshot decoding. Local 5-repeat medians:
- LMDB: `497.09 → 27.13 ms` (18.3× `get_version_at`, 18.5× `get_versions_at`),
  `decode_version` `30,000 → 60` (500×), `commit_cache` `16 → 1`.
- Transactional PyRex/RocksDB: `537.71 → 27.45 ms` (19.6× `get_version_at`,
  19.8× `get_versions_at`), `decode_version` `30,000 → 60` (500×),
  `commit_cache` `16 → 1`.

### Native LMDB / transactional PyRex temporal view setup (#630)

```bash
uv run --extra lmdb python -m benchmarks.temporal_view_open --scratch /tmp/opencode
```

The probe varies the number and width of unrelated commits independently,
holding the first and latest commits at one version each. It reports the first
open and median repeated fresh opens for latest, explicit historical, and
system-time selections. A separate pass counts descriptor, marker, and envelope
reads, commit-cache lookups, and envelope decodes. It excludes opening the
backend snapshot itself and any queries run in the yielded view.

Eligible stock-JSON LMDB and verifiable transactional PyRex/RocksDB views reuse
bounded validation evidence, not decoded history or a visibility decision. When
a fresh verifiable read snapshot from the same owning parent store shares the
exact MVCC transaction/snapshot sequence (`txn.id()` for LMDB, RocksDB snapshot
sequence for transactional PyRex) of a previously verified snapshot, the backend
guarantees identical underlying bytes, so verified prefix commits skip
re-reading and re-hashing unchanged envelopes. Any write strictly advances the
sequence, restoring full byte re-verification on the next open; invalidating the
commit cache also clears the verified sequence. Local 7-repeat LMDB benchmark at
128 commits × 16 versions (latest mode): repeated fresh opens dropped from
`3.36 → 0.51 ms`, with zero prefix or assertion-only horizon `envelope_reads`,
`descriptor_reads`, `marker_reads`, or `envelope_decodes` (`0.51 / 0.50 / 0.51 ms`
flat across widths `1 / 8 / 16`). For a 2,000-version wide latest assertion
commit (`4×2,000`), repeated warm `open_read_view()` dropped from
`30.51 → 0.45 ms` on LMDB (68.1×) and `33.62 → 0.44 ms` on transactional
PyRex/RocksDB (75.9×), with `2,000 → 0` decodes. Horizon commits with
supersession links still validate targets; first opens, post-write opens, and
history outside the memo's bounds still verify stored bytes.

### Commit metadata after a same-scope history lookup (#616)

```bash
uv run --extra lmdb python -m benchmarks.temporal_commit_metadata
```

The probe varies commit width and measures metadata lookup alone in fresh LMDB
snapshots and writer transactions, with and without a prior indexed history
read in that same scope. A separate run counts envelope decodes. It reads only
immutable metadata and does not time public commit payload copies, view setup,
or end-to-end ingestion. A warm writer still rechecks stored bytes.

### Benchmark entry points

You can run benchmarks in two ways:

#### 1. Unified CLI (`python -m benchmarks`)

The suite provides a single CLI entry point with command discovery:

```bash
# View all available benchmark subcommands
python -m benchmarks --help

# Run a specific benchmark
python -m benchmarks quick --backend leveldb --nodes 10000 --edges 50000
python -m benchmarks matrix --backends rocksdb --sizes 10000 100000 --cores 2 4
python -m benchmarks compaction --configs leveldb rocksdb-p4-bg4-largebuf --keys 100000
python -m benchmarks sampler --nodes 1000 --edges 500000 --iterations 100
python -m benchmarks temporal --backend leveldb --serializer json --nodes 1000 --edges 5000
python -m benchmarks ontology --backends native native-proofs --sizes 8 16 --repeats 3
python -m benchmarks embedded --engines gestaltdb latticedb --nodes 10000 --edges 50000
python -m benchmarks external --engines gestaltdb arcadedb --workloads neighbors star_traversal
python -m benchmarks tuning --nodes 20000 --edges 100000
python -m benchmarks profiling --cases rocksdb-json-polars --nodes 10000 --edges 50000
python -m benchmarks plotting benchmark_results/external_graphdbs/external_graphdbs_summary.jsonl
```

Ontology comparisons have a pinned **benchmark-only** environment:

```bash
uv run --with-requirements benchmarks/ontology-requirements.txt python -m benchmarks.ontology --sizes 8 16 --repeats 3 --output /tmp/opencode/ontology.json
```

Each row runs in a fresh process and verifies its complete closure. The report
separates imports, compilation, conversion, grounding, extraction, execution,
decoding, witnesses, RSS and footprint. Checkpoints marked `complete=false` and
rows marked `limited`, `timeout`, `unavailable` or `error` are not successful
latencies. Larger persistent-legacy matrices can be expensive: start small.
See [ontology methodology and decision](../docs/ontology-benchmarks.rst) for
committed measurements, non-equivalent costs, and the v1 backend decision.

#### 2. Standalone Scripts

Each benchmark script is also directly runnable:

```bash
uv run python benchmarks/quick.py --backend rocksdb --nodes 20000 --edges 100000 --append-only
uv run python benchmarks/matrix.py --backends leveldb rocksdb --sizes 10000 50000
uv run python benchmarks/compaction.py --configs rocksdb-p4-bg4-smallbuf --keys 50000
uv run python benchmarks/sampler.py --nodes 1000 --edges 100000
```

### Backward Compatibility

Legacy script invocations from repository root and `scripts/` are preserved as forwarders:
- `python benchmarks.py` forwards to `benchmarks/quick.py`.
- `python scripts/benchmark_matrix.py` forwards to `benchmarks/matrix.py`.
- `python scripts/benchmark_rocksdb_compaction.py` forwards to `benchmarks/compaction.py`.
- `python scripts/benchmark_sampler_engine.py` forwards to `benchmarks/sampler.py`.
- `python scripts/benchmark_embedded_graphdbs.py` forwards to `benchmarks/embedded.py`.
- `python scripts/benchmark_external_graphdbs.py` forwards to `benchmarks/external.py`.
- `python scripts/benchmark_arcadedb_vs_gestaltdb.py` forwards to `benchmarks/arcadedb.py`.
- `python scripts/tune_rocksdb.py` forwards to `benchmarks/tuning.py`.
- `python scripts/profile_ingestion.py` forwards to `benchmarks/profiling.py`.
- `python scripts/plot_external_graphdbs.py` forwards to `benchmarks/plotting.py`.

---

## Implemented Benchmarks

### 1. Quick Microbenchmark (`benchmarks/quick.py`)
- **Purpose**: Fast smoke benchmark to catch performance regressions in node/edge writes and typed traversal sampling on a single backend.
- **Backends**: `leveldb`, `rocksdb`, `lmdb`.
- **Key Flags**:
  - `--backend {leveldb,rocksdb,lmdb}`: Storage engine.
  - `--nodes <int>` (default `10000`): Number of nodes.
  - `--edges <int>` (default `50000`): Number of edges.
  - `--append-only`: Skip existing edge reads during bulk insert.
  - RocksDB tuning: `--rocksdb-parallelism`, `--rocksdb-bloom-bits`, `--rocksdb-transactional`, etc.
- **Example**:
  ```bash
  python -m benchmarks quick --backend rocksdb --nodes 20000 --edges 100000 --append-only --rocksdb-bloom-bits 10
  ```

### 2. Multi-Dimensional Matrix Benchmark (`benchmarks/matrix.py`)
- **Purpose**: Exhaustive parameter sweep across backend types, graph sizes, worker core counts, serializers, and ingestion modes. Databases are written, closed, and reopened from disk before query execution to ensure cold page cache behavior.
- **Dimensions**:
  - Backends: `leveldb`, `rocksdb`.
  - Ingestion modes: `object` (pure Python objects), `arrow` (PyArrow columnar), `polars` (Polars columnar).
  - Serializers: `pickle`, `msgpack`, `json`, `protobuf`.
  - RocksDB presets: `default`, `transactional`, `parallel`, `parallel-buffer64mb-bloom10`, `parallel-buffer64mb-bloom10-nowal`, etc.
- **Outputs**: `matrix_results.csv` and `matrix_results.jsonl`.
- **Example**:
  ```bash
  python -m benchmarks matrix \
      --backends leveldb rocksdb \
      --sizes 10000 100000 \
      --cores 1 2 4 \
      --ingestion-modes object arrow polars \
      --output-dir benchmark_results/matrix_run
  ```

### 3. LSM Compaction Pressure Benchmark (`benchmarks/compaction.py`)
- **Purpose**: Evaluates write amplification, write stalls, and background compaction throughput under repeated overwrites. Tracks real-time SST and write-ahead log file counts.
- **Key Flags**:
  - `--configs`: One or more presets (`leveldb`, `rocksdb-p1-bg1-smallbuf`, `rocksdb-p4-bg4-smallbuf`, `rocksdb-p8-bg8-smallbuf`, `rocksdb-p4-bg4-largebuf`).
  - `--keys <int>` (default `250000`): Unique keys per pass.
  - `--passes <int>` (default `6`): Total overwrite passes.
  - `--key-order {permuted,sequential}`: Permuted generates overlapping SST ranges that trigger background compaction.
- **Outputs**: `compaction_pressure_results.csv` and `compaction_pressure_results.jsonl`.
- **Example**:
  ```bash
  python -m benchmarks compaction --configs leveldb rocksdb-p4-bg4-largebuf --keys 100000 --passes 4
  ```

### 4. Sampler Engine Benchmark (`benchmarks/sampler.py`)
- **Purpose**: Compares GestaltDB's ML training sampler engine (`SamplerEngine` with pre-built numpy array snapshots) against the baseline dictionary-based neighbor sampling protocol.
- **Workload**: Batch neighbor sampling across multiple relation types with configurable fanout.
- **Options**: `--workload {neighbors,seeds,weighted,layers,walks,all}` selects the
  sampling API under test; `--high-degree` skews synthetic edges toward hub nodes.
- **Example**:
  ```bash
  python -m benchmarks sampler --nodes 10000 --edges 500000 --batch-nodes 512 --fanout 15 --iterations 100
  python -m benchmarks sampler --nodes 10000 --edges 500000 --workload all --high-degree --iterations 50
  python -m benchmarks sampler --nodes 10000 --edges 500000 --high-degree --importance degree --iterations 50
  ```

### 5. Embedded Graph Databases Benchmark (`benchmarks/embedded.py`)
- **Purpose**: Compares GestaltDB (RocksDB) against local embedded Python graph databases:
  - **GestaltDB**: Attributed property graph on RocksDB with native typed adjacency.
  - **LatticeDB**: Embedded graph database using native transactions.
  - **LadybugDB**: Embedded graph engine using CSV COPY ingestion and Cypher queries.
- **Workloads**: `ingest`, `neighbors`, `sample_neighbors`, `star_traversal`, `bfs_depth`, `typed_path`.
- **Outputs**: Raw run logs (`embedded_graphdbs_raw.csv`) and aggregated mean ± std summaries (`embedded_graphdbs_summary.csv`).
- **Example**:
  ```bash
  python -m benchmarks embedded --engines gestaltdb latticedb --nodes 50000 --edges 250000 --repetitions 3
  ```

### 6. External Graph Databases Benchmark (`benchmarks/external.py`)
- **Purpose**: Compares GestaltDB (regular and transactional) with server-based graph engines running in disposable Docker containers:
  - **GestaltDB / GestaltDB tx**: Columnar Arrow entity ingestion and Cypher/traversal queries.
  - **Neo4j**: Bolt connection, batched Cypher UNWIND ingestion and queries.
  - **Memgraph**: In-memory property graph with Bolt and Cypher.
  - **ArcadeDB**: Embedded Java-based graph database.
  - **Apache AGE**: PostgreSQL extension for graph queries through `cypher()`; optional GIN indexing is enabled with `--age-require-index`.
- **Outputs**: `external_graphdbs_raw.csv` and `external_graphdbs_summary.csv`.
- **Example**:
  ```bash
  python -m benchmarks external \
      --engines gestaltdb gestaltdb-tx arcadedb \
      --workloads columnar_ingest neighbors star_traversal bfs_depth typed_path \
      --nodes 100000 --edges 500000 --repetitions 3
  ```

### 7. ArcadeDB Focused Benchmark (`benchmarks/arcadedb.py`)
- **Purpose**: Direct head-to-head evaluation between GestaltDB's RocksDB backend and ArcadeDB embedded using ArcadeDB's `GraphBatch` API.
- **Workloads**: `columnar_ingest`, `star_traversal`, `bfs_depth`, `typed_path`.
- **Example**:
  ```bash
  python -m benchmarks arcadedb --engines gestaltdb arcadedb --nodes 50000 --edges 250000
  ```

### 8. RocksDB Tuning Parameter Sweep (`benchmarks/tuning.py`)
- **Purpose**: Automates benchmarking across 15+ RocksDB configurations (varying parallelism, buffer sizes from 64MB to 256MB, Bloom filter bits, and WAL modes) against a LevelDB baseline.
- **Outputs**: JSON and CSV files reporting write rates and sampling throughput per configuration.
- **Example**:
  ```bash
  python -m benchmarks tuning --nodes 20000 --edges 100000 --output-prefix benchmark_results/rocksdb_tuning_sweep
  ```

### 9. Ingestion Profiler (`benchmarks/profiling.py`)
- **Purpose**: Breaks down end-to-end ingestion time using `cProfile` and `pstats` across four isolated phases:
  1. Payload serialization (Python objects vs Polars `struct.json_encode`).
  2. Node ingestion and ID key generation.
  3. Edge ingestion and typed adjacency indexing.
  4. Secondary index creation (inline vs deferred rebuilding).
- **Outputs**: `.prof` profiling binaries, sorted text summaries, and `summary.json`.
- **Example**:
  ```bash
  python -m benchmarks profiling --cases rocksdb-json-polars rocksdb-json-python --nodes 50000 --edges 250000
  ```

### 10. Summary Plotting Utility (`benchmarks/plotting.py`)
- **Purpose**: Generates publication-ready SVG charts from external benchmark summary JSONL files:
  - Ingestion throughput bar chart (`external_graphdb_ingest_100k.svg`).
  - Query latency heatmap (`external_graphdb_queries_100k.svg`).
- **Example**:
  ```bash
  python -m benchmarks plotting benchmark_results/external_graphdbs/external_graphdbs_summary.jsonl --output-dir docs/_static
  ```

---

## Validation Notes

The benchmark package was validated with `uv sync --extra all` on small smoke-test graph sizes and with the documented 100k node / 500k edge benchmark sizes. The following command paths completed locally:

- `quick` across LevelDB, RocksDB, and LMDB.
- `matrix` across LevelDB/RocksDB and object, Arrow, and Polars ingestion modes.
- `compaction`, `sampler`, `tuning`, `profiling`, and `plotting`.
- `embedded` across GestaltDB, LatticeDB, and LadybugDB using the current `ladybug.Connection(db)` API.
- `arcadedb` and external ArcadeDB using the current `arcadedb_embedded.create_database` API.
- `external` across GestaltDB, transactional GestaltDB, ArcadeDB, Neo4j, and Memgraph for all advertised workloads at 100k nodes / 500k edges with three repetitions.
- `embedded` across GestaltDB, LatticeDB, and LadybugDB at 100k nodes / 500k edges with three repetitions.

Apache AGE smoke tests pass with `apache/age:latest`, and the 100k node / 500k edge ingest workload completed. The all-workload full-scale AGE run did not complete within a 6-hour timeout because the current adapter uses row-wise `cypher()` ingestion. Inspect `status` and `skip_reason` in raw CSV/JSONL outputs before interpreting timings.

---

## Workload Reference

| Workload | Target Pattern | Description |
|:---|:---|:---|
| `ingest` | Batch write | Bulk node creation followed by batched edge insertions. |
| `columnar_ingest` | Columnar ingest | Zero-copy / Arrow binary column ingestion bypassing Python row objects. |
| `neighbors` | 1-hop scan | Expands outgoing edges for a list of seed nodes. |
| `sample_neighbors` | 1-hop sampling | Samples outgoing edges with reservoir sampling up to `sample_size`. |
| `star_traversal` | Hub expansion | Repeatedly traverses outgoing edges from a single high-degree hub (`n0`). |
| `bfs_depth` | Breadth-first search | Explores neighbors level by level up to `depth` or `bfs_limit`. |
| `typed_path` | 2-hop traversal | Follows `(seed)-[:RelA]->(b)-[:RelB]->(c)` path patterns. |
| `deep_typed_query` | 3-hop traversal | Follows `(seed)-[:RelA]->(b)-[:RelB]->(c)-[:RelC]->(d)` path patterns. |

---

## Shared Common Utilities (`benchmarks/common/`)

When writing new benchmarks, import shared utilities from `benchmarks.common`:

```python
from benchmarks.common import (
    # Timing & Execution
    seconds, timed, cpu_affinity, set_thread_env, reservoir_count,
    # Datasets & Graph Shapes
    chunks, edge_parts, make_node, make_edge, seed_ids, workload_graph_shape,
    # Storage & Backends
    open_gestaltdb, serializer_factory, rocksdb_configs, disk_usage, file_stats,
    # Reporting
    base_row, add_rates, count_status, summarize_rows, ResultWriter,
    # GestaltDB Workloads
    gestaltdb_bfs, gestaltdb_neighbors, gestaltdb_sample_neighbors,
    gestaltdb_star_traversal, gestaltdb_typed_path, gestaltdb_deep_typed_query,
)
```
# Authenticated reasoning measurement matrix (#194)

`python -m benchmarks.reasoning_matrix --output /tmp/opencode/reasoning-matrix.json`
runs isolated repeated 1K/10K/100K LMDB/PyRex claims workloads with exact evidence
and classification-closure parity. Use `--selections all predicate subject`,
`--payloads fixed variable`, and `--caches first primed` to expand the matrix.
`--backends pyrex-native` is a **separate synthetic KV** scan/decode experiment,
not authenticated claims or a native inference-speedup claim. See the boundaries,
capability/failure semantics and reproduction commands in
[`pipeline-benchmarks.md`](../planning/reasoning-followthrough/pipeline-benchmarks.md).
Checked-in `results/reasoning-194-*.json` includes successful bounded/native cases
and an explicitly **incomplete** reopened-handle ladder with 100K extraction
timeouts. See #314 for the separately tracked integrity-preserving optimization;
these reports do not establish a native claims speedup.
Subsequent `results/reasoning-314-*.json` records 120 successful authenticated
pipeline samples after integrity-preserving grouped reads, including the 100K
ladder and variable provenance payloads. See
[`bounded-claim-validation.md`](../planning/reasoning-followthrough/bounded-claim-validation.md).
