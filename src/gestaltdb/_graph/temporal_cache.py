"""Bounded, scope-owned accounting for already validated temporal commits."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from threading import Lock
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from ..kvstores import KVStore
    from ..versioning import TemporalCommit
    from .entities import GraphEntityDictSerializer

CommitCacheKey: TypeAlias = tuple[int, int]


@dataclass(frozen=True, slots=True)
class CommitCacheEntry:
    store: KVStore
    descriptor: bytes
    envelope_sizes: tuple[int, ...]
    commit: TemporalCommit
    decoder: GraphEntityDictSerializer
    envelope_digests: tuple[bytes, ...]
    snapshot_supersession_validated: bool = False


_SizedEntry: TypeAlias = tuple[CommitCacheEntry, int]


class CommitCache(Mapping[CommitCacheKey, "CommitCacheEntry"]):
    """Track serialized occupancy on mutation instead of walking retained entries.

    The serialized budget is not a decoded heap/RSS bound. This cache neither
    validates bytes nor permits reuse across store scopes; those decisions
    belong to the reader. All mutations update accounting under the same lock.
    """

    def __init__(self) -> None:
        self._entries: OrderedDict[CommitCacheKey, _SizedEntry] = OrderedDict()
        self._serialized_bytes = 0
        self._lock = Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[CommitCacheKey]:
        with self._lock:
            return iter(tuple(self._entries))

    def __getitem__(self, key: CommitCacheKey) -> CommitCacheEntry:
        return self._entries[key][0]

    def lookup(self, key: CommitCacheKey) -> CommitCacheEntry | None:
        value = self._entries.get(key)
        return None if value is None else value[0]

    def mark_snapshot_supersession_validated(self, key: CommitCacheKey, entry: CommitCacheEntry) -> None:
        """Upgrade the exact retained entry without changing occupancy or FIFO order."""
        with self._lock:
            value = self._entries.get(key)
            if value is not None and value[0] is entry:
                self._entries[key] = replace(entry, snapshot_supersession_validated=True), value[1]

    @property
    def serialized_bytes(self) -> int:
        with self._lock:
            return self._serialized_bytes

    def _discard_locked(self, key: CommitCacheKey) -> _SizedEntry | None:
        value = self._entries.pop(key, None)
        if value is not None:
            self._serialized_bytes -= value[1]
        return value

    def discard(self, key: CommitCacheKey) -> None:
        with self._lock:
            discarded = self._discard_locked(key)
        # Drop decoded objects only after unlocking (custom payload cleanup
        # may execute Python code).
        del discarded

    def discard_store(self, store: KVStore) -> None:
        with self._lock:
            entries = tuple(self._entries.items())
            for key, (entry, _) in entries:
                if entry.store is store or key[0] == id(store):
                    self._discard_locked(key)

    def clear(self) -> None:
        with self._lock:
            discarded, self._entries = self._entries, OrderedDict()
            self._serialized_bytes = 0
        del discarded

    def admit(self, key: CommitCacheKey, entry: CommitCacheEntry, *,
              serialized_bytes: int, max_entries: int, max_bytes: int) -> None:
        # Keep retired payloads alive until the accounting lock is released.
        evicted: list[_SizedEntry] = []
        with self._lock:
            replaced = self._discard_locked(key)
            if serialized_bytes > max_bytes or max_entries < 1:
                return
            while self._entries and (
                len(self._entries) >= max_entries or self._serialized_bytes + serialized_bytes > max_bytes
            ):
                _, value = self._entries.popitem(last=False)
                self._serialized_bytes -= value[1]
                evicted.append(value)
            self._entries[key] = entry, serialized_bytes
            self._serialized_bytes += serialized_bytes
        del replaced
