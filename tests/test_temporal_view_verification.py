"""Fresh LMDB views must recheck history even when semantic checks are warm."""

import hashlib
from contextlib import contextmanager

import pytest

from gestaltdb._graph import temporal_view_verification as verification
from gestaltdb._graph.temporal_reads import TemporalReader
from gestaltdb.graphdb import GraphDB, Node
from gestaltdb.versioning import NodeVersionWrite, TemporalCorruptionError, VersionOperation


SNAPSHOT_BACKENDS = [
    pytest.param(("lmdb", "lmdb", {}), id="lmdb"),
    pytest.param(("pyrex", "pyrex", {"transactional": True}), id="pyrex-tx"),
]


@pytest.fixture(params=SNAPSHOT_BACKENDS)
def graph(request, tmp_path):
    backend, module, options = request.param
    pytest.importorskip(module)
    with GraphDB.create(
        tmp_path / f"graph-{backend}",
        backend=backend,
        serializer="json",
        backend_options=options,
    ) as db:
        yield db


def _commit(graph, name, width=1):
    return graph.temporal.commit_versions([
        NodeVersionWrite.assertion(Node(f"{name}-{i}"), (0, None)) for i in range(width)
    ])


@contextmanager
def _view(graph, **selection):
    with graph.temporal.open_read_view(
        graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=0, **selection,
    ) as view:
        yield view


def _fresh(graph, **selection):
    with graph.current_read_view(capture_provenance=False) as snapshot, _view(snapshot, **selection) as view:
        return view.provenance


@pytest.mark.parametrize("mode", ["latest", "historical", "system-time"])
def test_warm_fresh_view_decodes_no_unrelated_commits(graph, monkeypatch, mode):
    first = _commit(graph, "first")
    middle = _commit(graph, "middle", 64)
    latest = _commit(graph, "latest")
    selected = latest if mode == "latest" else first
    options = {"historical": {"through_commit": first.commit_id}, "system-time": {"system_time": first.system_time}}
    selection = options.get(mode, {})
    with _view(graph, **selection) as live:
        expected = live.provenance

    original = TemporalReader.decode_version
    decoded = []

    def count(reader, payload):
        version = original(reader, payload)
        decoded.append(version.commit_id)
        return version

    monkeypatch.setattr(TemporalReader, "decode_version", count)
    # Start from a cold handle cache so first open validates all 64 middle versions.
    graph.temporal.invalidate_commit_cache()
    assert _fresh(graph, **selection) == expected
    assert decoded.count(middle.commit_id) == 64
    decoded.clear()
    assert _fresh(graph, **selection) == expected
    # Warm assertion-only commits (both prefix and selected horizon) need zero decodes.
    assert decoded == []
    assert middle.commit_id not in decoded
    assert selected.commit_id not in decoded


@pytest.mark.parametrize("which", ["marker", "descriptor", "envelope"])
def test_warm_prefix_checks_new_snapshot_bytes(graph, which):
    first = _commit(graph, "first")
    middle = _commit(graph, "middle")
    _commit(graph, "latest")
    assert _fresh(graph, through_commit=first.commit_id).commit_horizon == first.commit_id
    keys = {
        "marker": graph.temporal.visible_key(middle.commit_id),
        "descriptor": graph.temporal.commit_key(middle.commit_id),
        "envelope": graph.temporal.record_key(middle.commit_id, 0),
    }
    with graph.current_read_view(capture_provenance=False) as old:
        with _view(old) as view:
            expected = view.provenance
        graph.store.put_metadata(keys[which], b"corrupt")
        with pytest.raises(TemporalCorruptionError, match="marker|record"):
            _fresh(graph, through_commit=first.commit_id)
        with _view(old) as view:
            assert view.provenance == expected


