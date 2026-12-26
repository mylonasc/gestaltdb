"""Prefix validation is reused only within one immutable storage snapshot."""

from contextlib import nullcontext

import pytest

from gestaltdb import kvstores
from gestaltdb._graph import temporal_indexes
from gestaltdb.graphdb import GraphDB, Node
from gestaltdb.versioning import TemporalCorruptionError


@pytest.fixture(params=["lmdb", "pyrex"])
def graph(request, tmp_path):
    backend = request.param
    pytest.importorskip(backend)
    options = {"transactional": True} if backend == "pyrex" else {}
    with GraphDB.create(tmp_path / "graph", backend=backend, backend_options=options) as db:
        yield db


def _append(graph, name):
    return graph.temporal.put_node_version(Node(name), valid=(0, None))


def _open_temporal_view(graph, snapshot, through_commit):
    return snapshot.temporal.open_read_view(
        snapshot, manifest=graph.manifest, database_id=graph.database_id,
        valid_time=0, through_commit=through_commit,
    )


def test_only_first_indexed_read_in_snapshot_reads_the_marker_prefix(graph, monkeypatch):
    first = _append(graph, "first")
    latest = _append(graph, "latest")
    marker_keys = {graph.temporal.visible_key(i) for i in range(1, latest.commit_id + 1)}

    # Even snapshots at the same backend sequence must validate independently.
    for _ in range(2):
        with graph.current_read_view(capture_provenance=False) as snapshot:
            identity = snapshot.store.snapshot_identity
            if not identity.verifiable:
                pytest.skip("backend did not expose a verifiable snapshot identity")
            with _open_temporal_view(graph, snapshot, first.commit_id) as view:
                marker_gets = []
                original = snapshot.store.get_metadata

                def count_marker_get(key):
                    if key in marker_keys:
                        marker_gets.append(key)
                    return original(key)

                monkeypatch.setattr(snapshot.store, "get_metadata", count_marker_get)
                assert [v.version_id for v in view.iter_node_versions("first")] == [first.version_id]
                # This also checks markers beyond the requested historical horizon.
                assert set(marker_gets) == marker_keys
                marker_gets.clear()
                assert [v.version_id for v in view.iter_node_versions("first")] == [first.version_id]
                assert view.get_node_version(first.version_id).version_id == first.version_id
                assert marker_gets == []

        with pytest.raises(RuntimeError, match="transaction is no longer active"):
            list(view.iter_node_versions("first"))


def test_fresh_snapshot_detects_inconsistent_prefix_after_append(graph):
    first = _append(graph, "first")
    with graph.current_read_view(capture_provenance=False) as snapshot:
        with _open_temporal_view(graph, snapshot, first.commit_id) as view:
            assert view.get_node_version(first.version_id) is not None
            middle = _append(graph, "middle")
            _append(graph, "latest")
            # Simulate a lost historical marker above the old snapshot's horizon.
            graph.store.delete_metadata(graph.temporal.visible_key(middle.commit_id))
            assert view.get_node_version(first.version_id) is not None
            with graph.current_read_view(capture_provenance=False) as fresh:
                with _open_temporal_view(graph, fresh, first.commit_id) as newer_view:
                    with pytest.raises(TemporalCorruptionError, match="visibility checksum mismatch"):
                        newer_view.get_node_version(first.version_id)


@pytest.mark.parametrize("transaction", [False, True])
def test_mutable_history_keeps_rechecking_prefix(graph, transaction):
    first = _append(graph, "first")
    _append(graph, "latest")
    scope = graph.transaction() if transaction else nullcontext(graph)
    with scope as writer:
        assert len(list(writer.temporal.iter_node_versions("first"))) == 1
        writer.store.delete_metadata(writer.temporal.visible_key(first.commit_id))
        with pytest.raises(TemporalCorruptionError, match="visibility checksum mismatch"):
            list(writer.temporal.iter_node_versions("first"))


@pytest.mark.parametrize("graph", ["pyrex"], indirect=True)
def test_pinned_pyrex_without_verifiable_identity_keeps_rechecking_prefix(graph, monkeypatch):
    monkeypatch.setattr(kvstores, "_pyrex_snapshot_sequence", lambda txn: None)
    first = _append(graph, "first")
    count = 0
    original = temporal_indexes.visibility_checksum

    def count_checksum(*args, **kwargs):
        nonlocal count
        count += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(temporal_indexes, "visibility_checksum", count_checksum)
    with graph.current_read_view(capture_provenance=False) as snapshot:
        with _open_temporal_view(graph, snapshot, first.commit_id) as view:
            assert view.get_node_version(first.version_id) is not None
            assert view.get_node_version(first.version_id) is not None
            assert count == 2
