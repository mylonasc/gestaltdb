"""Bounded commit-cache reuse with explicit identity and invalidation (HSA-03)."""

import copy

import pytest

from gestaltdb._graph import temporal_reads as _reads
from gestaltdb._graph.scopes import configure_snapshot_child
from gestaltdb.graphdb import GraphDB
from gestaltdb._graph.entities import Node
from gestaltdb.versioning import NodeVersionWrite, VersionOperation


BACKENDS = [("lmdb", "lmdb"), ("leveldb", "plyvel"), ("pyrex", "pyrex")]


def _make(tmp_path, backend):
    return GraphDB.create(tmp_path / backend, backend=backend, serializer="json")


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_snapshot_child_gets_fresh_cache_and_parent_stays_warm(tmp_path, backend, module):
    pytest.importorskip(module)
    graph = _make(tmp_path, backend)
    try:
        graph.temporal.put_node_version(Node("n1"), valid=(0, None))
        assert graph.temporal.get_commit_cached(1) is not None
        parent_entries = len(graph.temporal._commit_cache)
        assert parent_entries > 0
        child = copy.copy(graph)
        # Simulate a snapshot fork bound to the same store object; the helper
        # must give the child a fresh dict, never the live parent's dict.
        configure_snapshot_child(graph, child)
        assert child.temporal._commit_cache is not graph.temporal._commit_cache
        assert len(child.temporal._commit_cache) == 0
        # Parent cache intact.
        assert len(graph.temporal._commit_cache) == parent_entries
    finally:
        graph.close()


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_invalidate_for_store_and_clear(tmp_path, backend, module):
    pytest.importorskip(module)
    graph = _make(tmp_path, backend)
    try:
        graph.temporal.put_node_version(Node("n1"), valid=(0, None))
        assert graph.temporal.get_commit_cached(1) is not None
        assert len(graph.temporal._commit_cache) > 0
        graph.temporal.invalidate_commit_cache_for_store(graph.store)
        assert len(graph.temporal._commit_cache) == 0
        # Re-read repopulates without backend corruption.
        assert graph.temporal.get_commit_cached(1) is not None
        graph.temporal.invalidate_commit_cache()
        assert len(graph.temporal._commit_cache) == 0
    finally:
        graph.close()


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_cache_retains_sizes_and_digests_not_envelopes(tmp_path, backend, module):
    pytest.importorskip(module)
    from gestaltdb._graph.temporal_keys import temporal_record_key
    graph = _make(tmp_path, backend)
    try:
        for i in range(3):
            graph.temporal.put_node_version(Node(f"n{i}", properties={"payload": "x" * (64 + i)}), valid=(0, None))
        for commit_id in range(1, 4):
            assert graph.temporal.get_commit_cached(commit_id) is not None
        for key, entry in graph.temporal._commit_cache.items():
            descriptor, sizes, digests = entry.descriptor, entry.envelope_sizes, entry.envelope_digests
            assert entry.store is graph.store
            assert isinstance(descriptor, bytes) and descriptor
            assert isinstance(sizes, tuple) and all(isinstance(s, int) and s > 0 for s in sizes)
            assert len(sizes) == len(entry.commit.versions) == len(digests)
            assert all(type(d) is bytes and len(d) == 32 for d in digests)
            # No retained envelope bytes: every bytes object in the entry is either
            # the descriptor or a 32-byte digest. Envelope payloads are re-read
            # from the store on warm hits, not kept alive by the cache.
            for ordinal in range(len(sizes)):
                envelope = graph.store.get_metadata(temporal_record_key(key[1], ordinal))
                assert envelope is not None and len(envelope) == sizes[ordinal]
            assert _reads._commit_cache_bytes(graph.temporal._commit_cache) == sum(
                len(entry.descriptor) + sum(entry.envelope_sizes) + sum(map(len, entry.envelope_digests))
                for entry in graph.temporal._commit_cache.values()
            )
    finally:
        graph.close()


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_byte_and_entry_bounds_include_incoming_commit(tmp_path, backend, module, monkeypatch):
    pytest.importorskip(module)
    graph = _make(tmp_path, backend)
    try:
        for i in range(5):
            graph.temporal.put_node_version(Node(f"n{i}"), valid=(0, None))
        for commit_id in range(1, 6):
            assert graph.temporal.get_commit_cached(commit_id) is not None
        cache = graph.temporal._commit_cache
        assert len(cache) <= 256
        assert _reads._commit_cache_bytes(cache) > 0
        one_entry = next(iter(cache.values()))
        one_size = len(one_entry.descriptor) + sum(one_entry.envelope_sizes) + sum(map(len, one_entry.envelope_digests))
        cache.clear()
        monkeypatch.setattr(_reads, "_COMMIT_CACHE_MAX_ENTRIES", 2)
        monkeypatch.setattr(_reads, "_COMMIT_CACHE_MAX_BYTES", one_size * 2)
        for commit_id in range(1, 6):
            assert graph.temporal.get_commit_cached(commit_id) is not None
            assert len(cache) <= 2
            assert _reads._commit_cache_bytes(cache) <= one_size * 2
        # Admission of one oversized commit must not break the bound or
        # discard other useful entries. Reading still succeeds uncached.
        monkeypatch.setattr(_reads, "_COMMIT_CACHE_MAX_BYTES", 1)
        cache.clear()
        assert graph.temporal.get_commit_cached(1) is not None
        assert cache == {}
    finally:
        graph.close()


