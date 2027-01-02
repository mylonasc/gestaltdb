"""Tests for transaction/snapshot-scoped batch logical-history lookups (GH #635)."""

from __future__ import annotations

import pytest

from gestaltdb._graph import temporal_admission as admission
from gestaltdb._graph import temporal_indexes as indexes
from gestaltdb._graph.entities import Edge, Node
from gestaltdb._graph.temporal_reads import TemporalReader
from gestaltdb.epistemic import Claim
from gestaltdb.graphdb import GraphDB
from gestaltdb.horizons import HorizonBound, HorizonPolicy
from gestaltdb.versioning import (
    ClaimVersionWrite,
    EdgeVersionWrite,
    NodeVersionWrite,
    TemporalCorruptionError,
    TemporalVersionError,
    VersionOperation,
)


BACKENDS = [("lmdb", "lmdb"), ("leveldb", "plyvel"), ("pyrex", "pyrex")]


def _make_graph(tmp_path, backend: str) -> GraphDB:
    return GraphDB.create(tmp_path / backend, backend=backend, serializer="json")


def _group_by_id(pairs):
    grouped: dict[str, list] = {}
    for logical_id, version in pairs:
        grouped.setdefault(logical_id, []).append(version)
    return grouped


def test_batch_fresh_ids_validate_horizon_once_in_writer_transaction(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    with _make_graph(tmp_path, "lmdb") as graph:
        # Seed a wide latest commit so repeated system_horizon calls would be obvious.
        graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node(f"seed-{i}", {"idx": i}), (0, None))
            for i in range(64)
        ])
        horizon_calls = 0
        index_calls = 0
        decode_calls = 0
        orig_horizon = TemporalReader.system_horizon
        orig_indexes = TemporalReader.ensure_indexes
        orig_decode = TemporalReader.decode_version

        def count_horizon(reader, *args, **kwargs):
            nonlocal horizon_calls
            horizon_calls += 1
            return orig_horizon(reader, *args, **kwargs)

        def count_indexes(reader, *args, **kwargs):
            nonlocal index_calls
            index_calls += 1
            return orig_indexes(reader, *args, **kwargs)

        def count_decode(reader, envelope):
            nonlocal decode_calls
            decode_calls += 1
            return orig_decode(reader, envelope)

        monkeypatch.setattr(TemporalReader, "system_horizon", count_horizon)
        monkeypatch.setattr(TemporalReader, "ensure_indexes", count_indexes)
        monkeypatch.setattr(TemporalReader, "decode_version", count_decode)

        fresh_ids = [f"fresh-{i}" for i in range(250)]
        with graph.transaction() as tx:
            result = list(tx.temporal.iter_node_versions_batch(fresh_ids))
        assert result == []
        assert horizon_calls == 1
        assert index_calls == 1
        # Warm MVCC-verified LMDB writer skips decoding the 64-version latest commit (#641).
        assert decode_calls == 0

        # Cold handle / invalidated cache validates the latest commit once, then returns to 0.
        graph.temporal.invalidate_commit_cache()
        horizon_calls = index_calls = decode_calls = 0
        with graph.transaction() as tx:
            result = list(tx.temporal.iter_node_versions_batch(fresh_ids))
        assert result == []
        assert horizon_calls == 1
        assert index_calls == 1
        assert decode_calls == 64


