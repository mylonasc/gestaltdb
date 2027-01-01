"""Point-in-time and claim selection over committed history (Phase 5 extraction).

These queries read through an explicit ``TemporalReader`` bound to one
store scope: validity-interval locators, entity-as-of resolution, claim
selection with grouped commit validation, and version-history iteration.
The grouped-read tripwire and hydration hooks stay explicit parameters so
facade-level instrumentation keeps working.
"""

from __future__ import annotations

import builtins
from typing import Iterable, Iterator, Literal, cast, overload

from ..epistemic import Claim, ClaimObjectKind, ClaimPolarity, ClaimStatus, claim_statement_id
from ..horizons import EMPTY_HORIZON_POLICY, HorizonInput, HorizonPolicy, resolve_horizon_policy
from ..temporal import TemporalInstant
from ..versioning import (
    ClaimVersion,
    EdgeVersion,
    NodeVersion,
    TemporalCommit,
    TemporalVersion,
    TemporalCorruptionError,
    VersionOperation,
    canonical_json_bytes,
    normalize_logical_id,
    normalize_temporal_instant,
)
from . import temporal_indexes as _temporal_indexes
from .temporal_keys import (
    decode_temporal_locator,
    temporal_instant_index_value,
    temporal_locator,
    temporal_visible_key,
)
from .temporal_reads import TemporalReader
from .entities import Edge
from .temporal_types import Hydrator, LiveStore, PointInput, VersionT


#: Sentinel for "argument not provided", distinct from ``None``.
_UNSET = object()


def _horizon_allowed_locators(reader: TemporalReader, policy: HorizonPolicy) -> set[bytes] | None:
    """Return indexed locators matching all bounded axes when ``missing='exclude'``."""
    if not policy.bounds or policy.missing != "exclude":
        return None
    generation = _temporal_indexes.index_state_generation(reader.store, reader.state_key)
    horizon_index = _temporal_indexes.index_name(_temporal_indexes.HORIZON_INDEX, generation)
    allowed: set[bytes] | None = None
    for axis, bound in policy.bounds:
        start_b, end_b, inc_start, inc_end = bound.scan_range()
        axis_locators = set(reader.store.iter_range_index(
            horizon_index,
            [axis.encode("utf-8")],
            start_b,
            end_b,
            inc_start,
            inc_end,
        ))
        if allowed is None:
            allowed = axis_locators
        else:
            allowed.intersection_update(axis_locators)
        if not allowed:
            return set()
    return allowed


def interval_locators(
    reader: TemporalReader,
    index_name: str,
    parts: list[bytes],
    instant: TemporalInstant,
    *,
    allowed_locators: set[bytes] | None = None,
) -> tuple[bytes, ...]:
    """Return index locators started but not yet ended at an instant."""
    if allowed_locators is not None and not allowed_locators:
        return ()
    generation = _temporal_indexes.index_state_generation(reader.store, reader.state_key)
    encoded = temporal_instant_index_value(instant)
    started = set(reader.store.iter_range_index(
        _temporal_indexes.index_name(index_name, generation),
        parts,
        None,
        encoded,
        True,
        True,
    ))
    if not started:
        return ()
    if allowed_locators is not None:
        started.intersection_update(allowed_locators)
        if not started:
            return ()
    unexpired = set(reader.store.iter_range_index(
        _temporal_indexes.index_name(_temporal_indexes.VALID_END_INDEX, generation),
        [index_name.encode("ascii"), *parts],
        encoded,
        None,
        False,
        True,
    ))
    return tuple(sorted(started.intersection(unexpired)))