def test_serialized_occupancy_tracks_replacement_fifo_and_store_invalidation(tmp_path):
    pytest.importorskip("lmdb")
    with _make(tmp_path, "lmdb") as graph:
        for i in range(3):
            graph.temporal.put_node_version(Node(f"n{i}", {"text": "x" * (i + 1)}), valid=(0, None))
        for commit_id in range(1, 4):
            assert graph.temporal.get_commit_cached(commit_id) is not None
        cache = graph.temporal._commit_cache
        entries = list(cache.items())
        sizes = [len(e.descriptor) + sum(e.envelope_sizes) + sum(map(len, e.envelope_digests)) for _, e in entries]
        assert cache.serialized_bytes == sum(sizes)
        cache.clear()

        def admit(i, budget):
            key, entry = entries[i]
            cache.admit(key, entry, serialized_bytes=sizes[i], max_entries=3, max_bytes=budget)

        admit(0, sum(sizes))
        admit(1, sum(sizes))
        admit(0, sum(sizes))  # replacement counts once and goes to the tail
        assert list(cache) == [entries[1][0], entries[0][0]]
        assert cache.serialized_bytes == sizes[0] + sizes[1]
        admit(2, sizes[0] + sizes[2])  # byte limit evicts the oldest
        assert list(cache) == [entries[0][0], entries[2][0]]
        assert cache.serialized_bytes == sizes[0] + sizes[2]
        admit(2, 1)  # an oversized replacement discards that key only
        assert list(cache) == [entries[0][0]]
        assert cache.serialized_bytes == sizes[0]
        graph.temporal.invalidate_commit_cache_for_store(graph.store)
        assert not cache and cache.serialized_bytes == 0


@pytest.mark.parametrize("backend,module", BACKENDS)
@pytest.mark.parametrize("validate_supersession", [False, True])
def test_warm_cache_tamper_is_detected(tmp_path, backend, module, validate_supersession):
    pytest.importorskip(module)
    graph = _make(tmp_path, backend)
    try:
        from gestaltdb.versioning import TemporalCorruptionError
        graph.temporal.put_node_version(Node("n1"), valid=(0, None))
        assert graph.temporal.get_commit_cached(1, _validate_supersession=False) is not None
        reader = graph.temporal.reader()
        from gestaltdb._graph.temporal_keys import temporal_record_key
        # Tamper the live record after warming the cache.
        original = graph.store.get_metadata(temporal_record_key(1, 0))
        assert original is not None
        graph.store.put_metadata(temporal_record_key(1, 0), b"tampered")
        try:
            with pytest.raises(TemporalCorruptionError):
                reader.get_commit_cached(1, _validate_supersession=validate_supersession)
            assert not graph.temporal._commit_cache
            assert graph.temporal._commit_cache.serialized_bytes == 0
        finally:
            graph.store.put_metadata(temporal_record_key(1, 0), original)
        # After repair, the cached entry validates again.
        assert reader.get_commit_cached(1, _validate_supersession=False) is not None
    finally:
        graph.close()


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_historical_commit_survives_late_append(tmp_path, backend, module):
    pytest.importorskip(module)
    graph = _make(tmp_path, backend)
    try:
        first = graph.temporal.put_node_version(Node("n1"), valid=(0, None))
        warmed = graph.temporal.get_commit_cached(1)
        assert warmed is not None
        # Late append: correction superseding the warmed assertion.
        second = graph.temporal.commit_versions([
            NodeVersionWrite(VersionOperation.CORRECT, "n1", (0, None),
                             node=Node("n1"),
                             supersedes_version_id=first.version_id)])
        assert second.versions[0].supersedes_version_id == first.version_id
        # Old commit still validates and is identical (immutable history).
        again = graph.temporal.get_commit_cached(1)
        assert again is not None
        assert again.versions[0].version_id == first.version_id
        # New commit validates with its supersession link intact.
        assert graph.temporal.get_commit_cached(2) is not None
    finally:
        graph.close()


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_store_setter_and_close_retire_admission(tmp_path, backend, module):
    pytest.importorskip(module)
    graph = _make(tmp_path, backend)
    try:
        graph.temporal.put_node_version(Node("n1"), valid=(0, None))
        assert graph.temporal.get_commit_cached(1) is not None
        old_store = graph.store
        assert len(graph.temporal._commit_cache) > 0
        old_cache = graph.temporal._commit_cache
        second = GraphDB.create(tmp_path / "second", backend=backend, serializer="json")
        try:
            version = second.temporal.put_node_version(Node("other"), valid=(0, None))
            graph.store = second.store
            assert not old_cache
            assert graph.temporal._commit_cache is not old_cache
            commit = graph.temporal.get_commit_cached(1)
            assert commit.versions[0].version_id == version.version_id
            new_cache = graph.temporal._commit_cache
            graph.store = old_store
            assert not new_cache
        finally:
            second.close()
        graph.temporal.get_commit_cached(1)
        assert graph.temporal._commit_cache
    finally:
        graph.close()
    assert not graph.temporal._commit_cache


