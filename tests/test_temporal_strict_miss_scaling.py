"""Default MVCC-sequence-verified O(1) strict-miss admission tests (#627)."""

from __future__ import annotations

import pytest

from gestaltdb._graph import temporal_admission as admission
from gestaltdb._graph import temporal_indexes as indexes
from gestaltdb._graph.temporal_keys import _TEMPORAL_RECORD_PREFIX
from gestaltdb._graph.temporal_reads import TemporalReader
from gestaltdb.graphdb import Edge, GraphDB, Node
from gestaltdb.kvstores import LMDBTransactionStore, PyRexTransactionStore
from gestaltdb.versioning import NodeVersionWrite, TemporalCorruptionError

MISSING = "00000000-0000-4000-8000-000000000001"
MISSING_2 = "00000000-0000-4000-8000-000000000002"

TX_BACKENDS = [
    pytest.param(("lmdb", "lmdb", {}), id="lmdb"),
    pytest.param(("pyrex", "pyrex", {"transactional": True}), id="pyrex-tx"),
]


@pytest.fixture(params=TX_BACKENDS)
def backend_spec(request, monkeypatch):
    backend, module, options = request.param
    pytest.importorskip(module)
    # Explicitly verify default behavior with experimental catalog OFF.
    monkeypatch.delenv(admission.EXPERIMENT_ENV, raising=False)
    return backend, options


@pytest.fixture
def graph(backend_spec, tmp_path):
    backend, options = backend_spec
    with GraphDB.create(
        tmp_path / f"graph-{backend}",
        backend=backend,
        serializer="json",
        backend_options=options,
    ) as db:
        yield db


@pytest.fixture
def decodes(monkeypatch):
    calls: list[int] = []
    original = TemporalReader.decode_version

    def observe(reader, envelope):
        version = original(reader, envelope)
        calls.append(version.commit_id)
        return version

    monkeypatch.setattr(TemporalReader, "decode_version", observe)
    return calls


@pytest.fixture
def record_reads(graph, monkeypatch):
    reads: list[bytes] = []
    tx_cls = (
        PyRexTransactionStore
        if type(graph.store).__name__ == "PyRexStore"
        else LMDBTransactionStore
    )
    original = tx_cls.get_metadata

    def observe(store, key):
        if key.startswith(_TEMPORAL_RECORD_PREFIX):
            reads.append(key)
        return original(store, key)

    monkeypatch.setattr(tx_cls, "get_metadata", observe)
    return reads


def _write(db: GraphDB, idx: int, width: int = 4, **kwargs):
    return db.temporal.commit_versions(
        [
            NodeVersionWrite.assertion(Node(f"n-{idx}-{j}", {"i": idx, "j": j}), (0, None))
            for j in range(width)
        ],
        **kwargs,
    )


def _lookup(db: GraphDB, horizon: int, ids: tuple[str, ...] = (MISSING,)):
    with db.transaction() as tx:
        return tx.temporal.get_versions_through_batch(ids, horizon)


def test_default_strict_miss_is_o1_across_commits_and_current_writes(graph, decodes, record_reads):
    assert graph.temporal._admission_owner is None
    assert graph.temporal._version_coverage_owner is not None
    first = _write(graph, 1, 8).versions[0]
    _write(graph, 2, 8)

    # Synirmos-style transaction: retry check + commit_versions + current put_node/put_edge.
    decodes.clear()
    record_reads.clear()
    with graph.transaction() as tx:
        assert tx.temporal.get_versions_through_batch((MISSING, MISSING_2), 2) == {
            MISSING: None,
            MISSING_2: None,
        }
        assert not decodes
        assert not record_reads
        tx.temporal.commit_versions(
            [NodeVersionWrite.assertion(Node(f"n-3-{j}", {"j": j}), (0, None)) for j in range(8)]
        )
        tx.put_node(Node("cur-a", {"k": 1}))
        tx.put_node(Node("cur-b", {"k": 2}))
        tx.put_edge(Edge("e-1", "cur-a", "cur-b", {"type": "REL"}))

    # Next transaction after current-graph writes + commit_versions stays O(1)!
    decodes.clear()
    record_reads.clear()
    assert _lookup(graph, 3, (MISSING,)) == {MISSING: None}
    assert not decodes
    assert not record_reads

    # Historical horizon (through_commit < latest) never leaks future versions.
    latest = _write(graph, 4, 4).versions[0]
    decodes.clear()
    record_reads.clear()
    assert _lookup(graph, 3, (latest.version_id, MISSING)) == {
        latest.version_id: None,
        MISSING: None,
    }
    assert not decodes
    assert not record_reads

    # Mixed hit + miss decodes only the hit commit, zero strict-miss scans.
    decodes.clear()
    mixed = _lookup(graph, 4, (first.version_id, MISSING))
    assert mixed[first.version_id] is not None
    assert mixed[first.version_id].version_id == first.version_id
    assert mixed[MISSING] is None
    assert set(decodes) == {1}


