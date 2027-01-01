"""Bounded strict-miss admission and MVCC-verified version-index coverage."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from dataclasses import dataclass
from sys import getsizeof
from threading import Lock
from typing import TYPE_CHECKING, Iterator, Mapping, Sequence

from ..kvstores import LMDBReadSnapshotStore, PyRexReadSnapshotStore
from ..versioning import TemporalCorruptionError, immutable_metadata
from . import temporal_indexes as _temporal_indexes
from .temporal_keys import (
    temporal_commit_key,
    temporal_locator,
    temporal_record_key,
    temporal_visible_key,
)
from .temporal_view_verification import uses_stock_json

if TYPE_CHECKING:
    from ..kvstores import KVStore, LMDBStore, PyRexStore
    from ..versioning import TemporalVersion
    from .temporal_reads import TemporalReader


EXPERIMENT_ENV = "GESTALTDB_EXPERIMENTAL_TEMPORAL_CATALOG"
_MAX_COMMITS = 4096
_MAX_BYTES = 8 * 1024 * 1024
_MAX_SELECTED_BYTES = 4 * 1024 * 1024
_DIGEST_SIZE = 32


@dataclass(frozen=True, slots=True)
class _VerifiedCoverage:
    sequence: int
    generation: int
    through_commit: int


class VersionCoverageTracker:
    """Handle-owned O(1) proof that ``VERSION_INDEX`` is complete at an MVCC sequence.

    Only records a sequence-bound prefix ``1..through_commit`` when every commit
    in that prefix has passed full canonical verification (or was published by
    ``TemporalCommitter`` with ``indexes_publishable=True``) AND every version
    in that prefix has its exact unique locator in ``VERSION_INDEX[generation]``.

    Any external write (tampering, raw store write, another process) strictly
    advances the backend MVCC sequence, automatically invalidating coverage and
    forcing fail-closed canonical verification.
    """

    def __init__(self, parent: LMDBStore | PyRexStore) -> None:
        self._parent = parent
        self._coverage: _VerifiedCoverage | None = None
        self._lock = Lock()

    def clear(self) -> None:
        with self._lock:
            self._coverage = None

    def snapshot(self) -> _VerifiedCoverage | None:
        with self._lock:
            return self._coverage

    def publish(self, sequence: int, generation: int, through_commit: int) -> None:
        if through_commit < 1:
            return
        with self._lock:
            self._coverage = _VerifiedCoverage(sequence, generation, through_commit)


class ScopeVersionCoverage:
    """Transaction- or snapshot-scoped tracker bound to one MVCC start sequence."""

    def __init__(
        self,
        owner: VersionCoverageTracker,
        store: KVStore,
        *,
        start_sequence: int | None,
        readonly: bool,
    ) -> None:
        self.owner = owner
        self.store = store
        self.start_sequence = start_sequence
        self.readonly = readonly
        self.local_generation: int | None = None
        self.local_through: int = 0
        self.tainted: bool = False
        self.staged_catalog: AdmissionCatalogMemo | None = None

    def is_clean(self) -> bool:
        return not self.tainted and not getattr(self.store, "_untrusted_temporal_write", False)

    def verified_prefix(self, generation: int, through_commit: int) -> int:
        if through_commit < 1 or self.start_sequence is None or not self.is_clean():
            return 0
        if self.local_generation == generation and self.local_through > 0:
            return min(through_commit, self.local_through)
        cov = self.owner.snapshot()
        if cov is not None and cov.sequence == self.start_sequence and cov.generation == generation:
            return min(through_commit, cov.through_commit)
        return 0

    def record_verified_scan(self, generation: int, through_commit: int) -> None:
        if through_commit < 1 or not self.is_clean():
            return
        if self.local_generation == generation:
            self.local_through = max(self.local_through, through_commit)
        else:
            self.local_generation = generation
            self.local_through = through_commit
        if self.readonly and self.start_sequence is not None:
            self.owner.publish(self.start_sequence, generation, self.local_through)

    def record_commit(self, previous_commit_id: int, commit_id: int, generation: int) -> None:
        if not self.is_clean():
            self.taint()
            return
        if previous_commit_id == 0 or self.verified_prefix(generation, previous_commit_id) == previous_commit_id:
            self.local_generation = generation
            self.local_through = commit_id

    def taint(self) -> None:
        self.tainted = True
        self.local_generation = None
        self.local_through = 0
        self.staged_catalog = None

    def finalize_commit(self, commit_sequence: int | None, catalog: AdmissionCatalogMemo | None) -> None:
        staged, self.staged_catalog = self.staged_catalog, None
        if self.readonly:
            return
        if not self.is_clean():
            self.owner.clear()
            return
        if commit_sequence is None:
            return  # No authoritative new state identity. Keep any older proof at its original sequence.
        if staged is not None and catalog is not None:
            staged.transfer_to(catalog)
        if self.local_generation is not None and self.local_through > 0:
            self.owner.publish(commit_sequence, self.local_generation, self.local_through)
            return
        cov = self.owner.snapshot()
        if cov is not None and cov.sequence == self.start_sequence:
            self.owner.publish(commit_sequence, cov.generation, cov.through_commit)
            return
        self.owner.clear()


@contextmanager
def authorize_temporal_write(store: KVStore) -> Iterator[None]:
    """Bracket authorized TemporalCommitter writes on a transaction store."""
    depth = getattr(store, "_authorized_temporal_depth", None)
    if depth is None:
        yield
        return
    setattr(store, "_authorized_temporal_depth", depth + 1)
    try:
        yield
    finally:
        setattr(store, "_authorized_temporal_depth", getattr(store, "_authorized_temporal_depth") - 1)


def verify_commit_version_index_complete(
    store: KVStore,
    generation: int,
    commit_id: int,
    ordered_version_ids: Sequence[str],
) -> bool:
    """Verify every version in ``commit_id`` has its exact unique locator in ``VERSION_INDEX``."""
    index_name = _temporal_indexes.index_name(_temporal_indexes.VERSION_INDEX, generation)
    for ordinal, version_id in enumerate(ordered_version_ids):
        expected = temporal_locator(commit_id, ordinal)
        locators = list(store.iter_index_prefix(index_name, [version_id.encode("ascii")]))
        if len(locators) != 1 or locators[0] != expected:
            return False
    return True


def strict_miss_scan_with_coverage(
    reader: TemporalReader,
    generation: int,
    through_commit: int,
    missing: set[str],
) -> None:
    """Prove absence for ``missing`` over ``1..through_commit`` or raise on omission."""
    stock_json = uses_stock_json(reader.entity_serializer)
    memo = reader.admission_catalog if stock_json else None
    coverage = reader.version_coverage if stock_json else None
    verified_prefix = (
        coverage.verified_prefix(generation, through_commit) if coverage is not None else 0
    )
    if verified_prefix >= through_commit:
        return
    check_index_completeness = coverage is not None and coverage.is_clean()
    all_indexed = check_index_completeness
    for commit_id in range(verified_prefix + 1, through_commit + 1):
        has_member, ordered_ids = reader._strict_miss_has_member(commit_id, missing, memo)
        if has_member:
            raise TemporalCorruptionError(
                "temporal version index omitted authenticated membership"
            )
        if all_indexed:
            if ordered_ids is None or not verify_commit_version_index_complete(
                reader.store, generation, commit_id, ordered_ids
            ):
                all_indexed = False
    if all_indexed and coverage is not None:
        coverage.record_verified_scan(generation, through_commit)


@dataclass(frozen=True, slots=True)
class _Catalog:
    marker: bytes
    record_digests: bytes
    version_ids: frozenset[str]
    has_supersession: bool
    ordered_ids: tuple[str, ...] = ()


class AdmissionCatalogMemo:
    """Bounded evidence only; never remember absence or index coverage.

    A miss must still read the current marker, descriptor and every record.
    Keep the admitted prefix when full: evicting those entries in an ascending
    scan makes the next scan miss every entry even if none changed.
    """

    def __init__(self) -> None:
        self._entries: dict[int, tuple[_Catalog, int]] = {}
        self.retained_bytes = 0
        self._lock = Lock()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.retained_bytes = 0

    def can_remember(self, commit_id: int) -> bool:
        with self._lock:
            return (commit_id in self._entries or (
                len(self._entries) < _MAX_COMMITS and self.retained_bytes < _MAX_BYTES
            ))

    def remember(self, commit_id: int, marker: bytes, digests: tuple[bytes, ...], ids: frozenset[str], *,
                 has_supersession: bool, ordered_ids: tuple[str, ...] = ()) -> None:
        catalog = _Catalog(marker, b"".join(digests), ids, has_supersession, ordered_ids)
        # Account for retained objects, not mapping/allocator overhead or RSS.
        size = sum(map(getsizeof, (commit_id, (catalog, 0), 0, catalog, marker, catalog.record_digests, ids)))
        size += getsizeof(ordered_ids) + sum(map(getsizeof, ids))
        self._remember(commit_id, catalog, size)

    def transfer_to(self, target: AdmissionCatalogMemo) -> None:
        """Merge a transaction-local catalog after its commit succeeds."""
        with self._lock:
            entries = tuple(self._entries.items())
        for commit_id, (entry, size) in entries:
            target._remember(commit_id, entry, size)

    def _remember(self, commit_id: int, catalog: _Catalog, size: int) -> None:
        with self._lock:
            old = self._entries.get(commit_id)
            retained = self.retained_bytes - (0 if old is None else old[1])
            if (old is None and len(self._entries) >= _MAX_COMMITS) or retained + size > _MAX_BYTES:
                return
            self._entries[commit_id] = catalog, size
            self.retained_bytes = retained + size

    def _recheck(self, store: KVStore, commit_id: int, *, ordinals: frozenset[int] = frozenset(),
                 require_no_supersession: bool = False) -> tuple[_Catalog, bytes, dict[int, bytes]] | None:
        with self._lock:
            entry = self._entries.get(commit_id)
        if entry is None:
            return None
        catalog = entry[0]
        if require_no_supersession and catalog.has_supersession:
            return None  # A metadata read must still check linked targets.
        if store.get_metadata(temporal_visible_key(commit_id)) != catalog.marker:
            return None  # Ordinary validation handles changes, gaps, and bad markers.
        descriptor = store.get_metadata(temporal_commit_key(commit_id))
        if descriptor is None or hashlib.sha256(descriptor).digest() != catalog.marker:
            raise TemporalCorruptionError("temporal commit marker does not match its descriptor")
        selected: dict[int, bytes] = {}
        selected_bytes = 0
        for i, start in enumerate(range(0, len(catalog.record_digests), _DIGEST_SIZE)):
            envelope = store.get_metadata(temporal_record_key(commit_id, i))
            if envelope is None or hashlib.sha256(envelope).digest() != catalog.record_digests[start:start + _DIGEST_SIZE]:
                raise TemporalCorruptionError("temporal commit record is missing or corrupt")
            if i in ordinals:
                selected_bytes += len(envelope)
                if selected_bytes > _MAX_SELECTED_BYTES:
                    return None  # The caller must complete the normal validation path.
                selected[i] = envelope
        return catalog, descriptor, selected

    def recheck(self, store: KVStore, commit_id: int) -> _Catalog | None:
        validated = self._recheck(store, commit_id)
        return None if validated is None else validated[0]

    def recheck_version(self, store: KVStore, commit_id: int, ordinal: int) -> bytes | None:
        selected = self.recheck_versions(store, commit_id, frozenset((ordinal,)))
        return None if selected is None else selected[ordinal]

    def recheck_versions(self, store: KVStore, commit_id: int,
                         ordinals: frozenset[int]) -> dict[int, bytes] | None:
        validated = self._recheck(store, commit_id, ordinals=ordinals)
        if validated is None:
            return None
        if len(validated[2]) != len(ordinals):
            raise TemporalCorruptionError("temporal index locator ordinal is out of range")
        return validated[2]

    def recheck_metadata(self, store: KVStore, commit_id: int) -> Mapping[str, object] | None:
        validated = self._recheck(store, commit_id, require_no_supersession=True)
        if validated is None:
            return None
        # These exact descriptor bytes have already passed all schema checks.
        return immutable_metadata(json.loads(validated[1]).get("metadata", {}))


def resolve_indexed_hits(reader: TemporalReader, commit_id: int, hits: list[tuple[str, int]],
                         resolved: dict[str, TemporalVersion | None], missing: set[str]) -> None:
    """Authenticate a group once, falling back to decoded commit admission."""
    if reader._snapshot_descriptors_eligible() and reader.commit_cache.lookup((id(reader.store), commit_id)) is None:
        from .temporal_snapshot_reads import resolve_snapshot_ordinals

        ordinals = tuple(dict.fromkeys(ordinal for _, ordinal in hits))
        versions = resolve_snapshot_ordinals(reader, commit_id, ordinals)
        if versions is None:
            missing.update(value for value, _ in hits)
            return
        for value, ordinal in hits:
            version = versions[ordinal]
            _check_indexed_version(version, value, commit_id, ordinal)
            resolved[value] = version
        return
    selected = None
    if len(hits) <= 64:
        memo = reader._catalog_for_targeted_read(commit_id)
        if memo is not None:
            selected = memo.recheck_versions(reader.store, commit_id, frozenset(ordinal for _, ordinal in hits))
    if selected is not None:
        for value, ordinal in hits:
            # A separate decode yields a caller-owned result, not a shared entity.
            version = reader.decode_version(selected[ordinal])
            _check_indexed_version(version, value, commit_id, ordinal)
            resolved[value] = version
        return
    commit = reader.get_commit_cached(commit_id, _validate_supersession=False)
    if commit is None:
        missing.update(value for value, _ in hits)
        return
    for value, ordinal in hits:
        if ordinal >= len(commit.versions):
            raise TemporalCorruptionError("temporal index locator ordinal is out of range")
        version = commit.versions[ordinal]
        _check_indexed_version(version, value, commit_id, ordinal)
        resolved[value] = reader.copy_payload(version)


def _check_indexed_version(version: TemporalVersion, value: str, commit_id: int, ordinal: int) -> None:
    if version.version_id != value or version.commit_id != commit_id or version.commit_ordinal != ordinal:
        raise TemporalCorruptionError("temporal index locator does not match its authenticated version")