@overload
def entity_as_of(reader: TemporalReader, kind: Literal["node"], logical_id: str, *, valid_time: PointInput, system_time: PointInput | None = None, through_commit: int | None = None, hydrate: Hydrator | None = None, horizon_policy: HorizonPolicy | None = None, knowledge_horizon: HorizonInput | None = None, _allowed_locators: set[bytes] | None = None) -> NodeVersion | None: ...
@overload
def entity_as_of(reader: TemporalReader, kind: Literal["edge"], logical_id: str, *, valid_time: PointInput, system_time: PointInput | None = None, through_commit: int | None = None, hydrate: Hydrator | None = None, horizon_policy: HorizonPolicy | None = None, knowledge_horizon: HorizonInput | None = None, _allowed_locators: set[bytes] | None = None) -> EdgeVersion | None: ...
@overload
def entity_as_of(reader: TemporalReader, kind: Literal["claim"], logical_id: str, *, valid_time: PointInput, system_time: PointInput | None = None, through_commit: int | None = None, hydrate: Hydrator | None = None, horizon_policy: HorizonPolicy | None = None, knowledge_horizon: HorizonInput | None = None, _allowed_locators: set[bytes] | None = None) -> ClaimVersion | None: ...
@overload
def entity_as_of(reader: TemporalReader, kind: str, logical_id: str, *, valid_time: PointInput, system_time: PointInput | None = None, through_commit: int | None = None, hydrate: Hydrator | None = None, horizon_policy: HorizonPolicy | None = None, knowledge_horizon: HorizonInput | None = None, _allowed_locators: set[bytes] | None = None) -> TemporalVersion | None: ...
def entity_as_of(reader: TemporalReader, kind: str, logical_id: str, *, valid_time: PointInput, system_time: PointInput | None = None,
                 through_commit: int | None = None, hydrate: Hydrator | None = None,
                 horizon_policy: HorizonPolicy | None = None, knowledge_horizon: HorizonInput | None = None,
                 _allowed_locators: set[bytes] | None = None) -> TemporalVersion | None:
    """Resolve one logical node/edge/claim version at a valid time.

    ``hydrate`` decodes one locator; callers pass the facade hook so
    instrumentation of version hydration keeps working.
    """
    hydrate = hydrate or reader.get_version_at
    logical_id = normalize_logical_id(logical_id)
    instant = normalize_temporal_instant(valid_time)
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    horizon = reader.system_horizon(system_time=system_time, through_commit=through_commit)
    reader.ensure_indexes(horizon, require_horizons=bool(policy.bounds))
    allowed = _horizon_allowed_locators(reader, policy) if _allowed_locators is None else _allowed_locators
    kind_bytes = {"node": b"n", "edge": b"e", "claim": b"c"}[kind]
    locators = interval_locators(reader,
        _temporal_indexes.LOGICAL_VALID_INDEX,
        [kind_bytes, logical_id.encode("utf-8")],
        instant,
        allowed_locators=allowed,
    )
    winner: TemporalVersion | None = None
    winner_key: tuple[object, ...] | None = None
    for locator in locators:
        version = hydrate(locator)
        if (
            version is not None
            and version.commit_id <= horizon
            and version.valid.contains(instant)
            and policy.matches(version.horizons)
        ):
            candidate_key = policy.winner_key(
                version.horizons, version.commit_id, version.commit_ordinal
            )
            if winner_key is None or candidate_key > winner_key:
                winner = version
                winner_key = candidate_key
    if winner is None or winner.operation is VersionOperation.RETRACT:
        return None
    return winner

def iter_nodes_as_of(reader: TemporalReader, *, valid_time: PointInput, system_time: PointInput | None = None, through_commit: int | None = None,
                       hydrate: Hydrator | None = None, horizon_policy: HorizonPolicy | None = None,
                       knowledge_horizon: HorizonInput | None = None) -> Iterator[NodeVersion]:
    """Iterate node versions visible at one valid and system-time point."""
    hydrate = hydrate or reader.get_version_at
    instant = normalize_temporal_instant(valid_time)
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    horizon = reader.system_horizon(system_time=system_time, through_commit=through_commit)
    reader.ensure_indexes(horizon, require_horizons=bool(policy.bounds))
    allowed = _horizon_allowed_locators(reader, policy)
    logical_ids = set()
    for locator in interval_locators(reader,
        _temporal_indexes.NODE_CATALOG_INDEX, [b"nodes"], instant,
        allowed_locators=allowed,
    ):
        candidate = hydrate(locator)
        if (
            isinstance(candidate, NodeVersion)
            and candidate.commit_id <= horizon
            and policy.matches(candidate.horizons)
        ):
            logical_ids.add(candidate.logical_id)
    for logical_id in sorted(logical_ids):
        version = entity_as_of(reader,
            "node", logical_id, valid_time=instant, through_commit=horizon,
            hydrate=hydrate, horizon_policy=policy, _allowed_locators=allowed,
        )
        if version is not None:
            yield version

