# GestaltDB Agent Guide

GestaltDB is a Python library for embedded property graphs, bulk ingestion,
and graph sampling for ML. Performance-critical paths use native LMDB, LevelDB,
or RocksDB (via PyRex) storage, indexed lookups and typed adjacency, Arrow/Polars
columnar loading, and reusable NumPy sampling arrays. It also supports bitemporal
history, sourced claims, ontology compilation, and standalone Datalog. Those
reasoning workflows do not require adopting the whole database stack.

Start with [the user guide](docs/index.rst), [architecture](docs/architecture.rst),
or [runnable examples](EXAMPLES.md). For an installed package, use
`python -m gestaltdb.agent_docs list` and `python -m gestaltdb.agent_docs get <topic> --examples`.

## Capability and source map

Source paths below are relative to `src/gestaltdb/`. Use the linked guides for
exact signatures, supported fragments, and optional dependencies.

| Task | API or implementation | Guide |
| --- | --- | --- |
| Store and inspect attributed, directed graphs | `graphdb.py`: `GraphDB`, `Node`, `Edge`; `current.py`: `graph.nodes` / `graph.edges`; `introspection.py`: `graph.summary()` / `graph.schema()` | [Property graph](docs/property-graph.rst), [introspection](docs/graph-introspection.rst) |
| Choose persistence or a codec | `kvstores.py`: LMDB, LevelDB, RocksDB via PyRex; `serializers.py`: JSON, Pickle, MessagePack, Protobuf | [Backends](docs/storage-backends.rst), [serializers](docs/serializers.rst) |
| Select cohorts and traverse | `indexes.py`, `lookups.py`, `traversal.py`: label/type lookup, exact and range property filters, live typed adjacency sampling | [Data access](docs/data-access.rst), [filtering](docs/property-filtering.rst) |
| Query and update with Cypher | `GraphDB.query()` returns `QueryResult`; `query_engine/cypher/` implements the supported read/write subset, including paths, aggregations, and read-only bitemporal matches. Label and relationship hierarchies are opt-in. | [Cypher](docs/cypher.rst) |
| Bulk-load tabular data | `GraphDB.ingest_arrow()` / `ingest_polars()`; `ingestion.py` and `ingestion_service.py` cover entity columns, pre-serialized payloads, and index policies | [Ingestion](docs/ingestion.rst) |
| Prepare graph-learning batches | `sampling/`: `SamplerSnapshot` and `SamplerEngine` for RAM/memmap sampling of seeds, typed and weighted neighbors, message-passing layers, subgraphs, walks, historical windows, and negatives; `AsyncBatchFeeder` prefetches batches | [Sampling](docs/sampling-introduction.rst), [sampling API and formats](docs/typed-sampling.rst) |
| Query what was valid or known at a time | `graph.temporal` (`temporal_engine.py`), `history.py`, `versioning.py`: immutable versions, corrections/retractions, and pinned historical reads | [Temporal history](docs/temporal-introduction.rst), [versioning](docs/temporal-versioning.rst) |
| Record and reason over sourced or conflicting claims | `graph.epistemic`, `graph.rules`: four-valued status, bounded modal queries, stored Horn rules with scoped absence, truth maintenance, and historical explanations | [Claims](docs/claims-introduction.rst), [stored rules](docs/stored-rules.rst), [modal reasoning](docs/modal-epistemic.rst) |
| Compile ontologies and evaluate logical facts | `ontology/`, `reasoning/`: bounded OWL/RDF fragments, equality and identity, structural and conflict validation, binary and typed Datalog, explicit signed premises, stratified negation, nonrecursive aggregates, proofs, and interval closure | [Ontology](docs/ontology.rst), [Datalog](docs/reasoning-introduction.rst), [validation](docs/reasoning-validation.rst), [temporal reasoning](docs/reasoning-temporal.rst) |
| Connect reasoning to graph data | `reasoning/adapters/`: explicit projection/extraction, goal-directed reads, retained sessions, bounded read-only inferred Cypher, and guarded publication | [Integration workflows](docs/reasoning-workflows.rst), [capability register](EPIC_REASONING_ENGINE.md) |
| Inspect or exchange results | `viz/api.py` and `graph.visualize()` for offline HTML and static SVG, including reasoning evidence; `integrations/networkx.py` for NetworkX exchange and static GEXF import | [Visualization](docs/visualization.rst), [NetworkX](docs/networkx.rst), [inference audit](docs/inference-audit.rst) |

## Contracts that matter in application code

- Import `GraphDB`, `Node`, and `Edge` from `gestaltdb.graphdb`, and stores and
  serializers from `gestaltdb.kvstores` and `gestaltdb.serializers`. The package
  root re-exports selected types, not those classes; check `__all__` before
  changing or relying on a root import.