def test_batch_existing_ids_group_commit_reads_and_preserve_catalog_targeting(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    monkeypatch.setenv(admission.EXPERIMENT_ENV, "1")
    with _make_graph(tmp_path, "lmdb") as graph:
        first = graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node(f"n-{i}", {"v": [i]}), (0, None))
            for i in range(64)
        ])
        second = graph.temporal.commit_versions([
            NodeVersionWrite(
                VersionOperation.CORRECT,
                "n-5",
                (0, None),
                node=Node("n-5", {"v": [5, 50]}),
                supersedes_version_id=first.versions[5].version_id,
            ),
            NodeVersionWrite.assertion(Node("n-extra", {"v": [99]}), (0, None)),
        ])
        # Prime the writer admission catalog via a strict-miss lookup.
        with graph.transaction() as tx:
            tx.temporal.get_versions_through_batch(("00000000-0000-4000-8000-000000000001",), 2)

        horizon_calls = 0
        decoded_commits: list[int] = []
        orig_horizon = TemporalReader.system_horizon
        orig_decode = TemporalReader.decode_version

        def count_horizon(reader, *args, **kwargs):
            nonlocal horizon_calls
            horizon_calls += 1
            return orig_horizon(reader, *args, **kwargs)

        def count_decode(reader, envelope):
            version = orig_decode(reader, envelope)
            decoded_commits.append(version.commit_id)
            return version

        monkeypatch.setattr(TemporalReader, "system_horizon", count_horizon)
        monkeypatch.setattr(TemporalReader, "decode_version", count_decode)

        with graph.transaction() as tx:
            pairs = list(tx.temporal.iter_node_versions_batch(["n-5", "n-20", "missing", "n-5"]))
        assert horizon_calls == 1
        grouped = _group_by_id(pairs)
        assert [v.version_id for v in grouped["n-5"]] == [
            first.versions[5].version_id,
            second.versions[0].version_id,
        ]
        assert [v.version_id for v in grouped["n-20"]] == [first.versions[20].version_id]
        assert "missing" not in grouped
        # Commit 1 used catalog-targeted decode for just the 2 matched ordinals (5 and 20),
        # never decoding all 64 versions of commit 1.
        assert decoded_commits.count(1) == 2


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_batch_parity_across_backends_kinds_horizons_and_retractions(tmp_path, backend, module):
    pytest.importorskip(module)
    with _make_graph(tmp_path, backend) as graph:
        # Empty store parity.
        assert list(graph.temporal.iter_node_versions_batch(["a", "b"])) == []
        assert list(graph.temporal.iter_edge_versions_batch(["e1"])) == []
        assert list(graph.epistemic.iter_claim_versions_batch(["c1"])) == []

        c1 = graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node("a", {"v": [1]}), (0, None), horizons={"epoch": 1}),
            NodeVersionWrite.assertion(Node("b", {"v": [2]}), (0, None), horizons={"epoch": 2}),
            EdgeVersionWrite.assertion(
                Edge("e1", "a", "b", {"type": "LINKS", "w": [1]}), (0, None), horizons={"epoch": 1}
            ),
            ClaimVersionWrite.assertion(
                Claim("a", "rel", "b", "positive", "agent-1"), (0, None), horizons={"epoch": 1}
            ),
        ])
        claim_id = c1.versions[3].logical_id
        c2 = graph.temporal.commit_versions([
            NodeVersionWrite(
                VersionOperation.CORRECT,
                "a",
                (0, None),
                node=Node("a", {"v": [1, 2]}),
                supersedes_version_id=c1.versions[0].version_id,
                horizons={"epoch": 3},
            ),
            NodeVersionWrite(VersionOperation.RETRACT, "b", (10, None), reason="removed"),
            EdgeVersionWrite(
                VersionOperation.CORRECT,
                "e1",
                (0, None),
                edge=Edge("e1", "a", "b", {"type": "LINKS", "w": [2]}),
                supersedes_version_id=c1.versions[2].version_id,
                horizons={"epoch": 3},
            ),
            ClaimVersionWrite(
                VersionOperation.RETRACT,
                claim_id,
                (10, None),
                reason="withdrawn",
            ),
        ])

        for kwargs in (
            {},
            {"through_commit": 0},
            {"through_commit": c1.commit_id},
            {"through_commit": c2.commit_id},
            {"system_time": c1.system_time},
            {"system_time": c2.system_time},
            {"horizon_policy": HorizonPolicy(bounds=(("epoch", HorizonBound.at_most(2)),), missing="exclude")},
            {"horizon_policy": HorizonPolicy(bounds=(("epoch", HorizonBound.at_most(2)),), missing="include")},
        ):
            # Nodes
            node_ids = ["b", "a", "missing", "a"]
            batch_nodes = _group_by_id(graph.temporal.iter_node_versions_batch(node_ids, **kwargs))
            for lid in ("a", "b", "missing"):
                expected = list(graph.temporal.iter_node_versions(lid, **kwargs))
                assert [v.version_id for v in batch_nodes.get(lid, [])] == [v.version_id for v in expected]
            # Edges
            edge_ids = ["e1", "missing-edge", "e1"]
            batch_edges = _group_by_id(graph.temporal.iter_edge_versions_batch(edge_ids, **kwargs))
            for lid in ("e1", "missing-edge"):
                expected = list(graph.temporal.iter_edge_versions(lid, **kwargs))
                assert [v.version_id for v in batch_edges.get(lid, [])] == [v.version_id for v in expected]
            # Claims
            claim_ids = [claim_id, "missing-claim", claim_id]
            batch_claims = _group_by_id(graph.epistemic.iter_claim_versions_batch(claim_ids, **kwargs))
            for cid in (claim_id, "missing-claim"):
                expected = list(graph.epistemic.iter_claim_versions(cid, **kwargs))
                assert [v.version_id for v in batch_claims.get(cid, [])] == [v.version_id for v in expected]

        # Mutation isolation: mutating returned node/edge does not poison later reads.
        (_, first_a), = [(lid, v) for lid, v in graph.temporal.iter_node_versions_batch(["a"], through_commit=1)]
        assert first_a.node is not None
        first_a.node.properties["v"].append(999)
        (_, reread_a), = [(lid, v) for lid, v in graph.temporal.iter_node_versions_batch(["a"], through_commit=1)]
        assert reread_a.node is not None and reread_a.node.properties["v"] == [1]


