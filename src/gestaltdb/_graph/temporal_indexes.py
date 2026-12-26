"""Temporal secondary-index state and entry builders (Phase 5 extraction).

Index generation naming, visibility checksums, freshness guards, and the
per-version exact/range entry encoding. ``GraphDB`` keeps thin wrappers;
the commit path and rebuild flows call them unchanged. The
``temporal_v1_*`` index family names and the index-state key live here;
nothing outside this package imports them.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Sequence, cast

if TYPE_CHECKING:
    from ..kvstores import KVStore
    from .temporal_reads import TemporalReader

from ..versioning import (
    ClaimVersion,
    EdgeVersion,
    NodeVersion,
    TemporalCorruptionError,
    TemporalVersion,
    canonical_json_bytes,
)
from . import index_maintenance as _index_maintenance
from .temporal_keys import temporal_instant_index_value, temporal_locator, temporal_visible_key
from .temporal_sequence import read_temporal_sequence
from .temporal_types import ExactEntry, IndexState, IndexWriter, RangeEntry
from ..epistemic import ClaimObjectKind, ClaimPolarity
from ..horizons import encode_horizon_value
from ..kvstores import LMDBReadSnapshotStore, PyRexReadSnapshotStore

INDEX_STATE_KEY = b"temporal:indexes:v1:state"
VERSION_INDEX = "temporal_v1_version"
LOGICAL_COMMIT_INDEX = "temporal_v1_logical_commit"
LOGICAL_VALID_INDEX = "temporal_v1_logical_valid"
VALID_END_INDEX = "temporal_v1_valid_end"
OPEN_END = b"g" * 16
SYSTEM_INDEX = "temporal_v1_system_commit"
HORIZON_INDEX = "temporal_v1_horizon"
EDGE_OUT_INDEX = "temporal_v1_edge_out"
EDGE_IN_INDEX = "temporal_v1_edge_in"
NODE_CATALOG_INDEX = "temporal_v1_node_catalog"
EDGE_OUT_CATALOG_INDEX = "temporal_v1_edge_out_catalog"
EDGE_IN_CATALOG_INDEX = "temporal_v1_edge_in_catalog"
CLAIM_CATALOG_INDEX = "temporal_v1_claim_catalog"
CLAIM_STATEMENT_INDEX = "temporal_v1_claim_statement"
CLAIM_DIMENSION_INDEX = "temporal_v1_claim_dimension"


@dataclass
class SnapshotIndexValidation:
    """At most one successful check, owned by a single backend snapshot scope."""

    store: LMDBReadSnapshotStore | PyRexReadSnapshotStore
    stamp: tuple[bytes, int | float, int, int, str] | None = None

    @classmethod
    def for_store(cls, store: KVStore) -> SnapshotIndexValidation | None:
        # An identity attribute alone does not establish that reads are pinned.
        if type(store) is LMDBReadSnapshotStore or type(store) is PyRexReadSnapshotStore:
            identity = store.snapshot_identity
            if identity.verifiable and identity.sequence is not None:
                return cls(store)
        return None


def load_index_state(store: KVStore, state_key: bytes) -> IndexState | None:
    """Load and validate the temporal index state record."""
    payload = store.get_metadata(state_key)
    if payload is None:
        return None
    try:
        value = json.loads(payload.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError
        if value.get("format_version") in {1, 2, 3, 4}:
            # Later temporal stages added catalogs and epistemic indexes.
            # Older derived indexes must be rebuilt before querying.
            return None
        if value.get("format_version") not in {5, 6}:
            raise ValueError
        indexed = value["indexed_through_commit"]
        generation = value["active_generation"]
        checksum = value["visibility_checksum"]
        if isinstance(indexed, bool) or not isinstance(indexed, int) or indexed < 0:
            raise ValueError
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            raise ValueError
        if (
            not isinstance(checksum, str)
            or len(checksum) != 64
            or any(character not in "0123456789abcdef" for character in checksum)
        ):
            raise ValueError
        return cast(IndexState, value)
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TemporalCorruptionError("invalid temporal index state") from exc


def index_state_horizon(store: KVStore, state_key: bytes) -> int | None:
    """Return the indexed-through commit, or ``None`` when indexes are absent."""
    state = load_index_state(store, state_key)
    return None if state is None else state["indexed_through_commit"]


def index_state_generation(store: KVStore, state_key: bytes) -> int:
    """Return the active index generation (1 when no state is published)."""
    state = load_index_state(store, state_key)
    return 1 if state is None else state["active_generation"]


def index_name(index: str, generation: int) -> str:
    """Return the generation-qualified physical index name."""
    if generation == 0:
        return index
    return f"{index}:g{generation:016x}"


def visibility_checksum(store: KVStore, through_commit: int, *,
                        pending_marker: tuple[int, bytes] | None = None) -> str:
    """Digest commit visibility markers over ``1..through_commit``."""
    markers = []
    for commit_id in range(1, through_commit + 1):
        marker = (
            pending_marker[1]
            if pending_marker is not None and pending_marker[0] == commit_id
            else store.get_metadata(temporal_visible_key(commit_id))
        )
        if marker is not None:
            markers.append(commit_id.to_bytes(8, "big") + marker)
    return hashlib.sha256(b"".join(markers)).hexdigest()


def persist_index_state(store: KVStore, state_key: bytes, commit_id: int,
                        generation: int, *, pending_marker: tuple[int, bytes] | None = None) -> None:
    """Publish the temporal index state record."""
    store.put_metadata(
        state_key,
        canonical_json_bytes({
            "format_version": 6,
            "active_generation": generation,
            "indexed_through_commit": commit_id,
            "visibility_checksum": visibility_checksum(
                store, commit_id, pending_marker=pending_marker
            ),
        }),
    )


def ensure_temporal_indexes(store: KVStore, state_key: bytes, stale_key: bytes,
                            horizon: int, *, require_horizons: bool = False,
                            snapshot_validation: SnapshotIndexValidation | None = None) -> None:
    """Fail closed when temporal indexes are stale or checksums diverge.

    Only a verifiable backend snapshot may reuse a successful prefix check:
    both the index publication and the marker bytes are pinned by its
    read-only transaction. A temporal horizon alone is not such a snapshot.
    """
    _index_maintenance.ensure_indexes_current(store, stale_key, "temporal")
    indexed = index_state_horizon(store, state_key)
    if horizon == 0 and indexed is None:
        return
    if indexed is None or indexed < horizon:
        raise RuntimeError("stale indexes require rebuild before query: temporal")
    state = cast(IndexState, load_index_state(store, state_key))
    if require_horizons and state["format_version"] < 6:
        raise RuntimeError("stale indexes require rebuild before query: temporal")
    expected = state["visibility_checksum"]
    stamp = None
    if snapshot_validation is not None and snapshot_validation.store is store:
        stamp = (state_key, state["format_version"], state["active_generation"], indexed, expected)
        if snapshot_validation.stamp == stamp:
            return
    if expected != visibility_checksum(store, indexed):
        raise TemporalCorruptionError("temporal index generation visibility checksum mismatch")
    if stamp is not None and snapshot_validation is not None:
        snapshot_validation.stamp = stamp


def has_visible_temporal_history(store: KVStore, sequence_key: bytes,
                                 store_path: Path | None, sequence_filename: str) -> bool:
    """Return whether any visible commit marker exists."""
    last_commit_id, _ = read_temporal_sequence(store, sequence_key, store_path, sequence_filename)
    return any(
        store.get_metadata(temporal_visible_key(commit_id)) is not None
        for commit_id in range(1, last_commit_id + 1)
    )


def temporal_index_entries(version: TemporalVersion, *, generation: int) -> tuple[list[ExactEntry], list[RangeEntry]]:
    """Encode the exact and range index entries for one version record."""
    if isinstance(version, NodeVersion):
        kind = b"n"
    elif isinstance(version, EdgeVersion):
        kind = b"e"
    else:
        kind = b"c"
    locator = temporal_locator(version.commit_id, version.commit_ordinal)
    exact: list[ExactEntry] = [(VERSION_INDEX, [version.version_id.encode("ascii")], locator)]
    ranges: list[RangeEntry] = [
        (LOGICAL_COMMIT_INDEX, [kind, version.logical_id.encode("utf-8")], locator, locator),
        (
            LOGICAL_VALID_INDEX,
            [kind, version.logical_id.encode("utf-8")],
            temporal_instant_index_value(version.valid.start),
            locator,
        ),
    ]
    if isinstance(version, NodeVersion):
        ranges.append(
            (
                NODE_CATALOG_INDEX,
                [b"nodes"],
                temporal_instant_index_value(version.valid.start),
                locator,
            )
        )
    if isinstance(version, EdgeVersion) and version.edge is not None:
        ranges.extend([
            (
                EDGE_OUT_CATALOG_INDEX,
                [str(version.edge.source).encode("utf-8")],
                temporal_instant_index_value(version.valid.start),
                locator,
            ),
            (
                EDGE_IN_CATALOG_INDEX,
                [str(version.edge.target).encode("utf-8")],
                temporal_instant_index_value(version.valid.start),
                locator,
            ),
        ])
        edge_type = version.edge.properties.get("type")
        if edge_type is not None:
            ranges.extend([
                (
                    EDGE_OUT_INDEX,
                    [str(version.edge.source).encode("utf-8"), str(edge_type).encode("utf-8")],
                    temporal_instant_index_value(version.valid.start),
                    locator,
                ),
                (
                    EDGE_IN_INDEX,
                    [str(version.edge.target).encode("utf-8"), str(edge_type).encode("utf-8")],
                    temporal_instant_index_value(version.valid.start),
                    locator,
                ),
            ])
    if isinstance(version, ClaimVersion) and version.claim is not None:
        claim = version.claim
        start = temporal_instant_index_value(version.valid.start)
        ranges.extend([
            (CLAIM_CATALOG_INDEX, [b"claims"], start, locator),
            (
                CLAIM_STATEMENT_INDEX,
                [claim.statement_id.encode("ascii")],
                start,
                locator,
            ),
        ])
        dimensions = {
            "subject": claim.subject,
            "predicate": claim.predicate,
            "agent": claim.agent,
            "source": claim.source,
            "world": claim.world,
            "polarity": cast(ClaimPolarity, claim.polarity).value,
            "object_kind": cast(ClaimObjectKind, claim.object_kind).value,
        }
        for name, value in dimensions.items():
            ranges.append((
                CLAIM_DIMENSION_INDEX,
                [name.encode("ascii"), canonical_json_bytes(value)],
                start,
                locator,
            ))
    interval_ranges = ranges[1:]
    valid_end = (
        OPEN_END
        if version.valid.end is None
        else temporal_instant_index_value(version.valid.end)
    )
    ranges.extend(
        (
            VALID_END_INDEX,
            [family.encode("ascii"), *parts],
            valid_end,
            value,
        )
        for family, parts, _, value in interval_ranges
    )
    for axis, horizon_value in version.horizons.items():
        ranges.append((
            HORIZON_INDEX,
            [axis.encode("utf-8")],
            encode_horizon_value(horizon_value),
            locator,
        ))
    exact = [
        (index_name(name, generation), parts, value)
        for name, parts, value in exact
    ]
    ranges = [
        (index_name(name, generation), parts, range_value, value)
        for name, parts, range_value, value in ranges
    ]
    return exact, ranges


def write_temporal_indexes(store: KVStore, versions: Sequence[TemporalVersion], commit_id: int, *, generation: int) -> dict[str, int]:
    """Write temporal exact/range index entries for committed versions."""
    exact_entries = []
    range_entries = []
    for version in versions:
        exact, ranges = temporal_index_entries(version, generation=generation)
        exact_entries.extend(exact)
        range_entries.extend(ranges)
    if exact_entries:
        store.put_index_entries_bulk(exact_entries)
    if range_entries:
        store.put_range_index_entries_bulk(range_entries)
    commit = versions[0] if versions else None
    if commit is not None:
        store.put_range_index_entry(
            index_name(SYSTEM_INDEX, generation),
            [b"commit"],
            temporal_instant_index_value(commit.system_time),
            f"{commit_id:016x}".encode("ascii"),
        )
    return {"temporal_exact": len(exact_entries), "temporal_range": len(range_entries) + (1 if commit else 0)}


def rebuild_temporal_indexes(store: KVStore, reader: "TemporalReader", state_key: bytes, stale_key: bytes, *,
                             write_indexes_fn: IndexWriter, through_commit: int | None = None) -> dict[str, int]:
    """Rebuild all derived temporal indexes from visible canonical history.

    The writer guard stays on the caller. A fresh index generation is
    published; the previous generation is removed once the new state covers
    the latest horizon. ``write_indexes_fn`` is the facade's bound index
    writer: fault-injection tests replace it to simulate interrupted
    rebuilds, so this path must route through it rather than calling the
    module implementation directly.
    """
    prior_state = load_index_state(store, state_key)
    prior_generation = 0 if prior_state is None else prior_state["active_generation"]
    generation = max(1, prior_generation + 1)
    if prior_state is None:
        _index_maintenance.mark_indexes_stale(store, stale_key, "temporal")
    latest_horizon = reader.system_horizon()
    horizon = reader.system_horizon(through_commit=through_commit)
    counts = {"temporal_exact": 0, "temporal_range": 0}
    for commit in reader.iter_commits(through_commit=horizon):
        written = write_indexes_fn(commit.versions, commit.commit_id,
                                   generation=generation)
        counts["temporal_exact"] += written["temporal_exact"]
        counts["temporal_range"] += written["temporal_range"]
    persist_index_state(store, state_key, horizon, generation)
    if horizon >= latest_horizon:
        _index_maintenance.clear_stale_indexes(store, stale_key, "temporal")
    if prior_generation != generation:
        delete_temporal_index_generation(store, reader, prior_generation, latest_horizon)
    return counts


def delete_temporal_index_generation(store: KVStore, reader: "TemporalReader", generation: int,
                                     through_commit: int) -> None:
    """Delete one superseded temporal index generation."""
    for commit in reader.iter_commits(through_commit=through_commit):
        for version in commit.versions:
            exact_entries, range_entries = temporal_index_entries(
                version, generation=generation
            )
            for name, parts, value in exact_entries:
                store.delete_index_entry(name, parts, value)
            for name, parts, range_value, value in range_entries:
                store.delete_range_index_entry(name, parts, range_value, value)
        store.delete_range_index_entry(
            index_name(SYSTEM_INDEX, generation),
            [b"commit"],
            temporal_instant_index_value(commit.system_time),
            f"{commit.commit_id:016x}".encode("ascii"),
        )