def test_changed_descriptor_requires_full_validation(graph):
    first = _commit(graph, "first")
    _commit(graph, "latest")
    _fresh(graph)
    # The marker and descriptor agree, but the descriptor is no longer valid.
    invalid = b"{}"
    graph.store.put_metadata(graph.temporal.commit_key(first.commit_id), invalid)
    graph.store.put_metadata(graph.temporal.visible_key(first.commit_id), hashlib.sha256(invalid).digest())
    with pytest.raises(TemporalCorruptionError, match="invalid temporal commit descriptor"):
        _fresh(graph)


def test_replaced_decoder_revalidates_unrelated_history(graph, monkeypatch):
    first = _commit(graph, "first")
    _commit(graph, "unrelated")
    _commit(graph, "latest")
    pinned = {"through_commit": first.commit_id}
    expected = _fresh(graph, **pinned)
    assert _fresh(graph, **pinned) == expected
    deserialize = graph.serializer.deserialize

    def reject_unrelated(payload):
        if b"unrelated-0" in payload:
            raise ValueError("replacement decoder rejects this node")
        return deserialize(payload)

    with monkeypatch.context() as context:
        context.setattr(graph.serializer, "deserialize", reject_unrelated)
        with pytest.raises(TemporalCorruptionError, match="cannot decode temporal node payload"):
            _fresh(graph, **pinned)
    assert _fresh(graph, **pinned) == expected


def test_warm_gaps_and_incomplete_commit_preserve_visibility(graph):
    first = _commit(graph, "first", 8)
    gap = _commit(graph, "gap")
    last = _commit(graph, "last")
    _fresh(graph)
    graph.store.delete_metadata(graph.temporal.visible_key(gap.commit_id))
    with graph.current_read_view(capture_provenance=False) as old:
        with _view(old) as view:
            assert view.commit_horizon == first.commit_id
        graph.store.delete_metadata(graph.temporal.commit_key(gap.commit_id))
        assert _fresh(graph).commit_horizon == last.commit_id
        appended = _commit(graph, "append")
        result = _fresh(graph)
        assert result.commit_horizon == appended.commit_id
        with _view(graph) as live, _view(old) as original:
            assert result == live.provenance
            assert original.commit_horizon == first.commit_id


def test_prefix_evidence_respects_both_budgets(monkeypatch):
    monkeypatch.setattr(verification, "_MAX_COMMITS", 2)
    monkeypatch.setattr(verification, "_MAX_DIGEST_BYTES", 128)
    memo = verification.ViewPrefixVerification()
    memo.remember(1, b"1" * 32, (b"a" * 32, b"b" * 32, b"c" * 32, b"d" * 32))
    assert not memo._commits
    for cid in (1, 2, 3):
        memo.remember(cid, bytes([cid]) * 32, (b"d" * 32,))
    assert list(memo._commits) == [1, 2]
    memo.remember(1, b"b" * 32, (b"d" * 32, b"e" * 32))
    assert memo._commits[1].marker == b"\x01" * 32
    assert memo._digest_bytes == 128


def test_unchanged_mvcc_sequence_skips_prefix_envelope_reads_until_write(graph, monkeypatch):
    from gestaltdb._graph.temporal_keys import _TEMPORAL_RECORD_PREFIX
    from gestaltdb.kvstores import LMDBReadSnapshotStore, PyRexReadSnapshotStore

    _commit(graph, "first", width=1)
    _commit(graph, "middle", width=32)
    _commit(graph, "latest", width=1)

    # First fresh view open populates MVCC sequence-pinned prefix verification.
    expected = _fresh(graph)

    record_reads = 0
    snapshot_cls = (
        PyRexReadSnapshotStore
        if type(graph.store).__name__ == "PyRexStore"
        else LMDBReadSnapshotStore
    )
    orig_get = snapshot_cls.get_metadata

    def count_records(store, key):
        nonlocal record_reads
        if key.startswith(_TEMPORAL_RECORD_PREFIX):
            record_reads += 1
        return orig_get(store, key)

    monkeypatch.setattr(snapshot_cls, "get_metadata", count_records)

    # Second fresh view at the exact same MVCC sequence skips all prefix and
    # assertion-only horizon envelope reads.
    assert _fresh(graph) == expected
    assert record_reads == 0

    # Invalidating the cache clears the MVCC sequence shortcut and forces byte re-verification.
    graph.temporal.invalidate_commit_cache()
    record_reads = 0
    assert _fresh(graph) == expected
    assert record_reads == 34

    # Authorized LMDB commit propagates MVCC verification (#630 post-write);
    # PyRex-tx still rechecks bytes because writer commits lack an atomic sequence.
    _commit(graph, "appended", width=1)
    record_reads = 0
    assert _fresh(graph).commit_horizon == 4
    if type(graph.store).__name__ == "PyRexStore":
        assert record_reads == 35
    else:
        assert record_reads == 0
        # An external/raw store write advances LMDB MVCC sequence and forces full recheck.
        graph.store.put_metadata(b"external:probe", b"1")
        record_reads = 0
        assert _fresh(graph).commit_horizon == 4
        assert record_reads == 35

    # Subsequent open at the new unchanged MVCC sequence drops back to zero envelope reads.
    record_reads = 0
    assert _fresh(graph).commit_horizon == 4
    assert record_reads == 0