def test_cold_reopen_verifies_once_then_o1_and_catches_preexisting_omission(backend_spec, tmp_path, decodes):
    backend, options = backend_spec
    db_path = tmp_path / f"cold-{backend}"
    with GraphDB.create(db_path, backend=backend, serializer="json", backend_options=options) as db:
        _write(db, 1, 4)
        c2 = _write(db, 2, 4).versions[0]
        _write(db, 3, 4)

    # Healthy cold reopen: first miss verifies commits 1..3 once, then second miss is O(1).
    with GraphDB.open(db_path, backend_options=options) as db:
        decodes.clear()
        assert _lookup(db, 3) == {MISSING: None}
        assert len(decodes) == 12
        decodes.clear()
        assert _lookup(db, 3) == {MISSING: None}
        assert not decodes
        _write(db, 4, 4)
        decodes.clear()
        assert _lookup(db, 4) == {MISSING: None}
        assert not decodes

        # Now omit commit 2's locator on disk and reopen cold.
        gen = db.temporal.reader()._usable_version_index_generation(4)
        name = indexes.index_name(indexes.VERSION_INDEX, gen)
        db.store.delete_index_entry(name, [c2.version_id.encode("ascii")], db.temporal.locator(2, 0))

    with GraphDB.open(db_path, backend_options=options) as db:
        # Lookup 1 asks for unrelated MISSING: must NOT falsely certify incomplete VERSION_INDEX.
        assert _lookup(db, 4, (MISSING,)) == {MISSING: None}
        # Lookup 2 asks for the omitted version ID: must still detect omission!
        with pytest.raises(TemporalCorruptionError, match="omitted authenticated membership"):
            _lookup(db, 4, (c2.version_id,))


@pytest.mark.parametrize("fault", ["omitted-locator", "marker", "descriptor", "unrelated-envelope"])
def test_external_tamper_invalidates_sequence_coverage(graph, fault):
    _write(graph, 1, 4)
    target = _write(graph, 2, 4).versions[0]
    assert _lookup(graph, 2) == {MISSING: None}
    ids = (MISSING,)
    if fault == "omitted-locator":
        ids = (target.version_id,)
        gen = graph.temporal.reader()._usable_version_index_generation(2)
        name = indexes.index_name(indexes.VERSION_INDEX, gen)
        graph.store.delete_index_entry(name, [target.version_id.encode("ascii")], graph.temporal.locator(2, 0))
        error = "omitted authenticated membership"
    else:
        keys = {
            "marker": graph.temporal.visible_key(2),
            "descriptor": graph.temporal.commit_key(2),
            "unrelated-envelope": graph.temporal.record_key(2, 3),
        }
        graph.store.put_metadata(keys[fault], b"corrupt")
        error = "marker does not match|record is missing or corrupt"
    with pytest.raises(TemporalCorruptionError, match=error):
        _lookup(graph, 2, ids)
    assert graph.temporal._version_coverage_owner.snapshot() is None


