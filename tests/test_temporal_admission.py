"""Strict-miss reuse must not bypass current-byte or index verification."""

import pytest

from gestaltdb._graph import temporal_admission as admission
from gestaltdb._graph import temporal_indexes as indexes
from gestaltdb._graph.temporal_keys import _TEMPORAL_RECORD_PREFIX
from gestaltdb._graph.temporal_reads import TemporalReader
from gestaltdb.graphdb import GraphDB, Node
from gestaltdb.kvstores import LMDBTransactionStore, PyRexTransactionStore
from gestaltdb.versioning import NodeVersionWrite, TemporalCorruptionError, VersionOperation


MISSING = "00000000-0000-4000-8000-000000000001"


TX_BACKENDS = [
    pytest.param(("lmdb", "lmdb", {}), id="lmdb"),
    pytest.param(("pyrex", "pyrex", {"transactional": True}), id="pyrex-tx"),
]


@pytest.fixture(params=TX_BACKENDS)
def graph(request, tmp_path, monkeypatch):
    backend, module, options = request.param
    pytest.importorskip(module)
    monkeypatch.setenv(admission.EXPERIMENT_ENV, "1")
    with GraphDB.create(
        tmp_path / f"graph-{backend}",
        backend=backend,
        serializer="json",
        backend_options=options,
    ) as db:
        yield db


@pytest.fixture
def decodes(monkeypatch):
    calls = []
    original = TemporalReader.decode_version

    def observe(reader, envelope):
        version = original(reader, envelope)
        calls.append(version.commit_id)
        return version

    monkeypatch.setattr(TemporalReader, "decode_version", observe)
    return calls


def _write(graph, i, width=1, **kwargs):
    return graph.temporal.commit_versions([
        NodeVersionWrite.assertion(Node(f"n-{i}-{j}", {"payload": [1]}), (0, None)) for j in range(width)
    ], **kwargs)


def _lookup(graph, horizon, ids=(MISSING,)):
    with graph.transaction() as tx:
        return tx.temporal.get_versions_through_batch(ids, horizon)


def test_repeated_miss_checks_only_new_members_after_append(graph, decodes):
    _write(graph, 1, 8)
    _write(graph, 2, 8)
    # Exercise AdmissionCatalogMemo fallback directly when sequence coverage is absent.
    graph.temporal._version_coverage_owner = None
    graph.temporal._admission_owner.clear()
    decodes.clear()
    assert _lookup(graph, 2) == {MISSING: None}
    assert len(decodes) == 16
    assert graph.temporal._admission_owner.retained_bytes > 0
    decodes.clear()
    latest = _write(graph, 3).versions[0]
    decodes.clear()
    assert _lookup(graph, 2, (latest.version_id,)) == {latest.version_id: None}
    assert not decodes
    assert _lookup(graph, 3) == {MISSING: None}
    assert decodes == [3]
    found = _lookup(graph, 3, (latest.version_id, MISSING))
    assert found[MISSING] is None and found[latest.version_id].version_id == latest.version_id
    found[latest.version_id].node.properties["payload"].append(2)
    assert _lookup(graph, 3, (latest.version_id,))[latest.version_id].node.properties["payload"] == [1]


@pytest.mark.parametrize("fault", ["omitted-locator", "marker", "descriptor", "unrelated-envelope"])
def test_warm_miss_does_not_mask_corruption(graph, fault):
    _write(graph, 1)
    target = _write(graph, 2, 3).versions[0]
    assert _lookup(graph, 2) == {MISSING: None}
    ids = (MISSING,)
    if fault == "omitted-locator":
        ids = (target.version_id,)
        generation = graph.temporal.reader()._usable_version_index_generation(2)
        name = indexes.index_name(indexes.VERSION_INDEX, generation)
        graph.store.delete_index_entry(name, [target.version_id.encode("ascii")], graph.temporal.locator(2, 0))
        error = "omitted authenticated membership"
    else:
        keys = {
            "marker": graph.temporal.visible_key(2),
            "descriptor": graph.temporal.commit_key(2),
            "unrelated-envelope": graph.temporal.record_key(2, 2),
        }
        graph.store.put_metadata(keys[fault], b"corrupt")
        error = "marker does not match|record is missing or corrupt"
    with graph.transaction() as tx:
        with pytest.raises(TemporalCorruptionError, match=error):
            tx.temporal.get_versions_through_batch(ids, 2)
        assert not graph.temporal._admission_owner.retained_bytes


def test_scan_beyond_capacity_keeps_a_prefix_warm(graph, decodes, monkeypatch):
    monkeypatch.setattr(admission, "_MAX_COMMITS", 2)
    monkeypatch.setattr(admission, "_MAX_BYTES", 2048)
    # Exercise AdmissionCatalogMemo capacity behavior when sequence coverage is absent.
    graph.temporal._version_coverage_owner = None
    for i in range(4):
        _write(graph, i)
    assert _lookup(graph, 4) == {MISSING: None}
    memo = graph.temporal._admission_owner
    assert list(memo._entries) == [1, 2]
    assert 0 < memo.retained_bytes <= 2048
    for _ in range(2):
        decodes.clear()
        assert _lookup(graph, 4) == {MISSING: None}
        assert decodes == [3, 4]


def test_rollback_retires_evidence_and_deferred_index_still_falls_back(graph, decodes):
    _write(graph, 1)
    _lookup(graph, 1)
    with pytest.raises(RuntimeError, match="rollback"):
        with graph.transaction() as tx:
            tx.temporal.get_versions_through_batch((MISSING,), 1)
            raise RuntimeError("rollback")
    assert not graph.temporal._admission_owner.retained_bytes
    _lookup(graph, 1)
    _write(graph, 2, index_mode="defer")
    decodes.clear()
    assert _lookup(graph, 2) == {MISSING: None}
    assert decodes == [1, 2]


