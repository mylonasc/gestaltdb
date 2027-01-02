"""Tests for MVCC-verified writer horizon, targeted reads/metadata, and post-write views (#641, #630)."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from gestaltdb._graph import temporal_admission as admission
from gestaltdb._graph.entities import Node
from gestaltdb._graph.temporal_keys import _TEMPORAL_COMMIT_PREFIX, _TEMPORAL_RECORD_PREFIX
from gestaltdb._graph.temporal_reads import TemporalReader
from gestaltdb.graphdb import GraphDB
from gestaltdb.kvstores import LMDBReadSnapshotStore, LMDBTransactionStore
from gestaltdb.versioning import NodeVersionWrite, TemporalCorruptionError, VersionOperation


@contextmanager
def _open_view(snapshot, **selection):
    with snapshot.temporal.open_read_view(
        snapshot,
        manifest=snapshot.manifest,
        database_id=snapshot.database_id,
        valid_time=0,
        **selection,
    ) as view:
        yield view


def _seed_commit(graph: GraphDB, prefix: str, width: int, *, metadata: dict[str, object] | None = None):
    return graph.temporal.commit_versions(
        [
            NodeVersionWrite.assertion(
                Node(f"{prefix}-{i}", {"batch": prefix, "i": i}),
                (0, None),
            )
            for i in range(width)
        ],
        metadata=metadata or {"seed": prefix, "width": width},
    )


def test_writer_horizon_and_destination_batch_bounded_across_commit_widths(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    monkeypatch.delenv(admission.EXPERIMENT_ENV, raising=False)
    with GraphDB.create(
        tmp_path / "writer_horizon",
        backend="lmdb",
        serializer="json",
        backend_options={"map_size": 128 * 1024 * 1024},
    ) as graph:
        seed = _seed_commit(graph, "seed", 256)

        decoded: list[int] = []
        orig_decode = TemporalReader.decode_version

        def count_decode(reader, envelope):
            version = orig_decode(reader, envelope)
            decoded.append(version.commit_id)
            return version

        desc_reads = 0
        record_reads = 0
        orig_tx_get = LMDBTransactionStore.get_metadata

        def count_tx_meta(store, key):
            nonlocal desc_reads, record_reads
            if key.startswith(_TEMPORAL_COMMIT_PREFIX):
                desc_reads += 1
            elif key.startswith(_TEMPORAL_RECORD_PREFIX):
                record_reads += 1
            return orig_tx_get(store, key)

        monkeypatch.setattr(TemporalReader, "decode_version", count_decode)
        monkeypatch.setattr(LMDBTransactionStore, "get_metadata", count_tx_meta)

        # 1. Brand-new destination in a fresh write transaction: 0 decodes, 0 descriptor/record reads (#641).
        with graph.transaction() as tx:
            assert list(tx.temporal.iter_node_versions_batch(["brand-new-0"])) == []
            assert tx.temporal.get_temporal_commit_metadata(seed.commit_id) == {
                "seed": "seed",
                "width": 256,
            }
        assert decoded == []
        assert desc_reads == 0
        assert record_reads == 0

        # 2. Existing destination + current-graph write + temporal commit in same transaction:
        #    decodes only the 1 existing ordinal, 0 descriptor reads, 0 audit decodes.
        with graph.transaction() as tx:
            found = list(tx.temporal.iter_node_versions_batch(["seed-120"]))
            assert len(found) == 1
            assert found[0][1].version_id == seed.versions[120].version_id
            assert tx.temporal.get_temporal_commit_metadata(seed.commit_id) == {
                "seed": "seed",
                "width": 256,
            }
            assert decoded == [1]
            assert desc_reads == 0
            assert record_reads == 1
            tx.put_node(Node("brand-new-1", {"cur": True}))
            c2 = tx.temporal.commit_versions(
                [NodeVersionWrite.assertion(Node("brand-new-1", {"cur": True}), (0, None))],
                metadata={"step": 2},
            )
            assert c2.commit_id == 2

        # 3. Immediately after commit, open_read_view() reuses MVCC-propagated prefix (0 record reads, 0 decodes) (#630).
        decoded.clear()
        snap_record_reads = 0
        orig_snap_get = LMDBReadSnapshotStore.get_metadata

        def count_snap_meta(store, key):
            nonlocal snap_record_reads
            if key.startswith(_TEMPORAL_RECORD_PREFIX):
                snap_record_reads += 1
            return orig_snap_get(store, key)

        monkeypatch.setattr(LMDBReadSnapshotStore, "get_metadata", count_snap_meta)
        with graph.current_read_view(capture_provenance=False) as snap, _open_view(snap) as view:
            assert view.commit_horizon == 2
        assert decoded == []
        assert snap_record_reads == 0

        # 4. Next fresh write transaction still pays 0 decodes for brand-new destinations.
        desc_reads = 0
        record_reads = 0
        with graph.transaction() as tx:
            assert list(tx.temporal.iter_node_versions_batch(["brand-new-2"])) == []
            assert tx.temporal.get_temporal_commit_metadata(2) == {"step": 2}
        assert decoded == []
        assert desc_reads == 0
        assert record_reads == 0


def test_writer_historical_system_time_and_through_commit_parity(tmp_path):
    pytest.importorskip("lmdb")
    with GraphDB.create(tmp_path / "hist_parity", backend="lmdb", serializer="json") as graph:
        c1 = _seed_commit(graph, "c1", 32)
        c2 = _seed_commit(graph, "c2", 32)
        with graph.transaction() as tx:
            assert tx.temporal.reader().system_horizon() == c2.commit_id
            assert tx.temporal.reader().system_horizon(through_commit=c1.commit_id) == c1.commit_id
            assert tx.temporal.reader().system_horizon(system_time=c1.system_time) == c1.commit_id
            at_c1 = list(
                tx.temporal.iter_node_versions_batch(["c1-5", "c2-5"], through_commit=c1.commit_id)
            )
            assert [lid for lid, _ in at_c1] == ["c1-5"]
            by_time = list(
                tx.temporal.iter_node_versions_batch(["c1-5", "c2-5"], system_time=c1.system_time)
            )
            assert [lid for lid, _ in by_time] == ["c1-5"]


def test_writer_mvcc_fails_closed_on_rollback(tmp_path):
    pytest.importorskip("lmdb")
    with GraphDB.create(tmp_path / "fail_closed", backend="lmdb", serializer="json") as graph:
        c1 = _seed_commit(graph, "c1", 16)

        # Rolled-back transaction must NOT publish staged commit to shared MVCC caches.
        with pytest.raises(RuntimeError, match="abort"):
            with graph.transaction() as tx:
                tx.temporal.commit_versions(
                    [NodeVersionWrite.assertion(Node("rolled-back"), (0, None))]
                )
                raise RuntimeError("abort")
        with graph.transaction() as tx:
            assert tx.temporal.reader().system_horizon() == c1.commit_id
            assert tx.temporal.get_temporal_commit_metadata(2) is None


def test_writer_mvcc_fails_closed_on_intra_txn_and_external_corruption(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    with GraphDB.create(tmp_path / "corrupt", backend="lmdb", serializer="json") as graph:
        c1 = _seed_commit(graph, "c1", 16)

        # Intra-transaction raw metadata tamper fails closed without committing.
        with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
            with graph.transaction() as tx:
                tx.store.put_metadata(tx.temporal.record_key(1, 7), b"corrupt")
                list(tx.temporal.iter_node_versions_batch(["c1-0"]))

        # Intra-transaction native txn access taints the scope and clears shared caches on commit.
        with graph.transaction() as tx:
            _ = tx.store.txn
            assert not tx.temporal.reader()._snapshot_descriptors_eligible()
        assert graph.temporal._snapshot_descriptor_owner is not None
        assert graph.temporal._snapshot_descriptor_owner._sequence is None

        # Re-warm via commit 2 (with supersession) and verify external raw tamper fails closed.
        c2 = graph.temporal.commit_versions(
            [
                NodeVersionWrite(
                    VersionOperation.CORRECT,
                    "c1-2",
                    (0, None),
                    node=Node("c1-2", {"fixed": True}),
                    supersedes_version_id=c1.versions[2].version_id,
                )
            ],
            metadata={"kind": "fix"},
        )
        assert c2.commit_id == 2
        graph.store.put_metadata(graph.temporal.record_key(1, 2), b"corrupt")
        with graph.transaction() as tx:
            with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
                tx.temporal.get_temporal_commit_metadata(2)
        with graph.transaction() as tx:
            with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
                list(tx.temporal.iter_node_versions_batch(["c1-0"]))


def test_writer_mvcc_ignores_gaps_and_custom_serializer(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    with GraphDB.create(tmp_path / "gap_and_codec", backend="lmdb", serializer="json") as graph:
        _seed_commit(graph, "c1", 8)
        _seed_commit(graph, "c2", 8)
        # Turn commit 2 into an unpublished gap.
        graph.store.delete_metadata(graph.temporal.visible_key(2))
        with graph.transaction() as tx:
            assert tx.temporal.reader().system_horizon() == 1

        # Monkeypatched serializer bypasses MVCC shortcuts completely.
        orig = graph.serializer.deserialize

        def reject_record(payload):
            if b"c1-7" in payload:
                raise ValueError("custom decoder rejects c1-7")
            return orig(payload)

        monkeypatch.setattr(graph.serializer, "deserialize", reject_record)
        with graph.transaction() as tx:
            with pytest.raises(TemporalCorruptionError, match="cannot decode temporal node payload"):
                list(tx.temporal.iter_node_versions_batch(["brand-new"]))