@pytest.mark.parametrize("fault", ["omitted-locator", "unrelated-envelope"])
def test_intra_transaction_untrusted_write_taints_coverage(graph, fault):
    _write(graph, 1, 4)
    target = _write(graph, 2, 4).versions[0]
    assert _lookup(graph, 2) == {MISSING: None}

    with graph.transaction() as tx:
        if fault == "omitted-locator":
            gen = tx.temporal.reader()._usable_version_index_generation(2)
            name = indexes.index_name(indexes.VERSION_INDEX, gen)
            tx.store.delete_index_entry(name, [target.version_id.encode("ascii")], tx.temporal.locator(2, 0))
            ids = (target.version_id,)
            error = "omitted authenticated membership"
        else:
            tx.store.put_metadata(tx.temporal.record_key(2, 3), b"corrupt")
            ids = (MISSING,)
            error = "record is missing or corrupt"
        with pytest.raises(TemporalCorruptionError, match=error):
            tx.temporal.get_versions_through_batch(ids, 2)


def test_post_commit_untrusted_mutation_in_same_tx_does_not_advance_coverage(graph):
    _write(graph, 1, 4)
    with graph.transaction() as tx:
        c2 = tx.temporal.commit_versions(
            [NodeVersionWrite.assertion(Node("n-2-0", {}), (0, None))]
        ).versions[0]
        # Tamper after commit_versions inside the same tx before commit()
        gen = tx.temporal.reader()._usable_version_index_generation(2)
        name = indexes.index_name(indexes.VERSION_INDEX, gen)
        tx.store.delete_index_entry(name, [c2.version_id.encode("ascii")], tx.temporal.locator(2, 0))

    assert graph.temporal._version_coverage_owner.snapshot() is None
    with pytest.raises(TemporalCorruptionError, match="omitted authenticated membership"):
        _lookup(graph, 2, (c2.version_id,))


def test_multiple_commits_in_one_transaction_stay_o1(graph, decodes):
    _write(graph, 1, 4)
    decodes.clear()
    with graph.transaction() as tx:
        assert tx.temporal.get_versions_through_batch((MISSING,), 1) == {MISSING: None}
        assert not decodes
        tx.temporal.commit_versions([NodeVersionWrite.assertion(Node("m-2", {}), (0, None))])
        decodes.clear()
        assert tx.temporal.get_versions_through_batch((MISSING,), 2) == {MISSING: None}
        assert not decodes
        tx.temporal.commit_versions([NodeVersionWrite.assertion(Node("m-3", {}), (0, None))])
        decodes.clear()
        assert tx.temporal.get_versions_through_batch((MISSING,), 3) == {MISSING: None}
        assert not decodes

    decodes.clear()
    assert _lookup(graph, 3, (MISSING,)) == {MISSING: None}
    assert not decodes


def test_rollback_deferred_index_and_non_stock_codec_fail_closed(graph, decodes, monkeypatch):
    _write(graph, 1, 4)
    assert graph.temporal._version_coverage_owner.snapshot() is not None

    with pytest.raises(RuntimeError, match="abort"):
        with graph.transaction() as tx:
            tx.temporal.get_versions_through_batch((MISSING,), 1)
            raise RuntimeError("abort")
    assert graph.temporal._version_coverage_owner.snapshot() is None

    # Re-warm then test deferred index fallback
    assert _lookup(graph, 1) == {MISSING: None}
    _write(graph, 2, 4, index_mode="defer")
    assert graph.temporal._version_coverage_owner.snapshot() is None
    decodes.clear()
    assert _lookup(graph, 2) == {MISSING: None}
    assert set(decodes) == {1, 2}

    # Rebuild restores clean indexes and coverage can re-establish
    graph.temporal.rebuild_temporal_indexes()
    assert _lookup(graph, 2) == {MISSING: None}
    assert graph.temporal._version_coverage_owner.snapshot() is not None

    # Monkeypatched serializer bypasses coverage completely
    def reject(_payload):
        raise ValueError("custom codec")

    monkeypatch.setattr(graph.serializer, "deserialize", reject)
    with pytest.raises(TemporalCorruptionError, match="cannot decode temporal node payload"):
        _lookup(graph, 2)


def test_read_snapshot_reuses_sequence_coverage(graph, decodes, record_reads):
    _write(graph, 1, 4)
    _write(graph, 2, 4)
    decodes.clear()
    record_reads.clear()
    with graph.current_read_view() as view:
        assert view.temporal.get_versions_through_batch((MISSING,), 2) == {MISSING: None}
    assert not decodes
    assert not record_reads