- A base install has no KV backend. Install `lmdb`, `leveldb`, or `rocksdb`,
  independently of the codec extra (`msgpack` / `protobuf`; JSON and Pickle
  are built in). `GraphDB.create(path)` defaults to `pyrex`, not to an installed
  fallback. Use `GraphDB.open()` for an existing managed database and close
  handles with a context manager or `try/finally`.
- Choose the backend for its guarantees. LMDB and capable transactional PyRex
  support graph transactions and coherent current read views; LevelDB's
  multi-database layout does not. A graph handle context manager manages
  lifetime, not atomicity. Use the yielded transaction or view handle within
  its scope; do not silently substitute a live read for a required snapshot.
- Label and relationship-type indexes are automatic; traversal types come
  from `Edge.properties["type"]`. Property indexes are explicit; prefer ID-only
  lookups when payloads are not needed. After
  `IndexMaintenanceMode.DEFER`, run `rebuild_deferred_indexes()` before
  index-backed reads; the high-level `DEFER_REBUILD` mode rebuilds before return.
- Columnar edge ingestion is append-only. Use object or supported Cypher writes
  to replace edges. Eligible plain PyRex loads can use the native columnar
  writer; transactional PyRex uses a different path. `native=True` is a request,
  not a guarantee for every backend, codec, or input.
- Use live typed traversal for occasional external-ID reads; build a snapshot
  for repeated array-native draws. Filtering seeds does not constrain later
  hops: define the eligible graph with `node_filter` / `edge_filter` at build
  time (these callbacks scan decoded data, not automatic index pushdown).
  External IDs, snapshot-global compact IDs, and batch-local IDs are distinct.
  Snapshots do not follow live writes, and memmap avoids eager loading, not all
  allocation or snapshot build costs. Model training stays in the ML framework.
- Current graph records, bitemporal history, and interval reasoning are separate.
  Appending a historical version or a claim does not rewrite the current graph.
  A negative claim, explicit `Denied` premise, and closed-world absence are not
  interchangeable. Standalone inference does not publish conclusions; use the
  explicit adapter when persistence is required. Indexed Python remains the
  default reasoning executor; Polars ingestion is distinct from experimental,
  opt-in, closure-only Polars reasoning.

## Maintaining the library

- Keep store and view ownership explicit. Current repositories and indexes own
  their scope; temporal sequencing, visibility, and recovery belong to
  `graph.temporal`. Keep ontology compilation and standalone reasoning
  storage-independent; database integration belongs in adapters.
- Preserve public imports (including compatibility shims), persisted formats,
  and transaction, visibility, and evidence guarantees. Run the relevant real
  backend or optional-dependency tests when changing those contracts. For legacy
  migration or recovery, follow [operations](docs/operations.rst) and back up
  before modifying stored data.
- Evaluate hot-path changes end to end at equivalent semantics. Include
  conversion and index rebuilding for ingestion; snapshot build/load and
  steady-state draws for sampling; extraction, verification, and evaluation for
  reasoning. See [performance and benchmarks](docs/performance.rst). Keep
  experimental alternatives opt-in until measured against the existing path.
- Track work and dependencies in GitHub. Record durable API behavior in Sphinx,
  put runnable examples in disposable directories, and keep application guidance
  in `src/gestaltdb/agent_skill/`. When public API cards or source locations change,
  regenerate the packaged API index with the [docs-maintainer generator](.opencode/skills/gestaltdb-docs-maintainer/scripts/generate_api_index.py).
- Dashboard changes belong in `web/`; rebuild and check the packaged bundle in
  `src/gestaltdb/viz/static/` using `npm ci`, `npm run build`, and
  `npm run check:bundle` from `web/`. Installed users do not need Node.js.
- Publishing uses [GitHub Actions Trusted Publishing](.github/workflows/publish.yml).
  Do not tag, publish, or invoke an upload without explicit release authorization.

## Checks

- `uv run pytest -q tests/<relevant_test>.py` — add the required extras, e.g.
  `--extra backends --extra serializers --extra polars` before `pytest` for
  backend/codec/columnar coverage. A skipped optional-dependency test is not a
  pass for that capability.
- `uv run --extra lint ruff check .` and
  `uv run --extra lint python scripts/check_typing.py` — correctness and typing.
- `uv run python scripts/check_code_quality.py` — new modules stay within 800
  physical lines; lower legacy budgets as files shrink ([quality checks](docs/code-quality.rst)).
- `uv run python .opencode/skills/gestaltdb-docs-maintainer/scripts/check_docs.py`
  and the adjacent `doc_tool.py test-examples` — API drift and modular examples.
- `uv run --extra docs sphinx-build -W -b html docs docs/_build/html` — Sphinx
  changes. `uv run python docs/_ext/example_inventory.py` checks the reviewed
  example inventory and local links for root guides and Sphinx pages.
