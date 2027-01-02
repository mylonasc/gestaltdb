"""Bounded reuse of semantic validation during LMDB view-open prefix walks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING

from ..kvstores import LMDBReadSnapshotStore, LMDBStore, PyRexReadSnapshotStore, PyRexStore
from ..serializers import JSONSerializer
from ..versioning import TemporalCorruptionError
from .entities import GraphEntityDictSerializer
from .temporal_keys import temporal_commit_key, temporal_record_key, temporal_visible_key

if TYPE_CHECKING:
    from collections.abc import Sequence
    from ..kvstores import KVStore, LMDBTransactionStore
    from .temporal_admission import AdmissionCatalogMemo, ScopeVersionCoverage
    from .temporal_descriptor import StagedVerifiedCommit
    from .temporal_snapshot_reads import SnapshotDescriptorCache


_MAX_COMMITS = 2048
_MAX_DIGEST_BYTES = 8 * 1024 * 1024
_DIGEST_SIZE = 32
_ENTITY_DECODE = GraphEntityDictSerializer.deserialize
_JSON_DECODE = JSONSerializer.deserialize
_ENTITY_DECODERS = GraphEntityDictSerializer._ent_type_decoder.copy()


def uses_stock_json(decoder: GraphEntityDictSerializer) -> bool:
    """Check the actual decoder, not just the wrapper and codec classes."""
    codec = decoder.serializer
    return (
        type(decoder) is GraphEntityDictSerializer
        and type(codec) is JSONSerializer
        and getattr(decoder.deserialize, "__func__", None) is _ENTITY_DECODE
        and getattr(codec.deserialize, "__func__", None) is _JSON_DECODE
        and decoder._ent_type_decoder == _ENTITY_DECODERS
    )


@dataclass(frozen=True, slots=True)
class _VerifiedCommit:
    marker: bytes
    records: bytes
    has_supersession: bool = True
    system_time_us: int | None = None


class ViewPrefixVerification:
    """Remember full decode validation, never visibility or decoded values.

    When a fresh verifiable read snapshot (``LMDBReadSnapshotStore`` or
    transactional ``PyRexReadSnapshotStore``) from the owning parent store
    shares the exact MVCC transaction/snapshot sequence of an already verified
    snapshot, the backend guarantees identical underlying state, so previously
    verified prefix members can be reused without re-hashing unchanged
    envelopes. Any write strictly advances the sequence, at which point every
    cached hit re-reads the marker, descriptor, and every envelope in the new
    snapshot; a changed descriptor requires full validation. Retained evidence
    is bounded per handle.
    """

    def __init__(self, parent: LMDBStore | PyRexStore | None = None) -> None:
        self._parent = parent
        self._commits: dict[int, _VerifiedCommit] = {}
        self._digest_bytes = 0
        self._verified_seq: int | None = None
        self._verified_seq_commits: dict[int, tuple[bytes, bool, int | None]] = {}
        self._lock = Lock()

    def clear(self) -> None:
        with self._lock:
            self._commits.clear()
            self._digest_bytes = 0
            self._verified_seq = None
            self._verified_seq_commits.clear()

    def clear_verified_sequence(self) -> None:
        """Drop MVCC sequence-pinned prefix verification on error."""
        with self._lock:
            self._verified_seq = None
            self._verified_seq_commits.clear()

    def _snapshot_sequence(self, store: KVStore) -> int | None:
        if (
            self._parent is not None
            and (type(store) is LMDBReadSnapshotStore or type(store) is PyRexReadSnapshotStore)
            and store.parent is self._parent
        ):
            identity = store.snapshot_identity
            if identity.verifiable and identity.sequence is not None:
                return identity.sequence
        return None

    def _record_verified_at_sequence_locked(
        self,
        seq: int,
        commit_id: int,
        marker: bytes,
        has_supersession: bool,
        system_time_us: int | None,
    ) -> None:
        if self._verified_seq != seq:
            self._verified_seq = seq
            self._verified_seq_commits.clear()
        if commit_id in self._verified_seq_commits or len(self._verified_seq_commits) < _MAX_COMMITS:
            self._verified_seq_commits[commit_id] = (marker, has_supersession, system_time_us)

    def advance_after_commit(
        self,
        base_sequence: int,
        commit_sequence: int,
        staged: Sequence[StagedVerifiedCommit],
    ) -> None:
        """Propagate MVCC-pinned verification across an authorized LMDB commit."""
        with self._lock:
            if self._verified_seq == base_sequence:
                self._verified_seq = commit_sequence
            else:
                self._verified_seq = commit_sequence
                self._verified_seq_commits.clear()
            for item in staged:
                if (
                    item.commit_id in self._verified_seq_commits
                    or len(self._verified_seq_commits) < _MAX_COMMITS
                ):
                    self._verified_seq_commits[item.commit_id] = (
                        item.marker,
                        item.has_supersession,
                        item.system_time_us,
                    )
                cost = (1 + len(item.envelope_digests)) * _DIGEST_SIZE
                previous = self._commits.get(item.commit_id)
                retained = self._digest_bytes
                if previous is not None:
                    retained -= len(previous.marker) + len(previous.records)
                if (
                    (previous is not None or len(self._commits) < _MAX_COMMITS)
                    and retained + cost <= _MAX_DIGEST_BYTES
                ):
                    self._commits[item.commit_id] = _VerifiedCommit(
                        item.marker,
                        b"".join(item.envelope_digests),
                        item.has_supersession,
                        item.system_time_us,
                    )
                    self._digest_bytes = retained + cost

    def remember(
        self,
        commit_id: int,
        marker: bytes,
        digests: tuple[bytes, ...],
        *,
        has_supersession: bool = True,
        system_time_us: int | None = None,
        store: KVStore | None = None,
    ) -> None:
        cost = (1 + len(digests)) * _DIGEST_SIZE
        seq = None if store is None else self._snapshot_sequence(store)
        with self._lock:
            if seq is not None:
                self._record_verified_at_sequence_locked(
                    seq, commit_id, marker, has_supersession, system_time_us
                )
            previous = self._commits.get(commit_id)
            if previous is not None and previous.marker == marker:
                new_sup = previous.has_supersession and has_supersession
                new_time = previous.system_time_us if previous.system_time_us is not None else system_time_us
                if new_sup != previous.has_supersession or new_time != previous.system_time_us:
                    self._commits[commit_id] = _VerifiedCommit(
                        previous.marker, previous.records, new_sup, new_time
                    )
                return
            retained = self._digest_bytes
            if previous is not None:
                retained -= len(previous.marker) + len(previous.records)
            # Keep existing coverage when the budget is full. FIFO admission
            # would thrash on every successive ascending scan of a long prefix.
            if (previous is None and len(self._commits) >= _MAX_COMMITS) or retained + cost > _MAX_DIGEST_BYTES:
                return
            self._commits[commit_id] = _VerifiedCommit(
                marker, b"".join(digests), has_supersession, system_time_us
            )
            self._digest_bytes = retained + cost

    def known_supersession(self, commit_id: int, marker: bytes) -> bool | None:
        """Return whether a previously decoded commit marker had supersession links."""
        with self._lock:
            proof = self._commits.get(commit_id)
        if proof is None or proof.marker != marker:
            return None
        return proof.has_supersession

    def recheck_verified(
        self, store: KVStore, commit_id: int
    ) -> tuple[bytes, bool, int | None] | None:
        """Return ``(marker, has_supersession, system_time_us)`` or request full validation."""
        seq = self._snapshot_sequence(store)
        with self._lock:
            if seq is not None and seq == self._verified_seq:
                fast = self._verified_seq_commits.get(commit_id)
                if fast is not None:
                    return fast
            proof = self._commits.get(commit_id)
        if proof is None or store.get_metadata(temporal_visible_key(commit_id)) != proof.marker:
            return None
        descriptor = store.get_metadata(temporal_commit_key(commit_id))
        if descriptor is None or hashlib.sha256(descriptor).digest() != proof.marker:
            self.clear_verified_sequence()
            raise TemporalCorruptionError("temporal commit marker does not match its descriptor")
        for ordinal, offset in enumerate(range(0, len(proof.records), _DIGEST_SIZE)):
            envelope = store.get_metadata(temporal_record_key(commit_id, ordinal))
            expected = proof.records[offset:offset + _DIGEST_SIZE]
            if envelope is None or hashlib.sha256(envelope).digest() != expected:
                self.clear_verified_sequence()
                raise TemporalCorruptionError("temporal commit record is missing or corrupt")
        if seq is not None:
            with self._lock:
                self._record_verified_at_sequence_locked(
                    seq, commit_id, proof.marker, proof.has_supersession, proof.system_time_us
                )
        return proof.marker, proof.has_supersession, proof.system_time_us

    def recheck_with_supersession(
        self, store: KVStore, commit_id: int
    ) -> tuple[bytes, bool] | None:
        """Return ``(marker, has_supersession)`` or request ordinary validation."""
        result = self.recheck_verified(store, commit_id)
        return None if result is None else (result[0], result[1])

    def recheck(self, store: KVStore, commit_id: int) -> bytes | None:
        """Return a verified visible marker or request ordinary validation."""
        result = self.recheck_verified(store, commit_id)
        return None if result is None else result[0]


def finalize_lmdb_transaction_state(
    store: LMDBTransactionStore,
    *,
    version_coverage: ScopeVersionCoverage | None,
    admission_catalog: AdmissionCatalogMemo | None,
    view_prefix_owner: ViewPrefixVerification | None,
    snapshot_descriptors: SnapshotDescriptorCache | None,
) -> None:
    """Propagate or clear handle-level MVCC caches after an LMDB commit."""
    clean = not store._untrusted_temporal_write and (
        version_coverage is None or version_coverage.is_clean()
    )
    if version_coverage is not None:
        version_coverage.finalize_commit(store._committed_sequence, admission_catalog)
    if not clean:
        if view_prefix_owner is not None:
            view_prefix_owner.clear()
        if snapshot_descriptors is not None:
            snapshot_descriptors.clear(clear_shared=True)
        return
    if (
        store._committed_sequence is None
        or store._base_sequence is None
        or snapshot_descriptors is None
    ):
        return
    staged, local_desc, local_meta, local_ver = snapshot_descriptors.drain_for_commit()
    if not staged and store._committed_sequence == store._base_sequence:
        return
    if view_prefix_owner is not None:
        view_prefix_owner.advance_after_commit(
            store._base_sequence, store._committed_sequence, staged
        )
    if snapshot_descriptors._shared is not None:
        snapshot_descriptors._shared.advance_after_commit(
            store._base_sequence,
            store._committed_sequence,
            staged,
            local_descriptors=local_desc,
            local_metadata=local_meta,
            local_verified=local_ver,
        )
