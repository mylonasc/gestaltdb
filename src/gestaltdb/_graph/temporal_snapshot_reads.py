"""Bounded targeted decoding and validated descriptor reuse for pinned snapshots.

This module implements issues #636 and #641 for immutable verifiable read
snapshots (``LMDBReadSnapshotStore`` and transactional
``PyRexReadSnapshotStore``) and clean MVCC-bound ``LMDBTransactionStore``
scopes using the stock JSON entity serializer. Untouched sibling ordinals in a
commit are byte-authenticated (marker, descriptor schema, and every envelope
SHA-256 digest) once per commit per MVCC sequence — either during
``open_temporal_view()`` prefix verification, during authorized LMDB commits,
or on first targeted access — while only the requested ordinal(s) are
semantically decoded via ``decode_version()``.

Trust boundary:
- Full ``get_commit_cached()`` validates every sibling semantically on first
  decode.
- Targeted decode validates marker, descriptor schema, and SHA-256
  existence/integrity of all siblings once per MVCC sequence, then semantically
  decodes and checks identity/time only for the requested ordinal(s).
- Metadata-only reads skip full-commit decoding only when prior full semantic
  validation of the exact commit marker proved the commit has no supersession
  links; commits with supersession links (or unknown supersession state on a
  cold handle) fall back to full supersession validation.
- Write transactions never publish into handle-shared MVCC caches before
  commit succeeds, and any untrusted temporal write disables this path
  immediately and clears shared caches.
- Custom or monkeypatched serializers bypass this path entirely.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from sys import getsizeof
from threading import Lock
from typing import TYPE_CHECKING, TypeVar

from ..kvstores import LMDBReadSnapshotStore, LMDBTransactionStore, PyRexReadSnapshotStore
from ..versioning import TemporalCorruptionError, TemporalVersion
from .temporal_descriptor import (
    ParsedCommitDescriptor,
    StagedVerifiedCommit,
    clone_edge_payload,
    clone_node_payload,
    parse_commit_descriptor,
    parse_commit_metadata_only,
)
from .temporal_keys import (
    decode_temporal_locator,
    temporal_commit_key,
    temporal_record_key,
    temporal_visible_key,
)

if TYPE_CHECKING:
    from ..kvstores import KVStore, LMDBStore, PyRexStore
    from .temporal_reads import TemporalReader
    from .temporal_view_verification import ViewPrefixVerification

__all__ = [
    "MVCCSnapshotCache",
    "ParsedCommitDescriptor",
    "SnapshotDescriptorCache",
    "StagedVerifiedCommit",
    "clone_edge_payload",
    "clone_node_payload",
    "parse_commit_descriptor",
    "parse_commit_metadata_only",
    "resolve_commit_ordinals_for_reader",
    "resolve_horizon_system_time_us",
    "resolve_locators_batch_for_reader",
    "resolve_snapshot_metadata",
    "resolve_snapshot_ordinals",
]


_MAX_DESCRIPTORS = 512
_MAX_DESCRIPTOR_BYTES = 16 * 1024 * 1024
_MAX_METADATA_ENTRIES = 64
_MAX_METADATA_BYTES = 64 * 1024 * 1024
_INLINE_METADATA_THRESHOLD = 64 * 1024
_MAX_VERIFIED_COMMITS = 8192


def _estimate_descriptor_size(desc: ParsedCommitDescriptor) -> int:
    return (
        getsizeof(desc)
        + getsizeof(desc.version_ids)
        + sum(map(getsizeof, desc.version_ids))
        + getsizeof(desc.record_digests)
    )


_V = TypeVar("_V")


def _admit_lru(
    cache: OrderedDict[int, tuple[_V, int]],
    retained: int,
    key: int,
    value: _V,
    size: int,
    max_entries: int,
    max_bytes: int,
) -> int:
    old = cache.pop(key, None)
    if old is not None:
        retained -= old[1]
    if size > max_bytes or max_entries < 1:
        return retained
    while cache and (len(cache) >= max_entries or retained + size > max_bytes):
        _, (_, evicted) = cache.popitem(last=False)
        retained -= evicted
    cache[key] = value, size
    return retained + size


class MVCCSnapshotCache:
    """Handle-owned bounded cache pinned to one exact immutable MVCC sequence.

    Reuses compact validated descriptors, deeply-immutable commit metadata, and
    commit verification flags across repeated read snapshots and clean LMDB
    transactions that observe the exact same verifiable MVCC sequence. Any
    external or untrusted write advances the sequence, immediately preventing
    reuse; any authentication/backend error clears it.
    """

    def __init__(self, parent: LMDBStore | PyRexStore) -> None:
        self._parent = parent
        self._sequence: int | None = None
        self._descriptors: OrderedDict[int, tuple[ParsedCommitDescriptor, int]] = OrderedDict()
        self._metadata: OrderedDict[int, tuple[Mapping[str, object], int]] = OrderedDict()
        self._verified: dict[int, tuple[bool | None, int | None]] = {}
        self._descriptor_bytes = 0
        self._metadata_bytes = 0
        self._lock = Lock()

    def clear(self) -> None:
        with self._lock:
            self._sequence = None
            self._descriptors.clear()
            self._metadata.clear()
            self._verified.clear()
            self._descriptor_bytes = 0
            self._metadata_bytes = 0

    def _store_sequence(self, store: KVStore) -> int | None:
        if (
            (type(store) is LMDBReadSnapshotStore or type(store) is PyRexReadSnapshotStore)
            and store.parent is self._parent
        ):
            identity = store.snapshot_identity
            if identity.verifiable and identity.sequence is not None:
                return identity.sequence
        elif (
            type(store) is LMDBTransactionStore
            and store.parent is self._parent
            and store._base_sequence is not None
            and not store._untrusted_temporal_write
        ):
            return store._base_sequence
        return None

    def _align_sequence_locked(self, seq: int) -> bool:
        if self._sequence == seq:
            return True
        if self._sequence is None or seq > self._sequence:
            self._sequence = seq
            self._descriptors.clear()
            self._metadata.clear()
            self._verified.clear()
            self._descriptor_bytes = 0
            self._metadata_bytes = 0
            return True
        return False

    def _admit_descriptor_locked(self, desc: ParsedCommitDescriptor) -> None:
        compact = desc.compact()
        self._descriptor_bytes = _admit_lru(
            self._descriptors, self._descriptor_bytes, compact.commit_id, compact,
            _estimate_descriptor_size(compact), _MAX_DESCRIPTORS, _MAX_DESCRIPTOR_BYTES,
        )

    def _admit_metadata_locked(
        self, commit_id: int, metadata: Mapping[str, object], raw_bytes: int
    ) -> None:
        self._metadata_bytes = _admit_lru(
            self._metadata, self._metadata_bytes, commit_id, metadata,
            raw_bytes, _MAX_METADATA_ENTRIES, _MAX_METADATA_BYTES,
        )

    def _mark_verified_locked(
        self,
        commit_id: int,
        *,
        has_supersession: bool | None,
        system_time_us: int | None = None,
    ) -> None:
        existing = self._verified.get(commit_id)
        if existing is not None:
            cur_sup, cur_time = existing
            new_sup = has_supersession if cur_sup is None and has_supersession is not None else cur_sup
            new_time = system_time_us if cur_time is None and system_time_us is not None else cur_time
            if new_sup != cur_sup or new_time != cur_time:
                self._verified[commit_id] = (new_sup, new_time)
            return
        if len(self._verified) < _MAX_VERIFIED_COMMITS:
            self._verified[commit_id] = (has_supersession, system_time_us)

    def lookup_descriptor(self, store: KVStore, commit_id: int) -> ParsedCommitDescriptor | None:
        seq = self._store_sequence(store)
        if seq is None or _MAX_DESCRIPTORS < 1:
            return None
        with self._lock:
            if self._sequence != seq:
                return None
            entry = self._descriptors.get(commit_id)
            if entry is None or entry[1] > _MAX_DESCRIPTOR_BYTES:
                return None
            self._descriptors.move_to_end(commit_id)
            return entry[0]

    def admit_descriptor(self, store: KVStore, desc: ParsedCommitDescriptor) -> None:
        seq = self._store_sequence(store)
        if seq is None or _MAX_DESCRIPTORS < 1:
            return
        with self._lock:
            if not self._align_sequence_locked(seq):
                return
            self._admit_descriptor_locked(desc)

    def lookup_metadata(self, store: KVStore, commit_id: int) -> Mapping[str, object] | None:
        seq = self._store_sequence(store)
        if seq is None or _MAX_METADATA_ENTRIES < 1:
            return None
        with self._lock:
            if self._sequence != seq:
                return None
            entry = self._metadata.get(commit_id)
            if entry is None or entry[1] > _MAX_METADATA_BYTES:
                return None
            self._metadata.move_to_end(commit_id)
            return entry[0]

    def admit_metadata(
        self, store: KVStore, commit_id: int, metadata: Mapping[str, object], raw_bytes: int
    ) -> None:
        seq = self._store_sequence(store)
        if seq is None or _MAX_METADATA_ENTRIES < 1 or raw_bytes > _MAX_METADATA_BYTES:
            return
        with self._lock:
            if not self._align_sequence_locked(seq):
                return
            self._admit_metadata_locked(commit_id, metadata, raw_bytes)

    def verified_entry(self, store: KVStore, commit_id: int) -> tuple[bool | None, int | None] | None:
        seq = self._store_sequence(store)
        if seq is None:
            return None
        with self._lock:
            if self._sequence != seq:
                return None
            return self._verified.get(commit_id)

    def mark_verified(
        self,
        store: KVStore,
        commit_id: int,
        *,
        has_supersession: bool | None,
        system_time_us: int | None = None,
    ) -> None:
        seq = self._store_sequence(store)
        if seq is None:
            return
        with self._lock:
            if not self._align_sequence_locked(seq):
                return
            self._mark_verified_locked(
                commit_id, has_supersession=has_supersession, system_time_us=system_time_us
            )

    def advance_after_commit(
        self,
        base_sequence: int,
        commit_sequence: int,
        staged: Sequence[StagedVerifiedCommit],
        *,
        local_descriptors: Sequence[ParsedCommitDescriptor] = (),
        local_metadata: Sequence[tuple[int, Mapping[str, object], int]] = (),
        local_verified: Sequence[tuple[int, bool | None, int | None]] = (),
    ) -> None:
        """Advance MVCC-pinned descriptors/metadata across an authorized LMDB commit."""
        with self._lock:
            if self._sequence == base_sequence:
                self._sequence = commit_sequence
            else:
                self._sequence = commit_sequence
                self._descriptors.clear()
                self._metadata.clear()
                self._verified.clear()
                self._descriptor_bytes = 0
                self._metadata_bytes = 0
            for cid, has_sup, sys_time in local_verified:
                self._mark_verified_locked(
                    cid, has_supersession=has_sup, system_time_us=sys_time
                )
            for desc in local_descriptors:
                self._admit_descriptor_locked(desc)
            for cid, meta, raw_bytes in local_metadata:
                self._admit_metadata_locked(cid, meta, raw_bytes)
            for item in staged:
                self._mark_verified_locked(
                    item.commit_id,
                    has_supersession=item.has_supersession,
                    system_time_us=item.system_time_us,
                )
                self._admit_descriptor_locked(item.descriptor)
                self._admit_metadata_locked(
                    item.commit_id, item.metadata, item.descriptor_bytes
                )


class SnapshotDescriptorCache:
    """Scope-local bounded descriptor cache for one snapshot or LMDB transaction.

    Cleared on scope exit and on any authentication or backend error. May read
    through a handle-owned ``MVCCSnapshotCache`` strictly at the exact same
    verifiable MVCC sequence; write transactions keep newly verified entries
    local until commit succeeds.
    """

    def __init__(
        self,
        store: KVStore,
        *,
        shared: MVCCSnapshotCache | None = None,
        allow_shared_write: bool = True,
    ) -> None:
        self.store = store
        self._shared = shared
        self._allow_shared_write = allow_shared_write
        self._descriptors: OrderedDict[int, tuple[ParsedCommitDescriptor, int]] = OrderedDict()
        self._metadata: OrderedDict[int, tuple[Mapping[str, object], int]] = OrderedDict()
        self._verified: dict[int, tuple[bool | None, int | None]] = {}
        self._staged_commits: list[StagedVerifiedCommit] = []
        self.retained_bytes = 0
        self.retained_metadata_bytes = 0
        self._lock = Lock()

    def clear(self, *, clear_shared: bool = False) -> None:
        with self._lock:
            self._descriptors.clear()
            self._metadata.clear()
            self._verified.clear()
            self._staged_commits.clear()
            self.retained_bytes = 0
            self.retained_metadata_bytes = 0
        if clear_shared and self._shared is not None:
            self._shared.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._descriptors)

    def stage_commit(self, item: StagedVerifiedCommit) -> None:
        """Record an authenticated newly-published commit locally until commit succeeds."""
        with self._lock:
            self._staged_commits.append(item)
            if len(self._verified) < _MAX_VERIFIED_COMMITS or item.commit_id in self._verified:
                self._verified[item.commit_id] = (item.has_supersession, item.system_time_us)
        self._admit_descriptor_local(item.descriptor)
        self._admit_metadata_local(item.commit_id, item.metadata, item.descriptor_bytes)

    def drain_for_commit(
        self,
    ) -> tuple[
        tuple[StagedVerifiedCommit, ...],
        tuple[ParsedCommitDescriptor, ...],
        tuple[tuple[int, Mapping[str, object], int], ...],
        tuple[tuple[int, bool | None, int | None], ...],
    ]:
        """Return staged commits and locally verified entries to publish on commit."""
        with self._lock:
            staged = tuple(self._staged_commits)
            self._staged_commits.clear()
            descriptors = tuple(desc for desc, _ in self._descriptors.values())
            metadata = tuple((cid, meta, sz) for cid, (meta, sz) in self._metadata.items())
            verified = tuple((cid, sup, ts) for cid, (sup, ts) in self._verified.items())
            return staged, descriptors, metadata, verified

    def mark_verified(
        self,
        commit_id: int,
        *,
        has_supersession: bool | None,
        system_time_us: int | None = None,
    ) -> None:
        """Record that ``commit_id`` passed byte authentication on ``self.store``."""
        with self._lock:
            existing = self._verified.get(commit_id)
            if existing is not None:
                cur_sup, cur_time = existing
                new_sup = has_supersession if cur_sup is None and has_supersession is not None else cur_sup
                new_time = system_time_us if cur_time is None and system_time_us is not None else cur_time
                if new_sup != cur_sup or new_time != cur_time:
                    self._verified[commit_id] = (new_sup, new_time)
            elif len(self._verified) < _MAX_VERIFIED_COMMITS:
                self._verified[commit_id] = (has_supersession, system_time_us)
        if self._shared is not None and self._allow_shared_write:
            self._shared.mark_verified(
                self.store,
                commit_id,
                has_supersession=has_supersession,
                system_time_us=system_time_us,
            )

    def _verified_entry(self, commit_id: int) -> tuple[bool | None, int | None] | None:
        with self._lock:
            entry = self._verified.get(commit_id)
        if entry is not None:
            return entry
        if self._shared is not None:
            shared_entry = self._shared.verified_entry(self.store, commit_id)
            if shared_entry is not None:
                with self._lock:
                    if commit_id not in self._verified and len(self._verified) < _MAX_VERIFIED_COMMITS:
                        self._verified[commit_id] = shared_entry
                return shared_entry
        return None

    def is_verified(self, commit_id: int) -> bool:
        return self._verified_entry(commit_id) is not None

    def has_supersession(self, commit_id: int) -> bool | None:
        entry = self._verified_entry(commit_id)
        return None if entry is None else entry[0]

    def verified_system_time_us(self, commit_id: int) -> int | None:
        """Return ``system_time_us`` only if verified on ``self.store`` with no supersession."""
        entry = self._verified_entry(commit_id)
        if entry is None:
            return None
        has_sup, system_time_us = entry
        if has_sup is False and system_time_us is not None:
            return system_time_us
        return None

    def _lookup_descriptor(self, commit_id: int) -> ParsedCommitDescriptor | None:
        with self._lock:
            entry = self._descriptors.get(commit_id)
            if entry is not None:
                self._descriptors.move_to_end(commit_id)
                return entry[0]
        if self._shared is not None:
            shared_desc = self._shared.lookup_descriptor(self.store, commit_id)
            if shared_desc is not None:
                self._admit_descriptor_local(shared_desc)
                return shared_desc
        return None

    def _admit_descriptor_local(self, desc: ParsedCommitDescriptor) -> None:
        compact = desc.compact()
        size = _estimate_descriptor_size(compact)
        with self._lock:
            self.retained_bytes = _admit_lru(
                self._descriptors, self.retained_bytes, compact.commit_id, compact,
                size, _MAX_DESCRIPTORS, _MAX_DESCRIPTOR_BYTES,
            )

    def _admit_descriptor(self, desc: ParsedCommitDescriptor) -> None:
        compact = desc.compact()
        self._admit_descriptor_local(compact)
        if self._shared is not None and self._allow_shared_write:
            self._shared.admit_descriptor(self.store, compact)

    def lookup_metadata(self, commit_id: int) -> Mapping[str, object] | None:
        with self._lock:
            entry = self._metadata.get(commit_id)
            if entry is not None:
                self._metadata.move_to_end(commit_id)
                return entry[0]
        if self._shared is not None:
            shared_meta = self._shared.lookup_metadata(self.store, commit_id)
            if shared_meta is not None:
                return shared_meta
        return None

    def _admit_metadata_local(
        self, commit_id: int, metadata: Mapping[str, object], raw_bytes: int
    ) -> None:
        with self._lock:
            self.retained_metadata_bytes = _admit_lru(
                self._metadata, self.retained_metadata_bytes, commit_id, metadata,
                raw_bytes, _MAX_METADATA_ENTRIES, _MAX_METADATA_BYTES,
            )

    def admit_metadata(self, commit_id: int, metadata: Mapping[str, object], raw_bytes: int) -> None:
        self._admit_metadata_local(commit_id, metadata, raw_bytes)
        if self._shared is not None and self._allow_shared_write:
            self._shared.admit_metadata(self.store, commit_id, metadata, raw_bytes)

    def load_descriptor_and_envelopes(
        self,
        store: KVStore,
        commit_id: int,
        *,
        ordinals: Sequence[int] = (),
        view_prefix_verification: ViewPrefixVerification | None = None,
        need_metadata: bool = False,
    ) -> tuple[ParsedCommitDescriptor, dict[int, bytes]] | None:
        """Authenticate ``commit_id`` on ``self.store`` and fetch selected envelopes."""
        if store is not self.store:
            return None
        desc = self._lookup_descriptor(commit_id)
        already_verified = self.is_verified(commit_id)
        selected: dict[int, bytes] = {}
        wanted = frozenset(ordinals)

        if desc is None:
            marker = store.get_metadata(temporal_visible_key(commit_id))
            if marker is None:
                return None
            descriptor_payload = store.get_metadata(temporal_commit_key(commit_id))
            if descriptor_payload is None or hashlib.sha256(descriptor_payload).digest() != marker:
                raise TemporalCorruptionError("temporal commit marker does not match its descriptor")
            include_meta = need_metadata or len(descriptor_payload) <= _INLINE_METADATA_THRESHOLD
            parsed = parse_commit_descriptor(
                commit_id, descriptor_payload, include_metadata=include_meta
            )
            if not already_verified:
                _verify_all_siblings(store, commit_id, parsed, wanted, selected)
                known_sup = (
                    None
                    if view_prefix_verification is None
                    else view_prefix_verification.known_supersession(commit_id, marker)
                )
                self.mark_verified(
                    commit_id,
                    has_supersession=known_sup,
                    system_time_us=parsed.system_time.epoch_microseconds,
                )
                already_verified = True
            self._admit_descriptor(parsed)
            if parsed.metadata is not None:
                self.admit_metadata(commit_id, parsed.metadata, len(descriptor_payload))
            desc = parsed
        elif not already_verified:
            _verify_all_siblings(store, commit_id, desc, wanted, selected)
            self.mark_verified(
                commit_id,
                has_supersession=None,
                system_time_us=desc.system_time.epoch_microseconds,
            )

        count = len(desc.version_ids)
        for ordinal in wanted:
            if ordinal < 0 or ordinal >= count:
                raise TemporalCorruptionError("temporal index locator ordinal is out of range")
            if ordinal in selected:
                continue
            envelope = store.get_metadata(temporal_record_key(commit_id, ordinal))
            if envelope is None or hashlib.sha256(envelope).digest() != desc.digest_at(ordinal):
                raise TemporalCorruptionError("temporal commit record is missing or corrupt")
            selected[ordinal] = envelope
        return desc, selected

    def load_metadata(
        self,
        store: KVStore,
        commit_id: int,
        *,
        view_prefix_verification: ViewPrefixVerification | None = None,
    ) -> Mapping[str, object] | None:
        """Load deeply-immutable commit metadata for a verified assertion-only commit."""
        if store is not self.store:
            return None
        cached_meta = self.lookup_metadata(commit_id)
        if cached_meta is not None:
            return cached_meta
        if self.is_verified(commit_id):
            marker = store.get_metadata(temporal_visible_key(commit_id))
            if marker is None:
                return None
            descriptor_payload = store.get_metadata(temporal_commit_key(commit_id))
            if descriptor_payload is None or hashlib.sha256(descriptor_payload).digest() != marker:
                raise TemporalCorruptionError("temporal commit marker does not match its descriptor")
            meta = parse_commit_metadata_only(commit_id, descriptor_payload)
            self.admit_metadata(commit_id, meta, len(descriptor_payload))
            return meta
        loaded = self.load_descriptor_and_envelopes(
            store,
            commit_id,
            view_prefix_verification=view_prefix_verification,
            need_metadata=True,
        )
        return None if loaded is None else loaded[0].metadata


def _verify_all_siblings(
    store: KVStore,
    commit_id: int,
    desc: ParsedCommitDescriptor,
    wanted: frozenset[int],
    selected: dict[int, bytes],
) -> None:
    """Authenticate existence and SHA-256 of every envelope in ``commit_id`` once."""
    for ordinal in range(len(desc.version_ids)):
        envelope = store.get_metadata(temporal_record_key(commit_id, ordinal))
        if envelope is None or hashlib.sha256(envelope).digest() != desc.digest_at(ordinal):
            raise TemporalCorruptionError("temporal commit record is missing or corrupt")
        if ordinal in wanted:
            selected[ordinal] = envelope


def resolve_snapshot_ordinals(
    reader: TemporalReader,
    commit_id: int,
    ordinals: Sequence[int],
) -> dict[int, TemporalVersion] | None:
    """Decode only the requested ordinals from a pinned snapshot or clean LMDB txn commit."""
    cache = reader.snapshot_descriptors
    if cache is None or cache.store is not reader.store:
        return None
    try:
        loaded = cache.load_descriptor_and_envelopes(
            reader.store,
            commit_id,
            ordinals=ordinals,
            view_prefix_verification=reader.view_prefix_verification,
        )
        if loaded is None:
            return None
        desc, envelopes = loaded
        resolved: dict[int, TemporalVersion] = {}
        for ordinal in ordinals:
            if ordinal in resolved:
                continue
            version = reader.decode_version(envelopes[ordinal])
            if (
                version.version_id != desc.version_ids[ordinal]
                or version.commit_id != commit_id
                or version.commit_ordinal != ordinal
            ):
                raise TemporalCorruptionError("temporal commit record does not match its descriptor")
            if version.system_time != desc.system_time:
                raise TemporalCorruptionError("temporal version system time does not match its commit")
            resolved[ordinal] = version
        return resolved
    except BaseException:
        reader.commit_cache.clear()
        cache.clear(clear_shared=True)
        raise


def resolve_snapshot_metadata(
    reader: TemporalReader,
    commit_id: int,
) -> Mapping[str, object] | None:
    """Resolve commit metadata on a pinned snapshot or clean LMDB txn without full decode."""
    cache = reader.snapshot_descriptors
    if cache is None or cache.store is not reader.store:
        commit = reader.get_commit_cached(commit_id)
        return None if commit is None else commit.metadata
    key = (id(reader.store), commit_id)
    cached = reader.commit_cache.lookup(key)
    if (
        cached is not None
        and cached.store is reader.store
        and cached.decoder is reader.entity_serializer
        and cached.snapshot_supersession_validated
    ):
        return cached.commit.metadata
    try:
        has_sup = cache.has_supersession(commit_id)
        if has_sup is None and reader.view_prefix_verification is not None:
            verification = reader.view_prefix_verification
            if cache.is_verified(commit_id):
                marker = reader.store.get_metadata(temporal_visible_key(commit_id))
                if marker is None:
                    return None
                has_sup = verification.known_supersession(commit_id, marker)
                if has_sup is False:
                    cache.mark_verified(commit_id, has_supersession=False)
            else:
                warm = verification.recheck_with_supersession(reader.store, commit_id)
                if warm is not None:
                    _, has_sup = warm
                    cache.mark_verified(commit_id, has_supersession=has_sup)
        if has_sup is False:
            return cache.load_metadata(
                reader.store,
                commit_id,
                view_prefix_verification=reader.view_prefix_verification,
            )
    except BaseException:
        reader.commit_cache.clear()
        cache.clear(clear_shared=True)
        raise
    prior = reader.commit_cache.lookup(key)
    commit = reader.get_commit_cached(commit_id)
    if commit is None:
        return None
    has_sup_full = any(v.supersedes_version_id is not None for v in commit.versions)
    entry = reader.commit_cache.lookup(key)
    if (
        reader.view_prefix_verification is not None
        and entry is not None
        and entry is not prior
        and entry.commit is commit
    ):
        marker = hashlib.sha256(entry.descriptor).digest()
        reader.view_prefix_verification.remember(
            commit_id, marker, entry.envelope_digests, has_supersession=has_sup_full,
            system_time_us=commit.system_time.epoch_microseconds,
            store=reader.store,
        )
    cache.mark_verified(
        commit_id,
        has_supersession=has_sup_full,
        system_time_us=commit.system_time.epoch_microseconds,
    )
    if not has_sup_full and entry is not None:
        cache.admit_metadata(commit_id, commit.metadata, len(entry.descriptor))
    return commit.metadata


def resolve_horizon_system_time_us(reader: TemporalReader, horizon: int) -> int | None:
    """Return validated ``system_time_us`` for ``horizon`` without decoding assertion-only commits."""
    if not horizon:
        return None
    if reader._snapshot_descriptors_eligible() and reader.snapshot_descriptors is not None:
        fast = reader.snapshot_descriptors.verified_system_time_us(horizon)
        if fast is not None:
            return fast
    commit = reader.get_commit_cached(horizon)
    if commit is None:
        raise ValueError("through_commit does not identify a visible commit")
    return commit.system_time.epoch_microseconds


def resolve_commit_ordinals_for_reader(
    reader: TemporalReader, commit_id: int, ordinals: Sequence[int]
) -> dict[int, TemporalVersion] | None:
    """Resolve one or more ordinals from a single commit without redundant decodes."""
    unique = tuple(dict.fromkeys(ordinals))
    if not unique:
        return {}
    if any(ordinal < 0 for ordinal in unique):
        raise TemporalCorruptionError("temporal index locator ordinal is out of range")
    if reader._snapshot_descriptors_eligible():
        if reader.commit_cache.lookup((id(reader.store), commit_id)) is None:
            return resolve_snapshot_ordinals(reader, commit_id, unique)
    if len(unique) <= 64:
        memo = reader._catalog_for_targeted_read(commit_id)
        if memo is not None:
            try:
                selected = memo.recheck_versions(reader.store, commit_id, frozenset(unique))
                if selected is not None:
                    return {ordinal: reader.decode_version(selected[ordinal]) for ordinal in unique}
            except BaseException:
                reader.commit_cache.clear()
                memo.clear()
                raise
    commit = reader.get_commit_cached(commit_id, _validate_supersession=False)
    if commit is None:
        return None
    count = len(commit.versions)
    for ordinal in unique:
        if ordinal >= count:
            raise TemporalCorruptionError("temporal index locator ordinal is out of range")
    return {ordinal: reader.copy_payload(commit.versions[ordinal]) for ordinal in unique}


def resolve_locators_batch_for_reader(
    reader: TemporalReader, locators: Iterable[bytes]
) -> dict[bytes, TemporalVersion | None]:
    """Resolve distinct opaque locators grouped by commit."""
    if isinstance(locators, (bytes, bytearray, str)):
        raise TypeError("locators must be an iterable of opaque locator bytes")
    distinct = list(dict.fromkeys(locators))
    resolved: dict[bytes, TemporalVersion | None] = {locator: None for locator in distinct}
    if not distinct:
        return resolved
    by_commit: dict[int, list[tuple[bytes, int]]] = {}
    for locator in distinct:
        commit_id, ordinal = decode_temporal_locator(locator)
        by_commit.setdefault(commit_id, []).append((locator, ordinal))
    for commit_id, items in sorted(by_commit.items()):
        ordinals = tuple(dict.fromkeys(ordinal for _, ordinal in items))
        versions = resolve_commit_ordinals_for_reader(reader, commit_id, ordinals)
        if versions is not None:
            for locator, ordinal in items:
                resolved[locator] = versions[ordinal]
    return resolved