def test_batch_read_your_own_writes_inside_single_transaction(tmp_path):
    pytest.importorskip("lmdb")
    with _make_graph(tmp_path, "lmdb") as graph:
        with graph.transaction() as tx:
            assert list(tx.temporal.iter_node_versions_batch(["n1", "n2"])) == []
            written = tx.temporal.put_node_version(Node("n1", {"step": 1}), valid=(0, None))
            after = _group_by_id(tx.temporal.iter_node_versions_batch(["n1", "n2"]))
            assert [v.version_id for v in after["n1"]] == [written.version_id]
            assert "n2" not in after


def test_batch_read_view_respects_horizon_pin_and_policy(tmp_path):
    pytest.importorskip("lmdb")
    with _make_graph(tmp_path, "lmdb") as graph:
        c1 = graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node("n1"), (0, None), horizons={"epoch": 1}),
            NodeVersionWrite.assertion(Node("n2"), (0, None), horizons={"epoch": 5}),
        ])
        graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node("n3"), (0, None), horizons={"epoch": 1}),
        ])
        policy = HorizonPolicy(bounds=(("epoch", HorizonBound.at_most(2)),), missing="exclude")
        with graph.current_read_view(capture_provenance=False) as snap:
            with snap.temporal.open_read_view(
                snap,
                manifest=snap.manifest,
                database_id=snap.database_id,
                valid_time=0,
                through_commit=c1.commit_id,
                horizon_policy=policy,
            ) as view:
                grouped = _group_by_id(view.iter_node_versions_batch(["n1", "n2", "n3"]))
                assert list(grouped) == ["n1"]
                assert [v.version_id for v in grouped["n1"]] == [c1.versions[0].version_id]


def test_batch_input_validation_and_empty_noop(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    with _make_graph(tmp_path, "lmdb") as graph:
        graph.temporal.put_node_version(Node("n1"), valid=(0, None))
        horizon_calls = 0
        orig_horizon = TemporalReader.system_horizon

        def count_horizon(reader, *args, **kwargs):
            nonlocal horizon_calls
            horizon_calls += 1
            return orig_horizon(reader, *args, **kwargs)

        monkeypatch.setattr(TemporalReader, "system_horizon", count_horizon)
        assert list(graph.temporal.iter_node_versions_batch([])) == []
        assert horizon_calls == 0

        # Invalid arguments still raise even when logical_ids is empty.
        with pytest.raises(ValueError, match="either system_time or through_commit"):
            graph.temporal.iter_node_versions_batch([], system_time=0, through_commit=1)
        with pytest.raises(ValueError, match="non-negative integer"):
            graph.temporal.iter_node_versions_batch([], through_commit=-1)
        with pytest.raises(ValueError, match="non-negative integer"):
            graph.temporal.iter_node_versions_batch([], through_commit=True)
        with pytest.raises(TypeError, match="iterable of logical IDs"):
            graph.temporal.iter_node_versions_batch("n1")
        with pytest.raises(TemporalVersionError):
            graph.temporal.iter_node_versions_batch([""])


def test_batch_fails_closed_on_stale_or_corrupt_indexes(tmp_path):
    pytest.importorskip("lmdb")
    with _make_graph(tmp_path, "lmdb") as graph:
        graph.temporal.put_node_version(Node("n1"), valid=(0, None), index_mode="defer")
        with pytest.raises(RuntimeError, match="stale indexes require rebuild"):
            list(graph.temporal.iter_node_versions_batch(["brand-new"]))

        graph.temporal.rebuild_temporal_indexes()
        assert list(graph.temporal.iter_node_versions_batch(["brand-new"])) == []

        # Corrupt logical-commit range index entry pointing "brand-new" to "n1"'s locator.
        generation = graph.temporal.index_generation()
        idx = indexes.index_name(indexes.LOGICAL_COMMIT_INDEX, generation)
        loc = graph.temporal.locator(1, 0)
        graph.store.put_range_index_entry(idx, [b"n", b"brand-new"], loc, loc)
        with pytest.raises(TemporalCorruptionError, match="logical index locator does not match"):
            list(graph.temporal.iter_node_versions_batch(["brand-new"]))
