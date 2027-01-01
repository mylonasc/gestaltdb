# Temporal History And Migration For Library Users

Read this topic for immutable graph history, bitemporal reads, legacy
`TimeIndexedEdge` migration, and recovery decisions.

For a first application example, use `docs/temporal-introduction.rst`: it compares
Alice's valid-time department at two recorded horizons without changing the
mutable current record. `docs/temporal-updates.rst` covers interval corrections,
retractions and deferred indexes; `docs/temporal-reads.rst` covers authenticated
views, historical traversal and bitemporal Cypher. Exact service contracts remain
in `docs/temporal-versioning.rst`; migration and recovery remain in `docs/operations.rst`.
For when-conclusions-hold interval computation (not stored history), use the
packaged `temporal_reasoning` topic and `docs/reasoning-temporal.rst`.

## Rules

- Use `graph.temporal.get_temporal_commit_metadata(commit_id)` (or `view.get_temporal_commit_metadata(commit_id)` on a pinned `GraphReadView`) for audit metadata without version payloads. It returns recursively immutable metadata, or `None` for an invisible commit, without relaxing integrity or supersession checks.
- Use `iter_node_versions_batch`, `iter_edge_versions_batch`, or `iter_claim_versions_batch` (available on `graph.temporal`, `graph.epistemic`, `TemporalHistory`, and `GraphReadView`) when checking multiple logical IDs in one transaction or read view. They share one `system_horizon` and index-freshness check across the batch and stream `(logical_id, version)` pairs in `(commit_id, commit_ordinal)` order; empty inputs remain a cheap validated no-op and horizons are never cached across subsequent writes.
- Use `get_versions_at(locators)` to resolve multiple opaque locators grouped by commit. On immutable stock-JSON verifiable read snapshots (`LMDBReadSnapshotStore` and transactional `PyRexReadSnapshotStore`), targeted locator and metadata-only reads authenticate commit descriptors and sibling digests once per snapshot and decode only the requested ordinal(s), keeping full-commit `commit_cache` free from wide-commit thrashing.

- Temporal node/edge versions are separate from mutable current-state records.
- Claim/node/edge retractions require same-kind asserted temporal history or an earlier assertion in the same batch. Unknown IDs fail before allocating a commit; repeated retractions of known IDs remain valid, with no validity-overlap requirement.
- Valid intervals are half-open `[start, end)`; system horizons are inclusive visible commit prefixes.
- Optional **named ordered horizons** (`horizons={...}` or shortcut `knowledge_time=...`) tag versioned node, edge, and claim writes with immutable ordered scalar coordinates (`TemporalInstant`/aware `datetime`, exact 64-bit `int`, finite `float`, or UTF-8 `str`; `bool` rejected). Query with `horizon_policy=HorizonPolicy(...)` or `knowledge_horizon=...` on `get_*_as_of`, `iter_*_as_of`, `iter_*_versions`, `open_read_view`, `ClaimSelection`, and `graph.rules`.
- `HorizonPolicy` supports filter-only bounds (`order_by=()`) and backfillable clock precedence (`order_by=("knowledge_time", ...)`, maximizing `(*axis_values, commit_id, commit_ordinal)` so out-of-order backfills resolve accurately). Corrections inherit superseded horizons when omitted; retractions inherit them when `supersedes_version_id` is passed without explicit `horizons`.
- Horizons are indexed natively in `temporal_v1_horizon` (`format_version: 6`) and pushed down before hydration when `missing="exclude"`. Legacy `format_version: 5` indexes stay readable when no horizon policy is active, and fail closed on horizon queries until `rebuild_temporal_indexes()` runs.
- Temporal versions and read views live on `graph.temporal`. Use
  `graph.temporal.open_read_view(graph, manifest=graph.manifest,
   database_id=graph.database_id, valid_time=...)` to pin temporal graph/claim
   reads and snapshot builds to one horizon. Qualified Cypher opens its own view;
   supply the same explicit valid/system horizons rather than assuming an open
   Python view affects unrelated queries. There is no
  `GraphDB.read_view`; `graph.current_read_view()` pins mutable state only.