def test_warm_wide_assertion_horizon_skips_full_decode_across_modes(graph, monkeypatch):
    c1 = _commit(graph, "c1", width=64)
    c2 = _commit(graph, "c2", width=64)
    c3 = _commit(graph, "c3", width=64)
    assert c1.commit_id == 1 and c3.commit_id == 3

    selections = ({}, {"through_commit": c2.commit_id}, {"system_time": c2.system_time})
    expected = []
    for selection in selections:
        with _view(graph, **selection) as live:
            expected.append(live.provenance)

    # Cold open warms prefix + MVCC sequence evidence.
    assert _fresh(graph) == expected[0]

    decoded = []
    original = TemporalReader.decode_version

    def count(reader, payload):
        version = original(reader, payload)
        decoded.append(version.commit_id)
        return version

    monkeypatch.setattr(TemporalReader, "decode_version", count)
    for selection, want in zip(selections, expected):
        decoded.clear()
        assert _fresh(graph, **selection) == want
        assert decoded == []


def test_warm_horizon_with_supersession_still_validates_targets(graph, monkeypatch):
    first = _commit(graph, "first", width=16)
    target = first.versions[5]
    second = graph.temporal.commit_versions([
        NodeVersionWrite(
            VersionOperation.CORRECT,
            target.logical_id,
            (0, None),
            node=Node(target.logical_id, {"fixed": True}),
            supersedes_version_id=target.version_id,
        )
    ])
    with _view(graph) as live:
        expected = live.provenance

    # Warm the handle.
    assert _fresh(graph) == expected

    decoded = []
    original = TemporalReader.decode_version

    def count(reader, payload):
        version = original(reader, payload)
        decoded.append(version.commit_id)
        return version

    monkeypatch.setattr(TemporalReader, "decode_version", count)
    assert _fresh(graph) == expected
    # Horizon commit has a supersession link, so it must still validate supersession;
    # targeted snapshot decoding validates only the single superseded target in commit 1.
    assert second.commit_id in decoded
    assert decoded.count(first.commit_id) == 1

    # Corrupting the superseded target in commit 1 must still fail closed.
    graph.store.put_metadata(graph.temporal.record_key(first.commit_id, 5), b"corrupt")
    with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
        _fresh(graph)


def test_warm_through_commit_pointing_to_gap_still_raises(graph):
    _commit(graph, "first", width=2)
    gap = _commit(graph, "gap", width=2)
    _commit(graph, "last", width=2)
    _fresh(graph)
    graph.store.delete_metadata(graph.temporal.visible_key(gap.commit_id))
    graph.store.delete_metadata(graph.temporal.commit_key(gap.commit_id))
    assert _fresh(graph).commit_horizon == 3
    with pytest.raises(ValueError, match="does not identify a visible commit"):
        _fresh(graph, through_commit=gap.commit_id)