def iter_edges_as_of(reader: TemporalReader, *, edge_type: str | None = None, direction: str = "out", source: str | None = None,
                     target: str | None = None, valid_time: PointInput, system_time: PointInput | None = None,
                     through_commit: int | None = None, hydrate: Hydrator | None = None,
                     horizon_policy: HorizonPolicy | None = None,
                     knowledge_horizon: HorizonInput | None = None) -> Iterator[EdgeVersion]:
    """Iterate endpoint edges visible at valid time and a system horizon."""
    hydrate = hydrate or reader.get_version_at
    if direction not in {"out", "in"}:
        raise ValueError("direction must be 'out' or 'in'")
    if direction == "out" and (source is None or target is not None):
        raise ValueError("outgoing traversal requires source and rejects target")
    if direction == "in" and (target is None or source is not None):
        raise ValueError("incoming traversal requires target and rejects source")
    if edge_type is not None and (not isinstance(edge_type, str) or not edge_type):
        raise ValueError("edge_type must be a non-empty string or None")
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    horizon = reader.system_horizon(system_time=system_time, through_commit=through_commit)
    reader.ensure_indexes(horizon, require_horizons=bool(policy.bounds))
    allowed = _horizon_allowed_locators(reader, policy)
    node_id = source if direction == "out" else target
    if edge_type is None:
        index_name = (
            _temporal_indexes.EDGE_OUT_CATALOG_INDEX
            if direction == "out"
            else _temporal_indexes.EDGE_IN_CATALOG_INDEX
        )
        parts = [str(node_id).encode("utf-8")]
    else:
        index_name = _temporal_indexes.EDGE_OUT_INDEX if direction == "out" else _temporal_indexes.EDGE_IN_INDEX
        parts = [str(node_id).encode("utf-8"), edge_type.encode("utf-8")]
    instant = normalize_temporal_instant(valid_time)
    locators = interval_locators(reader, index_name, parts, instant, allowed_locators=allowed)
    logical_ids = set()
    for locator in locators:
        candidate = hydrate(locator)
        if (
            candidate is not None
            and candidate.commit_id <= horizon
            and policy.matches(candidate.horizons)
        ):
            logical_ids.add(candidate.logical_id)
    for logical_id in sorted(logical_ids):
        version = entity_as_of(reader,
            "edge", logical_id, valid_time=valid_time, through_commit=horizon,
            hydrate=hydrate, horizon_policy=policy, _allowed_locators=allowed,
        )
        if version is None or (
            edge_type is not None and cast(Edge, version.edge).properties.get("type") != edge_type
        ):
            continue
        if direction == "out" and str(cast(Edge, version.edge).source) != str(source):
            continue
        if direction == "in" and str(cast(Edge, version.edge).target) != str(target):
            continue
        yield version

