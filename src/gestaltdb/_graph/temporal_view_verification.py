"""Bounded reuse of semantic validation during LMDB view-open prefix walks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING

from ..serializers import JSONSerializer
from ..versioning import TemporalCorruptionError
from .entities import GraphEntityDictSerializer
from .temporal_keys import temporal_commit_key, temporal_record_key, temporal_visible_key

if TYPE_CHECKING:
    from ..kvstores import KVStore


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


class ViewPrefixVerification:
    """Remember full decode validation, never visibility or decoded values.

    Each hit re-reads the marker, descriptor and every envelope in the new
    snapshot. Matching their authenticated bytes lets the view skip decoding
    history solely to assemble provenance. This is not an append-only trust
    assumption: a changed descriptor requires normal verification, even on a
    previously verified commit ID. Retained evidence is bounded per handle.
    """

    def __init__(self) -> None:
        self._commits: dict[int, _VerifiedCommit] = {}
        self._digest_bytes = 0
        self._lock = Lock()

    def clear(self) -> None:
        with self._lock:
            self._commits.clear()
            self._digest_bytes = 0

    def remember(
        self,
        commit_id: int,
        marker: bytes,
        digests: tuple[bytes, ...],
        *,
        has_supersession: bool = True,
    ) -> None:
        cost = (1 + len(digests)) * _DIGEST_SIZE
        with self._lock:
            previous = self._commits.get(commit_id)
            if previous is not None and previous.marker == marker:
                if previous.has_supersession and not has_supersession:
                    self._commits[commit_id] = _VerifiedCommit(
                        previous.marker, previous.records, False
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
                marker, b"".join(digests), has_supersession
            )
            self._digest_bytes = retained + cost

    def known_supersession(self, commit_id: int, marker: bytes) -> bool | None:
        """Return whether a previously decoded commit marker had supersession links."""
        with self._lock:
            proof = self._commits.get(commit_id)
        if proof is None or proof.marker != marker:
            return None
        return proof.has_supersession

    def recheck_with_supersession(
        self, store: KVStore, commit_id: int
    ) -> tuple[bytes, bool] | None:
        """Return ``(marker, has_supersession)`` or request ordinary validation."""
        with self._lock:
            proof = self._commits.get(commit_id)
        if proof is None or store.get_metadata(temporal_visible_key(commit_id)) != proof.marker:
            return None
        descriptor = store.get_metadata(temporal_commit_key(commit_id))
        if descriptor is None or hashlib.sha256(descriptor).digest() != proof.marker:
            raise TemporalCorruptionError("temporal commit marker does not match its descriptor")
        for ordinal, offset in enumerate(range(0, len(proof.records), _DIGEST_SIZE)):
            envelope = store.get_metadata(temporal_record_key(commit_id, ordinal))
            expected = proof.records[offset:offset + _DIGEST_SIZE]
            if envelope is None or hashlib.sha256(envelope).digest() != expected:
                raise TemporalCorruptionError("temporal commit record is missing or corrupt")
        return proof.marker, proof.has_supersession

    def recheck(self, store: KVStore, commit_id: int) -> bytes | None:
        """Return a verified visible marker or request ordinary validation."""
        result = self.recheck_with_supersession(store, commit_id)
        return None if result is None else result[0]
