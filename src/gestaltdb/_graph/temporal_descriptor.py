"""Commit descriptor parsing, staged MVCC records, and fast entity payload clones."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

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
    TemporalVersionError,
    freeze_parsed_json_mapping,
    normalize_version_id,
    reject_json_constant,
)
from .entities import Edge, Node


_DIGEST_SIZE = 32
_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class ParsedCommitDescriptor:
    """Validated commit descriptor with compact binary record digests."""

    commit_id: int
    system_time: TemporalInstant
    metadata: Mapping[str, object] | None
    version_ids: tuple[str, ...]
    record_digests: bytes
    descriptor_bytes: int

    def digest_at(self, ordinal: int) -> bytes:
        offset = ordinal * _DIGEST_SIZE
        return self.record_digests[offset:offset + _DIGEST_SIZE]

    def compact(self) -> ParsedCommitDescriptor:
        if self.metadata is None:
            return self
        return ParsedCommitDescriptor(
            commit_id=self.commit_id,
            system_time=self.system_time,
            metadata=None,
            version_ids=self.version_ids,
            record_digests=self.record_digests,
            descriptor_bytes=self.descriptor_bytes,
        )


@dataclass(frozen=True, slots=True)
class StagedVerifiedCommit:
    """Authenticated commit state staged inside an authorized write transaction."""

    commit_id: int
    marker: bytes
    envelope_digests: tuple[bytes, ...]
    has_supersession: bool
    system_time_us: int
    descriptor: ParsedCommitDescriptor
    metadata: Mapping[str, object]
    descriptor_bytes: int


def parse_commit_descriptor(
    commit_id: int,
    descriptor_payload: bytes,
    *,
    include_metadata: bool = True,
) -> ParsedCommitDescriptor:
    """Parse and validate a raw temporal commit descriptor payload."""
    try:
        descriptor = json.loads(
            descriptor_payload.decode("utf-8"),
            parse_constant=reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, TemporalVersionError) as exc:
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
        metadata = (
            freeze_parsed_json_mapping(descriptor_metadata)
            if include_metadata
            else None
        )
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


def parse_commit_metadata_only(
    commit_id: int, descriptor_payload: bytes
) -> Mapping[str, object]:
    """Parse and freeze only commit metadata from an authenticated descriptor."""
    try:
        descriptor = json.loads(
            descriptor_payload.decode("utf-8"),
            parse_constant=reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, TemporalVersionError) as exc:
        raise TemporalCorruptionError("invalid temporal commit descriptor") from exc
    if not isinstance(descriptor, dict):
        raise TemporalCorruptionError("temporal commit descriptor must be an object")
    if descriptor.get("format_version") != 1 or descriptor.get("commit_id") != commit_id:
        raise TemporalCorruptionError("invalid temporal commit descriptor")
    descriptor_metadata = descriptor.get("metadata", {})
    if not isinstance(descriptor_metadata, dict):
        raise TemporalCorruptionError("invalid temporal commit metadata")
    return freeze_parsed_json_mapping(descriptor_metadata)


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