def iter_claims_as_of(
    reader: TemporalReader,
    *,
    valid_time: PointInput,
    statement_id: str | None = None,
    subject: str | None = None,
    predicate: str | None = None,
    object: object = _UNSET,
    object_kind: ClaimObjectKind | str | None = None,
    agent: str | None = None,
    source: object = _UNSET,
    world: str | None = None,
    polarity: ClaimPolarity | str | None = None,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
    live_store: LiveStore | None = None,
) -> Iterator[ClaimVersion]:
    """Iterate visible claims matching indexed epistemic dimensions.

    Locator reads are grouped by commit, with full commit validation per
    group rather than per row. Winners are buffered at one logical horizon.
    Live-store commit integrity is checked again on successful exhaustion;
    partially consumed iterators are not completed authenticated reads.

    ``live_store`` reports the handle's current store for the rebinding
    tripwire; reads always use the store captured when iteration began.
    """
    read_store = reader.store
    live = live_store or (lambda: reader.store)
    instant = normalize_temporal_instant(valid_time)
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    horizon = reader.system_horizon(
        system_time=system_time, through_commit=through_commit
    )
    reader.ensure_indexes(horizon, require_horizons=bool(policy.bounds))
    allowed = _horizon_allowed_locators(reader, policy)
    if statement_id is not None:
        digest = statement_id.removeprefix("statement:") if isinstance(statement_id, str) else ""
        if (
            not isinstance(statement_id, str)
            or not statement_id.startswith("statement:")
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise ValueError("statement_id must be a deterministic statement ID")
    effective_object_kind = (
        ClaimObjectKind.ENTITY if object_kind is None and object is not _UNSET else object_kind
    )
    if object is not _UNSET and statement_id is None and subject is not None and predicate is not None:
        statement_id = claim_statement_id(
            subject, predicate, object, object_kind=cast(ClaimObjectKind | str, effective_object_kind)
        )
    dimension_filters: dict[str, builtins.object] = {
        "subject": subject,
        "predicate": predicate,
        "agent": agent,
        "world": world,
        "polarity": None if polarity is None else ClaimPolarity(polarity).value,
        "object_kind": (
            None
            if effective_object_kind is None
            else ClaimObjectKind(effective_object_kind).value
        ),
    }
    if source is not _UNSET:
        dimension_filters["source"] = source
    indexed_filter = next(
        ((name, value) for name, value in dimension_filters.items() if value is not None),
        None,
    )
    if statement_id is not None:
        index_name = _temporal_indexes.CLAIM_STATEMENT_INDEX
        parts = [statement_id.encode("ascii")]
    elif indexed_filter is not None:
        name, value = indexed_filter
        index_name = _temporal_indexes.CLAIM_DIMENSION_INDEX
        parts = [name.encode("ascii"), canonical_json_bytes(value)]
    else:
        index_name = _temporal_indexes.CLAIM_CATALOG_INDEX
        parts = [b"claims"]
    # This is an operation-local bulk-read protocol, not admission of live
    # cache entries as immutable. Every group still takes the existing full
    # descriptor/marker/envelope validation path. Retain only marker identity
    # and selected winners, not an unbounded second cache of whole commits.
    admitted_markers: dict[int, bytes | None] = {}

    def admit_commit(commit_id: int) -> TemporalCommit | None:
        if live() is not read_store:
            raise TemporalCorruptionError("claim read store changed during iteration")
        marker = read_store.get_metadata(temporal_visible_key(commit_id))
        if commit_id in admitted_markers and admitted_markers[commit_id] != marker:
            raise TemporalCorruptionError("claim read commit changed during iteration")
        commit = reader.get_commit_cached(commit_id, _validate_supersession=False)
        if marker != read_store.get_metadata(temporal_visible_key(commit_id)):
            raise TemporalCorruptionError("claim read commit changed during validation")
        admitted_markers[commit_id] = marker
        return commit

    def read_locators(locators: Iterable[bytes]) -> Iterator[TemporalVersion]:
        groups: dict[int, set[int]] = {}
        for locator in locators:
            commit_id, ordinal = decode_temporal_locator(locator)
            if commit_id <= horizon:
                groups.setdefault(commit_id, set()).add(ordinal)
        for commit_id, ordinals in sorted(groups.items()):
            commit = admit_commit(commit_id)
            if commit is None:
                continue
            for ordinal in sorted(ordinals):
                if ordinal >= len(commit.versions):
                    raise TemporalCorruptionError("temporal index locator ordinal is out of range")
                yield commit.versions[ordinal]

    if horizon:
        admit_commit(horizon)
    logical_ids = set()
    for candidate in read_locators(interval_locators(
        reader, index_name, parts, instant, allowed_locators=allowed
    )):
        if (
            isinstance(candidate, ClaimVersion)
            and candidate.commit_id <= horizon
            and policy.matches(candidate.horizons)
        ):
            logical_ids.add(candidate.logical_id)

    # Resolve every candidate identity against its complete logical history,
    # not just the originally selected dimension: a later correction or
    # retraction must still win. Do not repeatedly recompute/validate the
    # latest system horizon for each logical ID.
    def logical_locators() -> Iterator[bytes]:
        for claim_id in sorted(logical_ids):
            yield from interval_locators(
                reader,
                _temporal_indexes.LOGICAL_VALID_INDEX,
                [b"c", claim_id.encode("utf-8")],
                instant,
                allowed_locators=allowed,
            )

    winners: dict[str, tuple[tuple[builtins.object, ...], ClaimVersion]] = {}
    for candidate_version in read_locators(logical_locators()):
        if (
            isinstance(candidate_version, ClaimVersion)
            and candidate_version.logical_id in logical_ids
            and candidate_version.commit_id <= horizon
            and candidate_version.valid.contains(instant)
            and policy.matches(candidate_version.horizons)
        ):
            candidate_key = policy.winner_key(
                candidate_version.horizons,
                candidate_version.commit_id,
                candidate_version.commit_ordinal,
            )
            previous = winners.get(candidate_version.logical_id)
            if previous is None or candidate_key > previous[0]:
                winners[candidate_version.logical_id] = (candidate_key, candidate_version)
    for claim_id in sorted(logical_ids):
        entry = winners.get(claim_id)
        version = None if entry is None else entry[1]
        if version is None or version.operation is VersionOperation.RETRACT or version.claim is None:
            continue
        claim = version.claim
        if statement_id is not None and claim.statement_id != statement_id:
            continue
        if any(
            value is not None and getattr(claim, name) != value
            for name, value in dimension_filters.items()
        ):
            continue
        if source is not _UNSET and claim.source != source:
            continue
        if object is not _UNSET and claim.object != Claim(
            subject=claim.subject,
            predicate=claim.predicate,
            object=object,
            object_kind=cast(ClaimObjectKind | str, effective_object_kind),
            polarity=claim.polarity,
            agent=claim.agent,
            source=claim.source,
            world=claim.world,
        ).object:
            continue
        yield version

    # No successful complete pass may hide damage/rewrite/removal of an
    # already touched commit, including an unrelated row in that commit.
    # Appends beyond the captured horizon do not change these markers.
    for commit_id in admitted_markers:
        admit_commit(commit_id)

def claim_status(
    reader: TemporalReader,
    subject: str,
    predicate: str,
    object: object,
    *,
    valid_time: PointInput,
    object_kind: ClaimObjectKind | str = ClaimObjectKind.ENTITY,
    agent: str | None = None,
    source: object = _UNSET,
    world: str | None = None,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> ClaimStatus:
    """Return supported/refuted/both/unknown under open-world semantics."""
    polarities = {
        cast(Claim, version.claim).polarity
        for version in iter_claims_as_of(reader,
            valid_time=valid_time,
            statement_id=claim_statement_id(
                subject, predicate, object, object_kind=object_kind
            ),
            agent=agent,
            source=source,
            world=world,
            system_time=system_time,
            through_commit=through_commit,
            horizon_policy=horizon_policy,
            knowledge_horizon=knowledge_horizon,
        )
    }
    if polarities == {ClaimPolarity.POSITIVE, ClaimPolarity.NEGATIVE}:
        return ClaimStatus.BOTH
    if ClaimPolarity.POSITIVE in polarities:
        return ClaimStatus.SUPPORTED
    if ClaimPolarity.NEGATIVE in polarities:
        return ClaimStatus.REFUTED
    return ClaimStatus.UNKNOWN



# -- version history iteration ------------------------------------------

def _iter_versions_by_logical_id(
    reader: TemporalReader,
    kind: type[VersionT],
    kind_byte: bytes,
    logical_id: str,
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    policy: HorizonPolicy = EMPTY_HORIZON_POLICY,
) -> Iterator[VersionT]:
    logical_id = normalize_logical_id(logical_id)
    horizon = reader.system_horizon(system_time=system_time, through_commit=through_commit)
    reader.ensure_indexes(horizon, require_horizons=bool(policy.bounds))
    allowed = _horizon_allowed_locators(reader, policy)
    if allowed is not None and not allowed:
        return
    end = temporal_locator(horizon, (1 << 32) - 1)
    for locator in reader.store.iter_range_index(
        _temporal_indexes.index_name(
            _temporal_indexes.LOGICAL_COMMIT_INDEX,
            _temporal_indexes.index_state_generation(reader.store, reader.state_key),
        ),
        [kind_byte, logical_id.encode("utf-8")],
        None,
        end,
        True,
        True,
    ):
        if allowed is not None and locator not in allowed:
            continue
        version = reader.get_version_at(locator)
        if isinstance(version, kind) and policy.matches(version.horizons):
            yield version


def _iter_all_versions(
    reader: TemporalReader,
    kind: type[VersionT],
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    policy: HorizonPolicy = EMPTY_HORIZON_POLICY,
) -> Iterator[VersionT]:
    horizon = reader.system_horizon(system_time=system_time, through_commit=through_commit)
    if policy.bounds and policy.missing == "exclude":
        reader.ensure_indexes(horizon, require_horizons=True)
        allowed = _horizon_allowed_locators(reader, policy)
        if not allowed:
            return
        groups: dict[int, set[int]] = {}
        for locator in allowed:
            commit_id, ordinal = decode_temporal_locator(locator)
            if commit_id <= horizon:
                groups.setdefault(commit_id, set()).add(ordinal)
        for commit_id, ordinals in sorted(groups.items()):
            commit = reader.get_commit(commit_id)
            if commit is None:
                continue
            for ordinal in sorted(ordinals):
                if ordinal >= len(commit.versions):
                    raise TemporalCorruptionError("temporal index locator ordinal is out of range")
                version = commit.versions[ordinal]
                if isinstance(version, kind) and policy.matches(version.horizons):
                    yield version
        return
    for commit in reader.iter_commits(through_commit=horizon):
        for version in commit.versions:
            if isinstance(version, kind) and policy.matches(version.horizons):
                yield version


def iter_node_versions(
    reader: TemporalReader,
    logical_id: str | None = None,
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> Iterator[NodeVersion]:
    """Iterate node versions, using the logical-history index when filtered."""
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    if logical_id is None:
        yield from _iter_all_versions(
            reader, NodeVersion, system_time=system_time,
            through_commit=through_commit, policy=policy,
        )
        return
    yield from _iter_versions_by_logical_id(
        reader, NodeVersion, b"n", logical_id, system_time=system_time,
        through_commit=through_commit, policy=policy,
    )

def iter_edge_versions(
    reader: TemporalReader,
    logical_id: str | None = None,
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> Iterator[EdgeVersion]:
    """Iterate edge versions, using the logical-history index when filtered."""
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    if logical_id is None:
        yield from _iter_all_versions(
            reader, EdgeVersion, system_time=system_time,
            through_commit=through_commit, policy=policy,
        )
        return
    yield from _iter_versions_by_logical_id(
        reader, EdgeVersion, b"e", logical_id, system_time=system_time,
        through_commit=through_commit, policy=policy,
    )

def _iter_versions_by_logical_ids_batch(
    reader: TemporalReader,
    kind: type[VersionT],
    kind_byte: bytes,
    logical_ids: Iterable[str],
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    policy: HorizonPolicy = EMPTY_HORIZON_POLICY,
) -> Iterator[tuple[str, VersionT]]:
    if system_time is not None and through_commit is not None:
        raise ValueError("provide either system_time or through_commit, not both")
    if through_commit is not None and (
        isinstance(through_commit, bool)
        or not isinstance(through_commit, int)
        or through_commit < 0
    ):
        raise ValueError("through_commit must be a non-negative integer")
    if system_time is not None:
        normalize_temporal_instant(system_time)
    if isinstance(logical_ids, (str, bytes, bytearray)):
        raise TypeError("logical_ids must be an iterable of logical IDs")
    distinct = list(dict.fromkeys(normalize_logical_id(lid) for lid in logical_ids))

    def _stream() -> Iterator[tuple[str, VersionT]]:
        if not distinct:
            return
        horizon = reader.system_horizon(system_time=system_time, through_commit=through_commit)
        reader.ensure_indexes(horizon, require_horizons=bool(policy.bounds))
        if horizon == 0:
            return
        allowed = _horizon_allowed_locators(reader, policy)
        if allowed is not None and not allowed:
            return
        generation = _temporal_indexes.index_state_generation(reader.store, reader.state_key)
        index = _temporal_indexes.index_name(_temporal_indexes.LOGICAL_COMMIT_INDEX, generation)
        end = temporal_locator(horizon, (1 << 32) - 1)
        by_commit: dict[int, list[tuple[int, str]]] = {}
        for logical_id in distinct:
            for locator in reader.store.iter_range_index(
                index,
                [kind_byte, logical_id.encode("utf-8")],
                None,
                end,
                True,
                True,
            ):
                if allowed is not None and locator not in allowed:
                    continue
                commit_id, ordinal = decode_temporal_locator(locator)
                by_commit.setdefault(commit_id, []).append((ordinal, logical_id))
        if not by_commit:
            return
        for commit_id in sorted(by_commit):
            hits = sorted(by_commit[commit_id])
            ordinals = tuple(dict.fromkeys(ordinal for ordinal, _ in hits))
            resolved = reader.resolve_commit_ordinals(commit_id, ordinals)
            if resolved is None:
                continue
            for ordinal, logical_id in hits:
                version = resolved[ordinal]
                if not isinstance(version, kind) or version.logical_id != logical_id:
                    raise TemporalCorruptionError(
                        "temporal logical index locator does not match its authenticated version"
                    )
                if policy.matches(version.horizons):
                    yield logical_id, version

    return _stream()


def iter_node_versions_batch(
    reader: TemporalReader,
    logical_ids: Iterable[str],
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> Iterator[tuple[str, NodeVersion]]:
    """Stream ``(logical_id, version)`` pairs for multiple nodes sharing one horizon check."""
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    return _iter_versions_by_logical_ids_batch(
        reader, NodeVersion, b"n", logical_ids, system_time=system_time,
        through_commit=through_commit, policy=policy,
    )


def iter_edge_versions_batch(
    reader: TemporalReader,
    logical_ids: Iterable[str],
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> Iterator[tuple[str, EdgeVersion]]:
    """Stream ``(logical_id, version)`` pairs for multiple edges sharing one horizon check."""
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    return _iter_versions_by_logical_ids_batch(
        reader, EdgeVersion, b"e", logical_ids, system_time=system_time,
        through_commit=through_commit, policy=policy,
    )


def iter_claim_versions_batch(
    reader: TemporalReader,
    claim_ids: Iterable[str],
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> Iterator[tuple[str, ClaimVersion]]:
    """Stream ``(claim_id, version)`` pairs for multiple claims sharing one horizon check."""
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    return _iter_versions_by_logical_ids_batch(
        reader, ClaimVersion, b"c", claim_ids, system_time=system_time,
        through_commit=through_commit, policy=policy,
    )


def iter_claim_versions(
    reader: TemporalReader,
    claim_id: str | None = None,
    *,
    system_time: PointInput | None = None,
    through_commit: int | None = None,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> Iterator[ClaimVersion]:
    """Iterate claim versions, optionally restricted to one deterministic claim ID."""
    policy = resolve_horizon_policy(horizon_policy=horizon_policy, knowledge_horizon=knowledge_horizon)
    if claim_id is None:
        yield from _iter_all_versions(
            reader, ClaimVersion, system_time=system_time,
            through_commit=through_commit, policy=policy,
        )
        return
    yield from _iter_versions_by_logical_id(
        reader, ClaimVersion, b"c", claim_id, system_time=system_time,
        through_commit=through_commit, policy=policy,
    )
