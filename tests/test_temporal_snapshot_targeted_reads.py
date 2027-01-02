"""Tests for targeted single-version and metadata reads on pinned snapshots (GH #636)."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager

import pytest

from gestaltdb._graph import temporal_reads as _reads
from gestaltdb._graph import temporal_snapshot_reads as _snapshot_reads
from gestaltdb._graph.entities import Edge, Node
from gestaltdb._graph.temporal_keys import _TEMPORAL_COMMIT_PREFIX, _TEMPORAL_RECORD_PREFIX
from gestaltdb._graph.temporal_reads import TemporalReader
from gestaltdb.graphdb import GraphDB
from gestaltdb.kvstores import LMDBReadSnapshotStore, PyRexReadSnapshotStore
from gestaltdb.versioning import (
    EdgeVersionWrite,
    NodeVersionWrite,
    TemporalCorruptionError,
    VersionOperation,
    canonical_json_bytes,
    encode_version_envelope,
)


SNAPSHOT_BACKENDS = [
    pytest.param(("lmdb", "lmdb", {}, LMDBReadSnapshotStore), id="lmdb"),
    pytest.param(
        ("pyrex", "pyrex", {"transactional": True}, PyRexReadSnapshotStore), id="pyrex-tx"
    ),
]


@pytest.fixture(params=SNAPSHOT_BACKENDS)
def graph(request, tmp_path):
    backend, module, options, _snapshot_cls = request.param
    pytest.importorskip(module)
    with GraphDB.create(
        tmp_path / f"graph-{backend}",
        backend=backend,
        serializer="json",
        backend_options=options,
    ) as db:
        yield db


def _snapshot_store_cls(graph: GraphDB):
    return (
        PyRexReadSnapshotStore
        if type(graph.store).__name__ == "PyRexStore"
        else LMDBReadSnapshotStore
    )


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


def _seed_wide_commits(graph: GraphDB, commits: int, width: int):
    written = []
    for c in range(commits):
        commit = graph.temporal.commit_versions(
            [
                NodeVersionWrite.assertion(
                    Node(f"n-{c}-{i}", {"vals": [c, i], "pad": "x" * 64}),
                    (0, None),
                )
                for i in range(width)
            ],
            metadata={"batch": c, "nested": {"tags": [f"t-{c}"]}},
        )
        written.append(commit)
    return written


def test_snapshot_targeted_reads_decode_only_requested_versions_without_cache_thrash(
    graph, monkeypatch
):
    written = _seed_wide_commits(graph, commits=10, width=64)
    # Prime handle prefix verification via one view open.
    with graph.current_read_view(capture_provenance=False) as snap, _open_view(snap):
        pass

    decoded: list[tuple[int, int]] = []
    orig_decode = TemporalReader.decode_version

    def count_decode(reader, envelope):
        version = orig_decode(reader, envelope)
        decoded.append((version.commit_id, version.commit_ordinal))
        return version

    monkeypatch.setattr(TemporalReader, "decode_version", count_decode)

    # Tighten commit_cache budget so full-commit decoding would thrash heavily.
    monkeypatch.setattr(_reads, "_COMMIT_CACHE_MAX_ENTRIES", 2)

    with graph.current_read_view(capture_provenance=False) as snap, _open_view(snap) as view:
        # Open view decoded only the horizon commit (commit 10) per #630 contract.
        decoded.clear()
        descriptor_reads = 0
        record_reads = 0
        snapshot_cls = _snapshot_store_cls(graph)
        orig_get = snapshot_cls.get_metadata

        def count_meta(store, key):
            nonlocal descriptor_reads, record_reads
            if key.startswith(_TEMPORAL_COMMIT_PREFIX):
                descriptor_reads += 1
            elif key.startswith(_TEMPORAL_RECORD_PREFIX):
                record_reads += 1
            return orig_get(store, key)

        monkeypatch.setattr(snapshot_cls, "get_metadata", count_meta)

        # Read 1 targeted version from each of the first 9 wide commits (not in commit_cache).
        for c in range(9):
            target = written[c].versions[17]
            found, = view.iter_node_versions(target.logical_id)
            assert found.version_id == target.version_id
            assert found.node is not None and found.node.properties["vals"] == [c, 17]

        assert len(decoded) == 9
        assert decoded == [(c + 1, 17) for c in range(9)]
        # On LMDB, authorized commits already populated MVCCSnapshotCache (0 descriptor reads);
        # on PyRex-tx, first targeted read parses each descriptor once and caches it.
        expected_desc_reads = 0 if type(graph.store).__name__ == "LMDBStore" else 9
        assert descriptor_reads == expected_desc_reads
        assert record_reads == 9
        # Commit cache did NOT thrash with the 9 wide commits.
        assert all(commit_id == 10 for _, commit_id in snap.temporal._commit_cache)

        # Second targeted lookup into the same 9 commits reuses cached descriptors (0 descriptor reads).
        decoded.clear()
        descriptor_reads = 0
        record_reads = 0
        locators = [snap.temporal.locator(c + 1, 42) for c in range(9)]
        batch = snap.temporal.get_versions_at(locators)
        assert len(batch) == 9
        for c, loc in enumerate(locators):
            ver = batch[loc]
            assert ver is not None and ver.version_id == written[c].versions[42].version_id
        assert decoded == [(c + 1, 42) for c in range(9)]
        assert descriptor_reads == 0
        assert record_reads == 9

    # Snapshot exit clears descriptor cache.
    assert snap.temporal._snapshot_descriptors is not None
    assert len(snap.temporal._snapshot_descriptors) == 0


def test_snapshot_metadata_skips_full_decode_for_assertion_commits_and_checks_supersession(
    graph, monkeypatch
):
    first = graph.temporal.commit_versions(
        [NodeVersionWrite.assertion(Node(f"a-{i}"), (0, None)) for i in range(64)],
        metadata={"kind": "seed", "items": [1, 2]},
    )
    second = graph.temporal.commit_versions(
        [
            NodeVersionWrite(
                VersionOperation.CORRECT,
                "a-3",
                (0, None),
                node=Node("a-3", {"updated": True}),
                supersedes_version_id=first.versions[3].version_id,
            ),
            NodeVersionWrite(
                VersionOperation.CORRECT,
                "a-40",
                (0, None),
                node=Node("a-40", {"updated": True}),
                supersedes_version_id=first.versions[40].version_id,
            ),
        ],
        metadata={"kind": "correction"},
    )
    third = graph.temporal.commit_versions(
        [NodeVersionWrite.assertion(Node(f"b-{i}"), (0, None)) for i in range(16)],
        metadata={"kind": "tail"},
    )

    # Warm prefix verification on the handle.
    with graph.current_read_view(capture_provenance=False) as snap, _open_view(snap):
        pass

    decoded_commits: list[int] = []
    orig_decode = TemporalReader.decode_version

    def count_decode(reader, envelope):
        version = orig_decode(reader, envelope)
        decoded_commits.append(version.commit_id)
        return version

    monkeypatch.setattr(TemporalReader, "decode_version", count_decode)

    with graph.current_read_view(capture_provenance=False) as snap, _open_view(
        snap, through_commit=second.commit_id
    ) as view:
        decoded_commits.clear()
        meta1 = view.get_temporal_commit_metadata(first.commit_id)
        assert meta1 == {"kind": "seed", "items": (1, 2)}
        with pytest.raises(TypeError):
            meta1["items"] = ()  # type: ignore[index]
        # Zero decodes for assertion-only commit 1!
        assert decoded_commits == []
        # Commit 3 is beyond view.commit_horizon -> None.
        assert view.get_temporal_commit_metadata(third.commit_id) is None
        with pytest.raises(ValueError, match="positive integer"):
            view.get_temporal_commit_metadata(0)

    # Standalone warm snapshot without open_read_view: commit 1 still takes 0 decodes,
    # and commit 2 (which has 2 supersession links into 64-version commit 1) validates
    # supersession targets using targeted snapshot decode (only 2 decodes in commit 1, not 64!).
    with graph.current_read_view(capture_provenance=False) as snap:
        decoded_commits.clear()
        assert snap.temporal.get_temporal_commit_metadata(first.commit_id) == {
            "kind": "seed",
            "items": (1, 2),
        }
        assert decoded_commits == []
        assert snap.temporal.get_temporal_commit_metadata(second.commit_id) == {
            "kind": "correction"
        }
        assert decoded_commits.count(second.commit_id) == 2
        assert decoded_commits.count(first.commit_id) == 2

    # Corrupting a superseded target in commit 1 must still fail commit 2's metadata read.
    graph.store.put_metadata(graph.temporal.record_key(first.commit_id, 3), b"corrupt")
    with graph.current_read_view(capture_provenance=False) as snap:
        with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
            snap.temporal.get_temporal_commit_metadata(second.commit_id)


@pytest.mark.parametrize(
    "fault",
    ["corrupt-target", "corrupt-sibling", "missing-target", "corrupt-descriptor", "out-of-range"],
)
def test_cold_snapshot_targeted_decode_fails_closed_on_corruption(graph, fault):
    _seed_wide_commits(graph, commits=1, width=8)
    # Never opened a read view -> cold snapshot must still verify all sibling digests on first touch.
    if fault == "corrupt-target":
        graph.store.put_metadata(graph.temporal.record_key(1, 2), b"corrupt")
        locator = graph.temporal.locator(1, 2)
        match = "record is missing or corrupt"
    elif fault == "corrupt-sibling":
        graph.store.put_metadata(graph.temporal.record_key(1, 7), b"corrupt")
        locator = graph.temporal.locator(1, 2)
        match = "record is missing or corrupt"
    elif fault == "missing-target":
        graph.store.delete_metadata(graph.temporal.record_key(1, 2))
        locator = graph.temporal.locator(1, 2)
        match = "record is missing or corrupt"
    elif fault == "corrupt-descriptor":
        graph.store.put_metadata(graph.temporal.commit_key(1), b"not-json")
        locator = graph.temporal.locator(1, 2)
        match = "marker does not match"
    else:
        locator = graph.temporal.locator(1, 99)
        match = "ordinal is out of range"

    with graph.current_read_view(capture_provenance=False) as snap:
        with pytest.raises(TemporalCorruptionError, match=match):
            snap.temporal.get_version_at(locator)
        assert snap.temporal._snapshot_descriptors is not None
        assert len(snap.temporal._snapshot_descriptors) == 0


def test_snapshot_targeted_decode_detects_forged_descriptor_identity_mismatch(graph):
    written = _seed_wide_commits(graph, commits=1, width=2)[0]
    # Forge record 0 with a mismatched commit_ordinal while updating descriptor + marker SHA-256.
    bad_header = {
        "entity_kind": "node",
        "version_id": written.versions[0].version_id,
        "logical_id": "n-0-0",
        "valid_from_us": 0,
        "valid_to_us": None,
        "commit_id": 1,
        "commit_ordinal": 1,  # Mismatches stored ordinal 0!
        "system_time_us": written.system_time.epoch_microseconds,
        "operation": "assert",
        "payload_hash": written.versions[0].payload_hash,
    }
    payload = graph.temporal.reader().entity_serializer.serialize(Node("n-0-0"), "Node")
    forged_env = encode_version_envelope(bad_header, payload)
    env1 = graph.store.get_metadata(graph.temporal.record_key(1, 1))
    assert env1 is not None
    forged_desc = canonical_json_bytes({
        "format_version": 1,
        "commit_id": 1,
        "system_time_us": written.system_time.epoch_microseconds,
        "metadata": {},
        "version_ids": [written.versions[0].version_id, written.versions[1].version_id],
        "record_digests": [
            hashlib.sha256(forged_env).hexdigest(),
            hashlib.sha256(env1).hexdigest(),
        ],
    })
    graph.store.put_metadata(graph.temporal.record_key(1, 0), forged_env)
    graph.store.put_metadata(graph.temporal.commit_key(1), forged_desc)
    graph.store.put_metadata(graph.temporal.visible_key(1), hashlib.sha256(forged_desc).digest())

    with graph.current_read_view(capture_provenance=False) as snap:
        with pytest.raises(TemporalCorruptionError, match="does not match its descriptor"):
            snap.temporal.get_version_at(snap.temporal.locator(1, 0))


def test_snapshot_targeted_decode_bypasses_custom_or_replaced_serializer(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    # 1. Replaced serializer on JSON graph must bypass targeted path.
    with GraphDB.create(tmp_path / "json_db", backend="lmdb", serializer="json") as db:
        _seed_wide_commits(db, commits=1, width=4)
        orig = db.serializer.deserialize

        def reject_sibling(payload):
            if b"n-0-3" in payload:
                raise ValueError("custom decoder rejects sibling")
            return orig(payload)

        monkeypatch.setattr(db.serializer, "deserialize", reject_sibling)
        with db.current_read_view(capture_provenance=False) as snap:
            # Because custom decoder is active, targeted path is bypassed and full commit decode runs.
            with pytest.raises(TemporalCorruptionError, match="cannot decode temporal node payload"):
                snap.temporal.get_version_at(snap.temporal.locator(1, 0))

    # 2. Non-JSON serializer (pickle) works via standard fallback with exact parity.
    with GraphDB.create(tmp_path / "pkl_db", backend="lmdb", serializer="pickle") as db:
        written = _seed_wide_commits(db, commits=2, width=4)
        with db.current_read_view(capture_provenance=False) as snap:
            loc = snap.temporal.locator(1, 2)
            found = snap.temporal.get_version_at(loc)
            assert found is not None and found.version_id == written[0].versions[2].version_id


def test_snapshot_mutation_isolation_descriptor_bounds_and_full_scan_parity(graph, monkeypatch):
    written = _seed_wide_commits(graph, commits=5, width=8)
    edge_commit = graph.temporal.commit_versions([
        EdgeVersionWrite.assertion(Edge("e1", "n-0-0", "n-0-1", {"type": "T", "tags": ["a"]}), (0, None))
    ])

    # Mutation isolation on targeted snapshot reads (no copy_payload needed because freshly decoded).
    with graph.current_read_view(capture_provenance=False) as snap:
        loc = snap.temporal.locator(1, 0)
        first_read = snap.temporal.get_version_at(loc)
        assert first_read is not None and first_read.node is not None
        first_read.node.properties["vals"].append(999)
        second_read = snap.temporal.get_version_at(loc)
        assert second_read is not None and second_read.node is not None
        assert second_read.node.properties["vals"] == [0, 0]

    # Descriptor cache respects entry and byte bounds cleanly.
    monkeypatch.setattr(_snapshot_reads, "_MAX_DESCRIPTORS", 2)
    with graph.current_read_view(capture_provenance=False) as snap:
        cache = snap.temporal._snapshot_descriptors
        assert cache is not None
        for cid in range(1, 6):
            v = snap.temporal.get_version_at(snap.temporal.locator(cid, 0))
            assert v is not None and v.version_id == written[cid - 1].versions[0].version_id
            assert len(cache) <= 2

    # Oversized descriptor budget still succeeds uncached.
    monkeypatch.setattr(_snapshot_reads, "_MAX_DESCRIPTOR_BYTES", 1)
    with graph.current_read_view(capture_provenance=False) as snap:
        cache = snap.temporal._snapshot_descriptors
        assert cache is not None
        v = snap.temporal.get_version_at(snap.temporal.locator(1, 0))
        assert v is not None and v.version_id == written[0].versions[0].version_id
        assert len(cache) == 0

    # Full-scan parity between pinned view and live graph.
    with graph.current_read_view(capture_provenance=False) as snap, _open_view(snap) as view:
        assert [v.version_id for v in view.iter_node_versions()] == [
            v.version_id for v in graph.temporal.iter_node_versions()
        ]
        assert [v.version_id for v in view.iter_edge_versions()] == [
            edge_commit.versions[0].version_id
        ]


def test_plain_pyrex_does_not_enable_snapshot_or_admission_owners(tmp_path, monkeypatch):
    pytest.importorskip("pyrex")
    from gestaltdb._graph import temporal_admission as admission

    monkeypatch.setenv(admission.EXPERIMENT_ENV, "1")
    with GraphDB.create(
        tmp_path / "plain_pyrex",
        backend="pyrex",
        serializer="json",
        backend_options={"transactional": False},
    ) as db:
        assert db.temporal._view_prefix_owner is None
        assert db.temporal._admission_owner is None
        assert db.temporal._snapshot_descriptors is None


def test_fast_payload_clone_preserves_detachment_cycles_and_subclasses():
    from gestaltdb._graph.temporal_snapshot_reads import clone_edge_payload, clone_node_payload

    nested = {"list": [1, {"k": (2, [3])}], "bytes": b"abc", "none": None}
    node = Node("n1", nested, labels=["A", "B"])
    cloned_node = clone_node_payload(node)
    assert cloned_node is not node
    assert cloned_node.get_id == "n1"
    assert cloned_node.labels == ("A", "B")
    cloned_node.properties["list"][1]["k"][1].append(99)  # type: ignore[index]
    assert node.properties["list"][1]["k"][1] == [3]  # type: ignore[index]

    # Cyclic container falls back cleanly via depth guard to copy.deepcopy.
    cyclic: list[object] = []
    cyclic.append(cyclic)
    cyclic_node = Node("cyc", {"self": cyclic})
    cloned_cyclic = clone_node_payload(cyclic_node)
    assert cloned_cyclic.properties["self"] is not cyclic
    assert cloned_cyclic.properties["self"][0] is cloned_cyclic.properties["self"]  # type: ignore[index]

    # Edge with embedded Node endpoint and subclass fallback.
    edge = Edge("e1", node, "n2", {"type": "T", "tags": ["x"]})
    cloned_edge = clone_edge_payload(edge)
    assert cloned_edge is not edge
    assert cloned_edge.source is not node and isinstance(cloned_edge.source, Node)
    cloned_edge.properties["tags"].append("y")  # type: ignore[union-attr]
    assert edge.properties["tags"] == ["x"]

    class CustomNode(Node):
        pass

    sub = CustomNode("sub", {"v": [1]})
    cloned_sub = clone_node_payload(sub)
    assert type(cloned_sub) is CustomNode
    assert cloned_sub is not sub
    cloned_sub.properties["v"].append(2)  # type: ignore[union-attr]
    assert sub.properties["v"] == [1]


def test_mvcc_snapshot_cache_reuses_wide_descriptors_and_metadata_across_snapshots(
    tmp_path, monkeypatch
):
    pytest.importorskip("lmdb")
    from gestaltdb._graph import temporal_descriptor as _descriptor

    db_path = tmp_path / "wide_meta"
    # Exceed _INLINE_METADATA_THRESHOLD (> 64 KiB) to exercise lazy metadata caching.
    with GraphDB.create(
        db_path, backend="lmdb", serializer="json", backend_options={"map_size": 128 * 1024 * 1024}
    ) as db:
        for c in range(6):
            writes = [
                NodeVersionWrite.assertion(Node(f"e-{c}-{i}", {"i": i}), (0, None))
                for i in range(64)
            ]
            intents = {f"v-{c}-{i}": {"note": "x" * 1200, "idx": i} for i in range(64)}
            db.temporal.commit_versions(writes, metadata={"synirmos_graph": {"intents": intents}})

    with GraphDB.open(db_path, backend_options={"map_size": 128 * 1024 * 1024}) as db:
        locs = [db.temporal.locator(cid, 10) for cid in range(1, 7)]
        parse_desc_calls = 0
        parse_meta_calls = 0
        orig_parse_desc = _descriptor.parse_commit_descriptor
        orig_parse_meta = _descriptor.parse_commit_metadata_only

        def count_desc(*args, **kwargs):
            nonlocal parse_desc_calls
            parse_desc_calls += 1
            return orig_parse_desc(*args, **kwargs)

        def count_meta(*args, **kwargs):
            nonlocal parse_meta_calls
            parse_meta_calls += 1
            return orig_parse_meta(*args, **kwargs)

        monkeypatch.setattr(_snapshot_reads, "parse_commit_descriptor", count_desc)
        monkeypatch.setattr(_snapshot_reads, "parse_commit_metadata_only", count_meta)

        # Prime view prefix verification on one snapshot so subsequent snapshots use targeted path.
        with db.current_read_view(capture_provenance=False) as snap, _open_view(snap):
            pass

        # First targeted snapshot: populates compact descriptors and lazy metadata.
        with db.current_read_view(capture_provenance=False) as snap, _open_view(snap) as view:
            resolved = snap.temporal.get_versions_at(locs)
            assert len(resolved) == 6
            for cid in range(1, 7):
                meta = view.get_temporal_commit_metadata(cid)
                assert meta is not None and "synirmos_graph" in meta
                with pytest.raises(TypeError):
                    meta["synirmos_graph"] = {}  # type: ignore[index]
        assert parse_desc_calls == 6
        assert parse_meta_calls == 6

        # Second snapshot at the exact same MVCC sequence: 0 descriptor/metadata parses or KV reads.
        parse_desc_calls = 0
        parse_meta_calls = 0
        desc_kv_reads = 0
        orig_get = LMDBReadSnapshotStore.get_metadata

        def count_desc_kv(store, key):
            nonlocal desc_kv_reads
            if key.startswith(_TEMPORAL_COMMIT_PREFIX):
                desc_kv_reads += 1
            return orig_get(store, key)

        monkeypatch.setattr(LMDBReadSnapshotStore, "get_metadata", count_desc_kv)
        with db.current_read_view(capture_provenance=False) as snap, _open_view(snap) as view:
            resolved = snap.temporal.get_versions_at(locs)
            assert len(resolved) == 6
            for cid in range(1, 7):
                meta = view.get_temporal_commit_metadata(cid)
                assert meta is not None and "synirmos_graph" in meta
        assert parse_desc_calls == 0
        assert parse_meta_calls == 0
        assert desc_kv_reads == 0

        # Non-standard JSON constant (NaN) in descriptor is rejected on parse.
        with pytest.raises(TemporalCorruptionError, match="invalid temporal commit descriptor"):
            _descriptor.parse_commit_descriptor(
                1,
                b'{"format_version":1,"commit_id":1,"system_time_us":1,"metadata":{"x":NaN},"version_ids":[],"record_digests":[]}',
            )