- Rules live on `graph.rules` (`create_rule`, `run`, `maintain`, `explain`);
  claims and modal evaluation live on `graph.epistemic`. Older
  `GraphDB.run_rules` / `maintain_truth` / `explain_claim` names do not exist.
- Deferred temporal writes make indexed reads fail closed until `rebuild_temporal_indexes()` or `rebuild_deferred_indexes()` completes.
- `TimeIndexedEdge` is deprecated legacy current-state data. Back up the complete database and stop writers before migration.
- Run `migrate_time_indexed_edges(delete_legacy=False)`, validate representative as-of reads, then rerun with `delete_legacy=True` and an explicit `delete_current_edge` hook (for example `delete_current_edge=lambda key: graph.edges.delete(key)`).
- Migration retries skip exact prior results. Corrupt keys/payloads and changed post-migration input fail closed.
- Open a database with the serializer that wrote it. Temporal graph payloads support Pickle, JSON, MessagePack, and Protobuf when their dependencies and property types are compatible.
- Format-v1 snapshots still load without temporal/integrity guarantees. Rebuild from source for authenticated format v2; there is no in-place snapshot upgrade.
- Rebuild derived indexes after an interrupted deferred write. Use `list_temporal_orphans()` before bounded `reclaim_temporal_orphans(through_commit=...)`; malformed artifacts fail closed and commit IDs are never reused.
- Visible temporal history has no pruning or TTL API. Orphan reclamation removes only unpublished artifacts; deleting mutable records or snapshots does not remove history.

## Example

```python
from datetime import datetime, timezone
from tempfile import TemporaryDirectory

from gestaltdb.graphdb import GraphDB, TimeIndexedEdge
from gestaltdb.kvstores import LevelDBStore
from gestaltdb.serializers import PickleSerializer

with TemporaryDirectory() as tmpdir:
    graph = GraphDB(LevelDBStore(path=f"{tmpdir}/graph"), PickleSerializer())
    try:
        legacy = TimeIndexedEdge(
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            edge_id="e1", source="alice", target="acme",
            properties={"type": "WORKS_FOR"},
        )
        graph.put_edge(legacy, update_adjacency=False)
        migrated = graph.temporal.migrate_time_indexed_edges(delete_legacy=False)
        assert len(migrated) == 1
        assert graph.temporal.get_edge_as_of("e1", valid_time="2024-06-01T00:00:00Z")
        graph.temporal.migrate_time_indexed_edges(
            delete_legacy=True,
            delete_current_edge=lambda key: graph.edges.delete(key),
        )
    finally:
        graph.close()
```

### Out-Of-Order Knowledge Horizon Example

```python
from tempfile import TemporaryDirectory

from gestaltdb import HorizonBound, HorizonPolicy
from gestaltdb.graphdb import GraphDB, Node

with TemporaryDirectory() as tmpdir:
    graph = GraphDB.create(f"{tmpdir}/graph", backend="lmdb", serializer="json")
    try:
        ch15 = graph.temporal.put_node_version(
            Node("suspect", labels=["Person"], properties={"role": "culprit"}),
            valid=(0, 100),
            knowledge_time=15,
        )
        ch12 = graph.temporal.put_node_version(
            Node("suspect", labels=["Person"], properties={"role": "naturalist"}),
            valid=(0, 100),
            knowledge_time=12,
        )
        assert graph.temporal.get_node_as_of("suspect", valid_time=50, knowledge_horizon=12).version_id == ch12.version_id
        assert graph.temporal.get_node_as_of("suspect", valid_time=50, knowledge_horizon=15).version_id == ch15.version_id

        policy = HorizonPolicy(
            bounds=(("knowledge_time", HorizonBound.at_most(12)),),
            order_by=("knowledge_time",),
        )
        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id,
            valid_time=50, horizon_policy=policy,
        ) as view:
            assert view.get_node_as_of("suspect").node.properties["role"] == "naturalist"
    finally:
        graph.close()
```