def test_real_snapshot_pins_old_versions_and_retires_cache(tmp_path):
    pytest.importorskip("lmdb")
    graph = _make(tmp_path, "lmdb")
    try:
        first = graph.temporal.put_node_version(Node("n1"), valid=(0, None))
        graph.temporal.get_commit_cached(1)
        parent_cache = graph.temporal._commit_cache
        with graph.current_read_view(require_verifiable=True) as view:
            scoped = view._graph.temporal
            cache = scoped._commit_cache
            assert cache is not parent_cache and not cache
            assert scoped.get_commit_cached(1).versions[0].version_id == first.version_id
            graph.temporal.commit_versions([
                NodeVersionWrite(VersionOperation.CORRECT, "n1", (0, None),
                                 node=Node("n1"), supersedes_version_id=first.version_id)])
            assert scoped.get_commit_cached(2) is None
            assert scoped.get_commit_cached(1).versions[0].version_id == first.version_id
            assert parent_cache
        assert not cache
        assert graph.temporal.get_commit_cached(2) is not None
    finally:
        graph.close()


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_interrupted_reader_clears_admission(tmp_path, monkeypatch, failure):
    pytest.importorskip("lmdb")
    graph = _make(tmp_path, "lmdb")
    try:
        graph.temporal.put_node_version(Node("n"), valid=(0, None))
        graph.temporal.get_commit_cached(1)
        assert graph.temporal._commit_cache
        def fail(*args):
            raise failure("interrupted")
        monkeypatch.setattr(graph.store, "get_metadata", fail)
        with pytest.raises(failure):
            graph.temporal.get_commit_cached(1)
        assert not graph.temporal._commit_cache
    finally:
        graph.close()


@pytest.mark.parametrize("failure", [None, RuntimeError, KeyboardInterrupt])
def test_transaction_exit_retires_admission(tmp_path, failure):
    pytest.importorskip("lmdb")
    graph = _make(tmp_path, "lmdb")
    try:
        graph.temporal.put_node_version(Node("n"), valid=(0, None))
        def run():
            with graph.transaction() as tx:
                tx.temporal.get_commit_cached(1)
                retained.append(tx.temporal._commit_cache)
                assert retained[0]
                if failure is not None:
                    raise failure("interrupted")
        retained = []
        if failure is None:
            run()
        else:
            with pytest.raises(failure):
                run()
        assert retained == [{}]
    finally:
        graph.close()


