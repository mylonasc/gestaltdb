"""Bounded targeted decoding and validated descriptor reuse for pinned snapshots.

This module implements issue #636 for immutable verifiable read snapshots
(``LMDBReadSnapshotStore`` and transactional ``PyRexReadSnapshotStore``) using
the stock JSON entity serializer. Untouched sibling ordinals in a commit
are byte-authenticated (marker, descriptor schema, and every envelope SHA-256
digest) once per commit per snapshot — either during ``open_temporal_view()``
prefix verification or on first targeted access in that snapshot — while only
the requested ordinal(s) are semantically decoded via ``decode_version()``.

Trust boundary:
- Full ``get_commit_cached()`` validates every sibling semantically on first
  decode.
- Snapshot targeted decode validates marker, descriptor schema, and SHA-256
  existence/integrity of all siblings once per snapshot, then semantically
  decodes and checks identity/time only for the requested ordinal(s).
- Metadata-only reads skip full-commit decoding only when prior full semantic
  validation of the exact commit marker proved the commit has no supersession
  links; commits with supersession links (or unknown supersession state on a
  cold handle) fall back to full supersession validation.
- Custom or monkeypatched serializers bypass this path entirely.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from sys import getsizeof
from threading import Lock
from typing import TYPE_CHECKING, cast

from ..temporal import (
    TemporalDate,
    TemporalDuration,
    TemporalInstant,
    TemporalLocalDateTime,
    TemporalLocalTime,
    TemporalTime,
)
from ..versioning import (
    TemporalCorruptionError,
    TemporalVersion,
    immutable_metadata,
    normalize_version_id,
)
from .entities import Edge, Node
from .temporal_keys import (
    decode_temporal_locator,
    temporal_commit_key,
    temporal_record_key,
    temporal_visible_key,
)

if TYPE_CHECKING:
    from ..kvstores import KVStore
    from .temporal_reads import TemporalReader
    from .temporal_view_verification import ViewPrefixVerification


_DIGEST_SIZE = 32
_MAX_DESCRIPTORS = 512
_MAX_DESCRIPTOR_BYTES = 16 * 1024 * 1024
_MAX_VERIFIED_COMMITS = 8192
_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class ParsedCommitDescriptor:
    """Validated commit descriptor with compact binary record digests."""

    commit_id: int
    system_time: TemporalInstant
    metadata: Mapping[str, object]
    version_ids: tuple[str, ...]
    record_digests: bytes
    descriptor_bytes: int

    def digest_at(self, ordinal: int) -> bytes:
        offset = ordinal * _DIGEST_SIZE
        return self.record_digests[offset:offset + _DIGEST_SIZE]


def parse_commit_descriptor(commit_id: int, descriptor_payload: bytes) -> ParsedCommitDescriptor:
    """Parse and validate a raw temporal commit descriptor payload."""
    try:
        descriptor = json.loads(descriptor_payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TemporalCorruptionError("invalid temporal commit descriptor") from exc
    if not isinstance(descriptor, dict):
        raise TemporalCorruptionError("temporal commit descriptor must be an object")
    if descriptor.get("format_version") != 1 or descriptor.get("commit_id") != commit_id:
        raise TemporalCorruptionError("invalid temporal commit descriptor")
    version_ids = descriptor.get("version_ids")
    record_digests = descriptor.get("record_digests")
    if (
        not isinstance(version_ids, list)
        or not isinstance(record_digests, list)
        or len(version_ids) != len(record_digests)
    ):
        raise TemporalCorruptionError("invalid temporal commit record catalog")
    if not version_ids:
        raise TemporalCorruptionError("temporal commit contains no versions")
    uuid_match = _CANONICAL_UUID_RE.match
    for value in version_ids:
        if not isinstance(value, str):
            raise TemporalCorruptionError("temporal commit contains an invalid version ID")
        if uuid_match(value) is None:
            try:
                normalized = normalize_version_id(value)
            except (TypeError, ValueError) as exc:
                raise TemporalCorruptionError("temporal commit contains an invalid version ID") from exc
            if normalized != value:
                raise TemporalCorruptionError("temporal commit contains a non-canonical version ID")
    if len(set(version_ids)) != len(version_ids):
        raise TemporalCorruptionError("temporal commit contains duplicate version IDs")
    hex_match = _SHA256_HEX_RE.match
    for digest in record_digests:
        if not isinstance(digest, str) or hex_match(digest) is None:
            raise TemporalCorruptionError("temporal commit contains an invalid record digest")
    try:
        system_time_us = descriptor["system_time_us"]
        descriptor_metadata = descriptor.get("metadata", {})
        if isinstance(system_time_us, bool) or not isinstance(system_time_us, int):
            raise TypeError
        if not isinstance(descriptor_metadata, dict):
            raise TypeError
        system_time = TemporalInstant(system_time_us)
        metadata = immutable_metadata(descriptor_metadata)
    except (KeyError, TypeError, ValueError) as exc:
        raise TemporalCorruptionError("invalid temporal commit metadata") from exc
    packed_digests = bytes.fromhex("".join(record_digests))
    return ParsedCommitDescriptor(
        commit_id=commit_id,
        system_time=system_time,
        metadata=metadata,
        version_ids=tuple(version_ids),
        record_digests=packed_digests,
        descriptor_bytes=len(descriptor_payload),
    )


def _estimate_descriptor_size(desc: ParsedCommitDescriptor) -> int:
    # Conservative retained-object size estimate (matches temporal_admission accounting).
    return (
        getsizeof(desc)
        + getsizeof(desc.version_ids)
        + sum(map(getsizeof, desc.version_ids))
        + getsizeof(desc.record_digests)
        + desc.descriptor_bytes
    )


class SnapshotDescriptorCache:
    """Scope-local bounded descriptor cache for one immutable read snapshot.

    Never shared across snapshots or live handles. Cleared on snapshot exit and
    on any authentication or backend error.
    """

    def __init__(self, store: KVStore) -> None:
        self.store = store
        self._descriptors: OrderedDict[int, tuple[ParsedCommitDescriptor, int]] = OrderedDict()
        self._verified: dict[int, tuple[bool | None, int | None]] = {}
        self.retained_bytes = 0
        self._lock = Lock()

    def clear(self) -> None:
        with self._lock:
            self._descriptors.clear()
            self._verified.clear()
            self.retained_bytes = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._descriptors)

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
                return
            if len(self._verified) < _MAX_VERIFIED_COMMITS:
                self._verified[commit_id] = (has_supersession, system_time_us)

    def is_verified(self, commit_id: int) -> bool:
        with self._lock:
            return commit_id in self._verified

    def has_supersession(self, commit_id: int) -> bool | None:
        with self._lock:
            entry = self._verified.get(commit_id)
            return None if entry is None else entry[0]

    def verified_system_time_us(self, commit_id: int) -> int | None:
        """Return ``system_time_us`` only if verified on ``self.store`` with no supersession."""
        with self._lock:
            entry = self._verified.get(commit_id)
        if entry is None:
            return None
        has_sup, system_time_us = entry
        if has_sup is False and system_time_us is not None:
            return system_time_us
        return None

    def _lookup_descriptor(self, commit_id: int) -> ParsedCommitDescriptor | None:
        with self._lock:
            entry = self._descriptors.get(commit_id)
            if entry is None:
                return None
            self._descriptors.move_to_end(commit_id)
            return entry[0]

    def _admit_descriptor(self, desc: ParsedCommitDescriptor) -> None:
        size = _estimate_descriptor_size(desc)
        with self._lock:
            old = self._descriptors.pop(desc.commit_id, None)
            if old is not None:
                self.retained_bytes -= old[1]
            if size > _MAX_DESCRIPTOR_BYTES or _MAX_DESCRIPTORS < 1:
                return
            while self._descriptors and (
                len(self._descriptors) >= _MAX_DESCRIPTORS
                or self.retained_bytes + size > _MAX_DESCRIPTOR_BYTES
            ):
                _, (_, evicted_size) = self._descriptors.popitem(last=False)
                self.retained_bytes -= evicted_size
            self._descriptors[desc.commit_id] = desc, size
            self.retained_bytes += size

    def load_descriptor_and_envelopes(
        self,
        store: KVStore,
        commit_id: int,
        *,
        ordinals: Sequence[int] = (),
        view_prefix_verification: ViewPrefixVerification | None = None,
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
            desc = parse_commit_descriptor(commit_id, descriptor_payload)
            if not already_verified:
                _verify_all_siblings(store, commit_id, desc, wanted, selected)
                known_sup = (
                    None
                    if view_prefix_verification is None
                    else view_prefix_verification.known_supersession(commit_id, marker)
                )
                self.mark_verified(
                    commit_id,
                    has_supersession=known_sup,
                    system_time_us=desc.system_time.epoch_microseconds,
                )
                already_verified = True
            self._admit_descriptor(desc)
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


_MISSING_FLAG = object()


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
    """Decode only the requested ordinals from a pinned snapshot commit."""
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
        cache.clear()
        raise


def resolve_snapshot_metadata(
    reader: TemporalReader,
    commit_id: int,
) -> Mapping[str, object] | None:
    """Resolve commit metadata on a pinned snapshot without unnecessary decoding."""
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
            loaded = cache.load_descriptor_and_envelopes(
                reader.store,
                commit_id,
                view_prefix_verification=reader.view_prefix_verification,
            )
            return None if loaded is None else loaded[0].metadata
    except BaseException:
        reader.commit_cache.clear()
        cache.clear()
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
        if versions is None:
            continue
        for locator, ordinal in items:
            resolved[locator] = versions[ordinal]
    return resolved


_IMMUTABLE_PROPERTY_TYPES: frozenset[type[object]] = frozenset((
    type(None),
    bool,
    int,
    float,
    str,
    bytes,
    TemporalInstant,
    TemporalDate,
    TemporalTime,
    TemporalLocalTime,
    TemporalLocalDateTime,
    TemporalDuration,
))


class _DeepCopyFallback(Exception):
    """Raised when a property graph exceeds fast-clone depth (e.g., cycles)."""


def _clone_property_value(value: object, depth: int = 0) -> object:
    value_type = type(value)
    if value_type in _IMMUTABLE_PROPERTY_TYPES:
        return value
    if depth >= 32:
        raise _DeepCopyFallback
    next_depth = depth + 1
    if value_type is list:
        return [_clone_property_value(item, next_depth) for item in cast(list[object], value)]
    if value_type is dict:
        return {
            key if type(key) is str else _clone_property_value(key, next_depth): _clone_property_value(
                val, next_depth
            )
            for key, val in cast(dict[object, object], value).items()
        }
    if value_type is tuple:
        return tuple(_clone_property_value(item, next_depth) for item in cast(tuple[object, ...], value))
    return copy.deepcopy(value)


def clone_node_payload(node: Node) -> Node:
    """Fast detached clone of a standard ``Node``, falling back to ``deepcopy``."""
    if type(node) is not Node or len(node.__dict__) != 3:
        return copy.deepcopy(node)
    try:
        cloned = Node.__new__(Node)
        cloned._id = node._id
        cloned.labels = node.labels
        cloned.properties = {
            key if type(key) is str else cast(str, _clone_property_value(key)): _clone_property_value(val)
            for key, val in node.properties.items()
        }
        return cloned
    except _DeepCopyFallback:
        return copy.deepcopy(node)


def clone_edge_payload(edge: Edge) -> Edge:
    """Fast detached clone of a standard ``Edge``, falling back to ``deepcopy``."""
    if type(edge) is not Edge or len(edge.__dict__) != 4:
        return copy.deepcopy(edge)
    try:
        cloned = Edge.__new__(Edge)
        cloned._id = edge._id
        src = edge.source
        cloned.source = (
            src
            if src is None or type(src) is str
            else (clone_node_payload(src) if type(src) is Node else copy.deepcopy(src))
        )
        tgt = edge.target
        cloned.target = (
            tgt
            if tgt is None or type(tgt) is str
            else (clone_node_payload(tgt) if type(tgt) is Node else copy.deepcopy(tgt))
        )
        cloned.properties = {
            key if type(key) is str else cast(str, _clone_property_value(key)): _clone_property_value(val)
            for key, val in edge.properties.items()
        }
        return cloned
    except _DeepCopyFallback:
        return copy.deepcopy(edge)