def test_non_stock_codec_does_not_inherit_warm_checks(graph, monkeypatch):
    _write(graph, 1)
    _lookup(graph, 1)

    def reject(_payload):
        raise ValueError("custom codec")

    monkeypatch.setattr(graph.serializer, "deserialize", reject)
    with pytest.raises(TemporalCorruptionError, match="cannot decode temporal node payload"):
        _lookup(graph, 1)


def test_targeted_version_and_metadata_do_not_materialize_the_commit(graph, decodes):
    written = _write(graph, 1, 64, metadata={"audit": {"values": [1]}})
    _lookup(graph, 1)
    decodes.clear()
    with graph.transaction() as tx:
        locator = tx.temporal.locator(1, 23)
        version = tx.temporal.get_version_at(locator)
        assert version.version_id == written.versions[23].version_id
        assert decodes == [1]
        metadata = tx.temporal.get_temporal_commit_metadata(1)
        assert metadata == {"audit": {"values": (1,)}}
        with pytest.raises(TypeError):
            metadata["audit"]["values"] = ()
        assert decodes == [1]
        version.node.properties["payload"].append(2)
        assert tx.temporal.get_version_at(locator).node.properties["payload"] == [1]
        assert not tx.temporal.reader().commit_cache


@pytest.mark.parametrize("metadata", [True, False], ids=["metadata", "version"])
def test_targeted_read_still_checks_unrelated_envelopes(graph, decodes, metadata):
    _write(graph, 1, 8)
    _lookup(graph, 1)
    graph.store.put_metadata(graph.temporal.record_key(1, 7), b"corrupt")
    decodes.clear()
    with graph.transaction() as tx:
        with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
            if metadata:
                tx.temporal.get_temporal_commit_metadata(1)
            else:
                tx.temporal.get_version_at(tx.temporal.locator(1, 0))
        assert not decodes


def test_metadata_with_supersession_still_checks_target(graph):
    first = graph.temporal.put_node_version(Node("n"), valid=(0, None))
    graph.temporal.commit_versions([
        NodeVersionWrite(VersionOperation.CORRECT, "n", (0, None),
                         node=Node("n"), supersedes_version_id=first.version_id)
    ])
    _lookup(graph, 2)
    graph.store.put_metadata(graph.temporal.record_key(1, 0), b"corrupt")
    with graph.transaction() as tx:
        with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
            tx.temporal.get_temporal_commit_metadata(2)


def test_linked_metadata_groups_target_verification_by_commit(graph, decodes, monkeypatch):
    first = _write(graph, 1, 64)
    graph.temporal.commit_versions([
        NodeVersionWrite(VersionOperation.CORRECT, target.logical_id, (0, None),
                         node=Node(target.logical_id), supersedes_version_id=target.version_id)
        for target in (first.versions[2], first.versions[40])
    ], metadata={"audit": "correction"})
    _lookup(graph, 2)
    decodes.clear()
    tx_cls = (
        PyRexTransactionStore
        if type(graph.store).__name__ == "PyRexStore"
        else LMDBTransactionStore
    )
    read = tx_cls.get_metadata
    reads = []

    def observe(store, key):
        if key.startswith(_TEMPORAL_RECORD_PREFIX + first.commit_id.to_bytes(8, "big")):
            reads.append(key)
        return read(store, key)

    monkeypatch.setattr(tx_cls, "get_metadata", observe)
    with graph.transaction() as tx:
        assert tx.temporal.get_temporal_commit_metadata(2) == {"audit": "correction"}
    assert decodes.count(1) == 2
    assert decodes.count(2) == 2
    if type(graph.store).__name__ == "PyRexStore":
        assert len(reads) == len(set(reads)) == 64
    else:
        # Clean LMDB commit already MVCC-verified commit 1, so only the 2 targeted records read.
        assert len(reads) == len(set(reads)) == 2
        # After an external/raw write advances MVCC sequence, all 64 sibling records are re-verified once.
        reads.clear()
        graph.store.put_metadata(b"external:probe", b"1")
        with graph.transaction() as tx:
            assert tx.temporal.get_temporal_commit_metadata(2) == {"audit": "correction"}
        assert len(reads) == len(set(reads)) == 64


@pytest.mark.parametrize("fault", ["wrong-ordinal", "duplicate-locator", "unrelated-envelope"])
def test_grouped_index_hits_preserve_authentication(graph, fault):
    first = _write(graph, 1, 8)
    target = first.versions[0]
    ids = (target.version_id, first.versions[2].version_id)
    _lookup(graph, 1)
    if fault == "unrelated-envelope":
        graph.store.put_metadata(graph.temporal.record_key(1, 7), b"corrupt")
        match = "record is missing or corrupt"
    else:
        generation = graph.temporal.reader()._usable_version_index_generation(1)
        name = indexes.index_name(indexes.VERSION_INDEX, generation)
        parts = [target.version_id.encode("ascii")]
        if fault == "wrong-ordinal":
            graph.store.delete_index_entry(name, parts, graph.temporal.locator(1, 0))
        graph.store.put_index_entry(name, parts, graph.temporal.locator(1, 1))
        match = "duplicate locators" if fault == "duplicate-locator" else "does not match its authenticated version"
    with pytest.raises(TemporalCorruptionError, match=match):
        _lookup(graph, 1, ids)