def test_decoder_rebinding_cannot_reuse_old_decode(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    from gestaltdb._graph.entities import GraphEntityDictSerializer
    from gestaltdb.serializers import JSONSerializer

    graph = _make(tmp_path, "lmdb")
    try:
        graph.temporal.put_node_version(Node("n"), valid=(0, None))
        reader = graph.temporal.reader()
        first = reader.get_commit_cached(1)
        reader.entity_serializer = GraphEntityDictSerializer(JSONSerializer())
        decoded = []
        original = reader.decode_version
        def decode(payload):
            decoded.append(payload)
            return original(payload)
        monkeypatch.setattr(reader, "decode_version", decode)
        assert reader.get_commit_cached(1).versions[0].version_id == first.versions[0].version_id
        assert len(decoded) == 1
    finally:
        graph.close()


@pytest.mark.parametrize("pinned", [True, False], ids=["snapshot", "writer"])
@pytest.mark.parametrize("metadata_first", [False, True], ids=["history-first", "metadata-first"])
def test_history_and_metadata_share_one_decoded_commit(tmp_path, monkeypatch, pinned, metadata_first):
    pytest.importorskip("lmdb")
    with _make(tmp_path, "lmdb") as graph:
        written = graph.temporal.commit_versions([
            NodeVersionWrite.assertion(Node(f"n{i}"), (0, None)) for i in range(64)
        ], metadata={"source": "probe"})
        scope = graph.current_read_view(capture_provenance=False) if pinned else graph.transaction()
        with scope as scoped:
            decode = _reads.TemporalReader.decode_version
            calls = []

            def count(reader, payload):
                calls.append(1)
                return decode(reader, payload)

            monkeypatch.setattr(_reads.TemporalReader, "decode_version", count)

            def read_metadata():
                assert scoped.temporal.get_commit_cached(written.commit_id).metadata == {"source": "probe"}

            def read_history():
                version, = scoped.temporal.iter_node_versions("n0")
                assert version.version_id == written.versions[0].version_id

            first, second = (read_metadata, read_history) if metadata_first else (read_history, read_metadata)
            first()
            cache = scoped.temporal._commit_cache
            if metadata_first:
                assert len(calls) == 64
                occupancy = cache.serialized_bytes
                second()
                assert len(calls) == 64
                assert len(cache) == 1 and cache.serialized_bytes == occupancy > 0
            else:
                # Targeted MVCC-verified history read decodes only 1 version without filling commit_cache.
                assert len(calls) == 1
                assert len(cache) == 0
                second()
                assert len(calls) == 65
                assert len(cache) == 1 and cache.serialized_bytes > 0


@pytest.mark.parametrize("pinned", [True, False], ids=["snapshot", "writer"])
def test_metadata_checks_supersession_after_history_read(tmp_path, pinned):
    pytest.importorskip("lmdb")
    from gestaltdb.versioning import TemporalCorruptionError

    with _make(tmp_path, "lmdb") as graph:
        first = graph.temporal.put_node_version(Node("n"), valid=(0, None))
        updated = graph.temporal.commit_versions([
            NodeVersionWrite(VersionOperation.CORRECT, "n", (0, None),
                             node=Node("n"), supersedes_version_id=first.version_id)
        ])
        key = graph.temporal.record_key(first.commit_id, 0)
        if pinned:
            graph.store.put_metadata(key, b"corrupt target")
        scope = graph.current_read_view(capture_provenance=False) if pinned else graph.transaction()
        with scope as scoped:
            assert scoped.temporal.get_commit_cached(updated.commit_id, _validate_supersession=False)
            if not pinned:
                scoped.store.put_metadata(key, b"corrupt target")
            with pytest.raises(TemporalCorruptionError, match="record is missing or corrupt"):
                scoped.temporal.get_commit_cached(updated.commit_id)
            cache = scoped.temporal._commit_cache
            assert not cache and cache.serialized_bytes == 0


@pytest.mark.parametrize("backend,module", BACKENDS)
def test_warm_supersession_reuses_decodes_but_detects_target_tamper(
    tmp_path, backend, module, monkeypatch,
):
    pytest.importorskip(module)
    from gestaltdb._graph.temporal_keys import temporal_record_key
    from gestaltdb.versioning import TemporalCorruptionError

    graph = _make(tmp_path, backend)
    try:
        first = graph.temporal.put_node_version(Node("n"), valid=(0, None))
        graph.temporal.commit_versions([
            NodeVersionWrite(VersionOperation.CORRECT, "n", (0, None),
                             node=Node("n"), supersedes_version_id=first.version_id)])
        graph.temporal.get_commit_cached(2)
        calls = []
        original = _reads.TemporalReader.decode_version
        def decode(reader, payload):
            calls.append(payload)
            return original(reader, payload)
        monkeypatch.setattr(_reads.TemporalReader, "decode_version", decode)
        graph.temporal.get_commit_cached(2)
        assert calls == []
        key = temporal_record_key(1, 0)
        envelope = graph.store.get_metadata(key)
        graph.store.put_metadata(key, b"tampered target")
        try:
            with pytest.raises(TemporalCorruptionError):
                graph.temporal.get_commit_cached(2)
            assert not graph.temporal._commit_cache
        finally:
            graph.store.put_metadata(key, envelope)
    finally:
        graph.close()


def test_close_failure_still_clears_cache(tmp_path, monkeypatch):
    pytest.importorskip("lmdb")
    graph = _make(tmp_path, "lmdb")
    try:
        graph.temporal.put_node_version(Node("n"), valid=(0, None))
        graph.temporal.get_commit_cached(1)
        with monkeypatch.context() as patch:
            def fail():
                raise RuntimeError("close failed")
            patch.setattr(graph.store, "close", fail)
            with pytest.raises(RuntimeError, match="close failed"):
                graph.close()
            assert not graph.temporal._commit_cache
    finally:
        graph.close()
