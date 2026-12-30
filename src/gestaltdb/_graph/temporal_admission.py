"""Opt-in reuse of validated version catalogs in LMDB strict-miss scans."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from sys import getsizeof
from threading import Lock
from typing import TYPE_CHECKING, Mapping

from ..serializers import JSONSerializer
from ..versioning import TemporalCorruptionError, immutable_metadata
from .entities import GraphEntityDictSerializer
from .temporal_keys import temporal_commit_key, temporal_record_key, temporal_visible_key

if TYPE_CHECKING:
    from ..kvstores import KVStore


EXPERIMENT_ENV = "GESTALTDB_EXPERIMENTAL_TEMPORAL_CATALOG"
_MAX_COMMITS = 4096
_MAX_BYTES = 8 * 1024 * 1024
_MAX_SELECTED_BYTES = 4 * 1024 * 1024
_DIGEST_SIZE = 32
_ENTITY_DECODE = GraphEntityDictSerializer.deserialize
_JSON_DECODE = JSONSerializer.deserialize
_ENTITY_DECODERS = GraphEntityDictSerializer._ent_type_decoder.copy()


def uses_stock_json(decoder: GraphEntityDictSerializer) -> bool:
    codec = decoder.serializer
    return (
        type(decoder) is GraphEntityDictSerializer
        and type(codec) is JSONSerializer
        and getattr(decoder.deserialize, "__func__", None) is _ENTITY_DECODE
        and getattr(codec.deserialize, "__func__", None) is _JSON_DECODE
        and decoder._ent_type_decoder == _ENTITY_DECODERS
    )


@dataclass(frozen=True, slots=True)
class _Catalog:
    marker: bytes
    record_digests: bytes
    version_ids: frozenset[str]
    has_supersession: bool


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
                 has_supersession: bool) -> None:
        catalog = _Catalog(marker, b"".join(digests), ids, has_supersession)
        # Account for retained objects, not mapping/allocator overhead or RSS.
        size = sum(map(getsizeof, (commit_id, (catalog, 0), 0, catalog, marker, catalog.record_digests, ids)))
        size += sum(map(getsizeof, ids))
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

    def recheck(self, store: KVStore, commit_id: int) -> frozenset[str] | None:
        validated = self._recheck(store, commit_id)
        return None if validated is None else validated[0].version_ids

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
