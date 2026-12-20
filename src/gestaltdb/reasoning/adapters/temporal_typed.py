"""Pinned temporal attributed-record projection to TypedFact with version provenance.

Projects attributed temporal :class:`~gestaltdb.versioning.NodeVersion`,
:class:`~gestaltdb.versioning.EdgeVersion`, and
:class:`~gestaltdb.versioning.ClaimVersion` records from an authenticated
:class:`~gestaltdb.readview.GraphReadView` into deterministic
:class:`~gestaltdb.reasoning.typed.TypedFact` tuples carrying exact source
``version_id`` provenance for :class:`~gestaltdb.reasoning.typed.GenericEngine`
and :mod:`gestaltdb.reasoning.temporal_closure`.

Reuses the explicit allowlist rules from :class:`TypedGraphMapping` so node
labels, entity properties, scalar attributes (typed :class:`Literal` values), list
expansions, edge attributes, and optional claim literal/provenance fields all
stay read-only and fail closed on unsupported values.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from ...epistemic import ClaimObjectKind, ClaimPolarity
from ...readview import GraphReadView, ProvenanceMismatchError, ReadViewProvenance
from ...temporal import TemporalInstant, TemporalInterval
from ...versioning import ClaimVersion, EdgeVersion, NodeVersion, VersionOperation
from ..intervals import Interval, IntervalSet
from ..model import ReasoningError, ReasoningLimitError, _text, check_cancelled
from ..temporal_closure import TemporalFact
from ..terms import Literal
from ..typed import TypedFact
from .claims import ClaimSelection, _DERIVED_AGENTS, _verify_graph
from .typed_graph import (
    TypedGraphMapping,
    TypedSourceLimits,
    _literal,
    _reference,
    _subject,
    _typed_edge_evidence,
    _typed_node_evidence,
)


@dataclass(frozen=True)
class TemporalTypedEvidence:
    """One projected TypedFact carrying exact temporal version provenance."""

    fact: TypedFact
    version_id: str
    logical_id: str
    valid: TemporalInterval
    source_reference: str

    def __post_init__(self) -> None:
        if not isinstance(self.fact, TypedFact):
            raise ReasoningError("fact must be a TypedFact")
        _text(self.version_id, "version_id")
        _text(self.logical_id, "logical_id")
        if not isinstance(self.valid, TemporalInterval):
            raise ReasoningError("valid must be a TemporalInterval")
        _text(self.source_reference, "source_reference")


@dataclass(frozen=True)
class ClaimProjectionMapping:
    """Explicit allowlist for projecting temporal claims (entity or literal) to TypedFact."""

    world: str
    selection: ClaimSelection = ClaimSelection()
    predicates: tuple[str, ...] | None = None
    include_literal_claims: bool = True
    include_confidence_predicate: str | None = None
    provenance_attributes: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        _text(self.world, "world")
        if not isinstance(self.selection, ClaimSelection):
            raise ReasoningError("selection must be a ClaimSelection")
        if self.predicates is not None:
            normalized = tuple(sorted({_text(p, "predicate") for p in self.predicates}))
            object.__setattr__(self, "predicates", normalized)
        if not isinstance(self.include_literal_claims, bool):
            raise ReasoningError("include_literal_claims must be a bool")
        if self.include_confidence_predicate is not None:
            _text(self.include_confidence_predicate, "include_confidence_predicate")
        pairs = []
        for pair in self.provenance_attributes:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ReasoningError("provenance_attributes must be (key, predicate) pairs")
            pairs.append((_text(pair[0], "provenance key"), _text(pair[1], "predicate")))
        object.__setattr__(self, "provenance_attributes", tuple(sorted(set(pairs))))


def _project_claim_version(
    version: ClaimVersion,
    claim_mapping: ClaimProjectionMapping,
) -> Iterator[TemporalTypedEvidence]:
    claim = version.claim
    if claim is None or version.operation is VersionOperation.RETRACT:
        return
    if claim.world != claim_mapping.world or claim.polarity is not ClaimPolarity.POSITIVE:
        return
    if claim_mapping.predicates is not None and claim.predicate not in claim_mapping.predicates:
        return
    if claim_mapping.selection.agents is not None and claim.agent not in claim_mapping.selection.agents:
        return
    if claim_mapping.selection.sources is not None and claim.source not in claim_mapping.selection.sources:
        return
    marker = _DERIVED_AGENTS.get(claim.agent)
    if marker is not None and claim.provenance.get("derived_by") == marker and not claim_mapping.selection.include_derived:
        return
    if claim.object_kind is ClaimObjectKind.ENTITY:
        obj_val: str | Literal = str(claim.object)
    else:
        if not claim_mapping.include_literal_claims:
            return
        obj_val = _literal(claim.object, f"claim literal object on {version.version_id!r}")
    yield TemporalTypedEvidence(
        fact=TypedFact(claim.predicate, (claim.subject, obj_val)),
        version_id=version.version_id,
        logical_id=version.logical_id,
        valid=version.valid,
        source_reference=_reference("claim", version.version_id),
    )
    if claim_mapping.include_confidence_predicate is not None and claim.confidence is not None:
        yield TemporalTypedEvidence(
            fact=TypedFact(
                claim_mapping.include_confidence_predicate,
                (claim.subject, claim.predicate, obj_val, Literal("float", float(claim.confidence))),
            ),
            version_id=version.version_id,
            logical_id=version.logical_id,
            valid=version.valid,
            source_reference=_reference("claim-confidence", version.version_id),
        )
    for key, pred in claim_mapping.provenance_attributes:
        if key in claim.provenance:
            yield TemporalTypedEvidence(
                fact=TypedFact(
                    pred,
                    (claim.subject, _literal(claim.provenance[key], f"claim provenance {key!r}")),
                ),
                version_id=version.version_id,
                logical_id=version.logical_id,
                valid=version.valid,
                source_reference=_reference("claim-provenance", version.version_id, key),
            )


class PinnedTemporalTypedSource:
    """Read-only attributed temporal node/edge/claim projector bound to one GraphReadView."""

    def __init__(
        self,
        view: GraphReadView,
        *,
        mapping: TypedGraphMapping = TypedGraphMapping(),
        claim_mapping: ClaimProjectionMapping | None = None,
        limits: TypedSourceLimits = TypedSourceLimits(),
    ) -> None:
        if type(view) is not GraphReadView:
            raise ReasoningError("view must be a temporal GraphReadView")
        if not isinstance(mapping, TypedGraphMapping):
            raise ReasoningError("mapping must be a TypedGraphMapping")
        if claim_mapping is not None and not isinstance(claim_mapping, ClaimProjectionMapping):
            raise ReasoningError("claim_mapping must be a ClaimProjectionMapping or None")
        if not isinstance(limits, TypedSourceLimits):
            raise ReasoningError("limits must be TypedSourceLimits")
        self._original = view
        self._graph = view._graph
        self._store = self._graph.store
        self._serializer = self._graph.serializer
        self._provenance = ReadViewProvenance.from_dict(view.provenance.to_dict())
        self._time = TemporalInstant(self._provenance.valid_time_us)
        self._pinned = GraphReadView(self._graph, self._provenance)
        self._mapping = mapping
        self._claim_mapping = claim_mapping
        self._limits = limits
        self._closed = False
        self.verify_source()

    @property
    def provenance(self) -> ReadViewProvenance:
        return self._provenance

    def _check_binding(self) -> None:
        if self._closed:
            raise ReasoningError("temporal typed source is closed")
        if (
            self._original._graph is not self._graph
            or self._original.provenance != self._provenance
            or self._original.valid_time != self._time
            or self._graph.store is not self._store
            or self._graph.serializer is not self._serializer
        ):
            raise ProvenanceMismatchError("temporal typed source view was rebound")

    def verify_source(self) -> None:
        self._check_binding()
        _verify_graph(self._provenance, self._graph)
        self._check_binding()

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> PinnedTemporalTypedSource:
        self.verify_source()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def iter_evidence(
        self,
        *,
        at: TemporalInstant | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Iterator[TemporalTypedEvidence]:
        """Project attributed temporal nodes, edges, and optional claims at one instant."""
        self.verify_source()
        instant = self._time if at is None else at
        record_count = 0

        def tick_record() -> None:
            nonlocal record_count
            check_cancelled(cancel)
            self._check_binding()
            record_count += 1
            if record_count > self._limits.max_records:
                raise ReasoningLimitError(
                    f"temporal typed projection exceeded max_records={self._limits.max_records}"
                )

        # Pass 1: active NodeVersions -> deterministic subject map + projected facts.
        subjects: dict[str, str] = {}
        owners: dict[str, str] = {}
        node_versions: list[NodeVersion] = []
        for nver in self._pinned.iter_nodes_as_of(valid_time=instant):
            tick_record()
            if nver.node is None:
                continue
            subject = _subject(nver.node, self._mapping)
            if subject in owners and owners[subject] != nver.node.get_id:
                if self._mapping.identity_collision == "error":
                    raise ReasoningError(
                        f"identity collision for subject {subject!r}: {owners[subject]!r} and {nver.node.get_id!r}"
                    )
            owners.setdefault(subject, nver.node.get_id)
            subjects[nver.node.get_id] = subject
            node_versions.append(nver)

        for nver in node_versions:
            assert nver.node is not None
            subj = subjects[nver.node.get_id]
            for ev in _typed_node_evidence(nver.node, self._mapping, self._limits, subject=subj):
                yield TemporalTypedEvidence(
                    fact=ev.fact,
                    version_id=nver.version_id,
                    logical_id=nver.logical_id,
                    valid=nver.valid,
                    source_reference=ev.reference_id,
                )

        # Pass 2: active EdgeVersions (resolve every logical edge active at instant).
        if self._mapping.edge_types or self._mapping.edge_attributes or self._mapping.edge_lists or self._mapping.edge_reference_lists:
            edge_ids = sorted({
                ever.logical_id
                for ever in self._pinned.iter_edge_versions()
                if ever.valid.contains(instant)
            })
            resolver = lambda endpoint: subjects.get(endpoint, endpoint)  # noqa: E731
            for logical_id in edge_ids:
                tick_record()
                ever = self._pinned.get_edge_as_of(logical_id, valid_time=instant)
                if ever is None or ever.edge is None:
                    continue
                for ev in _typed_edge_evidence(ever.edge, self._mapping, self._limits, resolve=resolver):
                    yield TemporalTypedEvidence(
                        fact=ev.fact,
                        version_id=ever.version_id,
                        logical_id=ever.logical_id,
                        valid=ever.valid,
                        source_reference=ev.reference_id,
                    )

        # Pass 3: optional positive ClaimVersions (entity + literal).
        if self._claim_mapping is not None:
            claim_policy = (
                None
                if self._claim_mapping.selection.horizon_policy.is_empty
                else self._claim_mapping.selection.horizon_policy
            )
            for cver in self._pinned.iter_claims_as_of(
                valid_time=instant,
                world=self._claim_mapping.world,
                polarity=ClaimPolarity.POSITIVE,
                horizon_policy=claim_policy,
            ):
                tick_record()
                yield from _project_claim_version(cver, self._claim_mapping)

        self.verify_source()


@dataclass(frozen=True)
class TemporalTypedRangeProjection:
    """Finite-range attributed projection ready for ``temporal_closure.evaluate_range``."""

    provenance: ReadViewProvenance
    segments: tuple[Interval, ...]
    temporal_facts: tuple[TemporalFact, ...]
    evidence: tuple[TemporalTypedEvidence, ...]


def project_temporal_range(
    view: GraphReadView,
    *,
    end_us: int,
    mapping: TypedGraphMapping = TypedGraphMapping(),
    claim_mapping: ClaimProjectionMapping | None = None,
    limits: TypedSourceLimits = TypedSourceLimits(),
    max_segments: int = 10_000,
    cancel: Callable[[], bool] | None = None,
) -> TemporalTypedRangeProjection:
    """Project attributed temporal records over ``[view.valid_time, end_us)`` into ``TemporalFact`` values."""
    if type(view) is not GraphReadView:
        raise ReasoningError("view must be a temporal GraphReadView")
    start_us = view.provenance.valid_time_us
    if isinstance(end_us, bool) or not isinstance(end_us, int) or end_us <= start_us:
        raise ReasoningError("end_us must be an integer strictly greater than view.valid_time")
    if isinstance(max_segments, bool) or not isinstance(max_segments, int) or max_segments < 1:
        raise ReasoningError("max_segments must be a positive integer")

    cuts: set[int] = {start_us, end_us}

    def add_bounds(valid: TemporalInterval) -> None:
        for point in (valid.start, valid.end):
            if point is not None and start_us < point.epoch_microseconds < end_us:
                cuts.add(point.epoch_microseconds)
                if len(cuts) - 1 > max_segments:
                    raise ReasoningLimitError("temporal typed range projection exceeded max_segments")

    with PinnedTemporalTypedSource(
        view, mapping=mapping, claim_mapping=claim_mapping, limits=limits
    ) as source:
        for nver in source._pinned.iter_node_versions():
            check_cancelled(cancel)
            add_bounds(nver.valid)
        for ever in source._pinned.iter_edge_versions():
            check_cancelled(cancel)
            add_bounds(ever.valid)
        if claim_mapping is not None:
            claim_policy = (
                None
                if claim_mapping.selection.horizon_policy.is_empty
                else claim_mapping.selection.horizon_policy
            )
            for cver in source._pinned.iter_claim_versions(horizon_policy=claim_policy):
                check_cancelled(cancel)
                add_bounds(cver.valid)

        ordered = sorted(cuts)
        segments = tuple(Interval(a, b) for a, b in zip(ordered, ordered[1:]))
        by_fact: dict[TypedFact, IntervalSet] = {}
        evidence_by_key: dict[tuple[str, str, TypedFact], TemporalTypedEvidence] = {}

        for seg in segments:
            check_cancelled(cancel)
            seg_set = IntervalSet([seg])
            for ev in source.iter_evidence(at=TemporalInstant(seg.start), cancel=cancel):
                existing = by_fact.get(ev.fact)
                by_fact[ev.fact] = seg_set if existing is None else existing.union(seg_set)
                evidence_by_key.setdefault((ev.version_id, ev.source_reference, ev.fact), ev)

        source.verify_source()
        temporal_facts = tuple(
            TemporalFact(fact, validity)
            for fact, validity in sorted(by_fact.items(), key=lambda item: (item[0].predicate, repr(item[0].values)))
        )
        evidence = tuple(
            evidence_by_key[key]
            for key in sorted(evidence_by_key, key=lambda item: (item[0], item[1]))
        )
        return TemporalTypedRangeProjection(
            provenance=source.provenance,
            segments=segments,
            temporal_facts=temporal_facts,
            evidence=evidence,
        )


__all__ = [
    "ClaimProjectionMapping",
    "PinnedTemporalTypedSource",
    "TemporalTypedEvidence",
    "TemporalTypedRangeProjection",
    "project_temporal_range",
]
