"""Composable read-only reasoning over one pinned GraphReadView and EqualityScope.

Binds one authenticated temporal :class:`~gestaltdb.readview.GraphReadView` and
one read-time :class:`~gestaltdb.reasoning.equality.CanonicalMapping` (supplied
directly, built from ``EqualityScope`` + ``SameAs``/``DifferentFrom`` links or
``sameAs`` claims in the view, or taken from :func:`resolve_history`) under one
shared provenance digest.

Callers can evaluate:
- ``temporal_closure`` over positive pinned claims (:meth:`evaluate_temporal_closure`),
- signed ``temporal_closure`` over positive claims plus explicit denials (:meth:`evaluate_signed_closure`),
- ``modal-epistemic`` formulas across linked worlds (:meth:`evaluate_modal`),

without mutating stored claims and while keeping observed facts, equality
representatives/justifications, and derived conclusions strictly separated in
proof traces.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from ...epistemic import ClaimObjectKind, ClaimPolarity
from ...modal import ModalEntailmentResult, ModalExpression, evaluate_modal as _evaluate_modal
from ...readview import GraphReadView, ProvenanceMismatchError, ReadViewProvenance
from ...temporal import TemporalInstant
from ..equality import (
    CanonicalMapping,
    DifferentFrom,
    EqualityScope,
    FunctionalProperty,
    SameAs,
    canonicalize,
)
from ..intervals import Interval, IntervalSet
from ..model import ReasoningError, ReasoningLimitError, ReasoningLimits, _text, check_cancelled
from ..signed import SignedExplanation, SignedProgram
from ..temporal_closure import TemporalClosure, TemporalFact, evaluate_range
from ..typed import GenericProgram, TypedFact
from .claims import ClaimMapping, ClaimSelection, ClaimSourceLimits, PinnedClaimSource, _digest, _verify_graph
from .identity_history import IdentityHistory
from .range_generation import RangeEvidence, RangeSourceLimits, _history_segments, _source
from .sessions import SessionScope, _check_version, _filters, _SkipVersion, _typed_fact
from .signed import ClaimSupport
from .signed_range import SignedRange, SignedSegment, _canonicalize_signed_fact, evaluate_signed_range


@dataclass(frozen=True)
class EqualityStep:
    """One read-time alias-to-representative step with link and version provenance."""

    alias: str
    representative: str
    links: tuple[SameAs, ...]
    support_versions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _text(self.alias, "alias")
        _text(self.representative, "representative")


@dataclass(frozen=True)
class ComposedSignedProof:
    """Three-layer proof trace keeping observed facts, equality steps, and derivations separate."""

    segment: Interval
    provenance_digest: str
    observed_supports: tuple[ClaimSupport, ...]
    equality_steps: tuple[EqualityStep, ...]
    derived_trace: SignedExplanation


@dataclass(frozen=True)
class ComposedSignedClosureResult:
    """Signed temporal range evaluation bound to one ComposedReasoningContext."""

    provenance_digest: str
    provenance: ReadViewProvenance
    canonical_mapping: CanonicalMapping
    signed_range: SignedRange
    equality_support_versions: tuple[tuple[SameAs, tuple[str, ...]], ...] = ()

    def intervals(self, fact: TypedFact) -> IntervalSet:
        """Validity intervals of one canonicalized conclusion."""
        return self.signed_range.intervals(fact)

    def explain_segment(
        self,
        segment_index: int,
        fact: TypedFact,
        *,
        max_nodes: int = 1000,
    ) -> ComposedSignedProof:
        """Return separated observed supports, equality steps, and derivation trace."""
        if isinstance(segment_index, bool) or not isinstance(segment_index, int):
            raise ReasoningError("segment_index must be an integer")
        if segment_index < 0 or segment_index >= len(self.signed_range.segments):
            raise ReasoningError("segment_index out of range")
        segment: SignedSegment = self.signed_range.segments[segment_index]
        trace, observed = segment.explain(fact, max_nodes=max_nodes)
        link_versions = dict(self.equality_support_versions)
        steps_by_alias: dict[str, EqualityStep] = {}
        for support in observed:
            canonical = _canonicalize_signed_fact(support.fact, self.canonical_mapping)
            for raw_val, canon_val in zip(support.fact.values, canonical.values):
                if isinstance(raw_val, str) and isinstance(canon_val, str) and raw_val != canon_val:
                    links = self.canonical_mapping.justification(canon_val)
                    versions = tuple(sorted({
                        vid
                        for link in links
                        for vid in link_versions.get(link, ())
                    }))
                    steps_by_alias[raw_val] = EqualityStep(
                        alias=raw_val,
                        representative=canon_val,
                        links=links,
                        support_versions=versions,
                    )
        steps = tuple(steps_by_alias[alias] for alias in sorted(steps_by_alias))
        return ComposedSignedProof(
            segment=segment.valid,
            provenance_digest=self.provenance_digest,
            observed_supports=observed,
            equality_steps=steps,
            derived_trace=trace,
        )


@dataclass(frozen=True)
class ComposedTemporalClosureResult:
    """Positive temporal_closure evaluation bound to one ComposedReasoningContext."""

    provenance_digest: str
    provenance: ReadViewProvenance
    canonical_mapping: CanonicalMapping
    closure: TemporalClosure
    observed_evidence: tuple[RangeEvidence, ...]
    extraction_segments: tuple[Interval, ...]


@dataclass(frozen=True)
class ComposedModalResult:
    """Modal-epistemic evaluation bound to one ComposedReasoningContext."""

    provenance_digest: str
    provenance: ReadViewProvenance
    canonical_mapping: CanonicalMapping | None
    result: ModalEntailmentResult


def _link_versions_from_identity_history(
    identity_history: IdentityHistory,
) -> tuple[tuple[SameAs, tuple[str, ...]], ...]:
    by_link: dict[SameAs, set[str]] = {}
    for match in identity_history.resolution.matches:
        versions = {s.version_id for s in identity_history.versions_for(match.premises)}
        by_link.setdefault(match.link, set()).update(versions)
    return tuple((link, tuple(sorted(vids))) for link, vids in sorted(by_link.items()))


class ComposedReasoningContext:
    """One pinned GraphReadView + EqualityScope shared across closure and modal evaluation.

    Use as a context manager or call :meth:`close`. Closing invalidates this
    context without closing the caller's ``GraphReadView`` or ``GraphDB``.
    """

    def __init__(
        self,
        view: GraphReadView,
        *,
        canonical_mapping: CanonicalMapping,
        equality_support_versions: Iterable[tuple[SameAs, Iterable[str]]] = (),
        identity_history: IdentityHistory | None = None,
    ) -> None:
        if type(view) is not GraphReadView:
            raise ReasoningError("view must be a temporal GraphReadView")
        if not isinstance(canonical_mapping, CanonicalMapping):
            raise ReasoningError("canonical_mapping must be a CanonicalMapping")
        if identity_history is not None:
            if not isinstance(identity_history, IdentityHistory):
                raise ReasoningError("identity_history must be an IdentityHistory or None")
            if identity_history.provenance != view.provenance:
                raise ProvenanceMismatchError(
                    "identity_history provenance does not match the pinned GraphReadView"
                )
        self._original = view
        self._graph = view._graph
        self._store = self._graph.store
        self._serializer = self._graph.serializer
        self._provenance = ReadViewProvenance.from_dict(view.provenance.to_dict())
        self._time = TemporalInstant(self._provenance.valid_time_us)
        self._pinned = GraphReadView(self._graph, self._provenance)
        self._canonical_mapping = canonical_mapping
        self._identity_history = identity_history

        by_link: dict[SameAs, set[str]] = {}
        if identity_history is not None:
            for link, vids in _link_versions_from_identity_history(identity_history):
                by_link.setdefault(link, set()).update(vids)
        for link, vids in equality_support_versions:
            if not isinstance(link, SameAs):
                raise ReasoningError("equality_support_versions keys must be SameAs links")
            by_link.setdefault(link, set()).update(vids)
        self._equality_support_versions = tuple(
            (link, tuple(sorted(vids))) for link, vids in sorted(by_link.items())
        )
        self._provenance_digest = _digest([
            "gestaltdb-composed-reasoning-v1",
            self._provenance.token,
            self._canonical_mapping.digest,
            [[link.left, link.right, list(vids)] for link, vids in self._equality_support_versions],
        ])
        self._closed = False
        self.verify_source()

    @classmethod
    def from_identity_history(
        cls,
        view: GraphReadView,
        identity_history: IdentityHistory,
    ) -> ComposedReasoningContext:
        """Build a composed context directly from a pinned :class:`IdentityHistory`."""
        if not isinstance(identity_history, IdentityHistory):
            raise ReasoningError("identity_history must be an IdentityHistory")
        return cls(
            view,
            canonical_mapping=identity_history.resolution.mapping,
            identity_history=identity_history,
        )

    @classmethod
    def from_equality_scope(
        cls,
        view: GraphReadView,
        scope: EqualityScope,
        *,
        links: Iterable[SameAs | DifferentFrom | FunctionalProperty] = (),
        same_as_world: str | None = None,
        same_as_predicate: str = "sameAs",
        different_from_predicate: str = "differentFrom",
        selection: ClaimSelection | None = None,
        max_entities: int = 100_000,
        source_limits: ClaimSourceLimits = ClaimSourceLimits(),
        cancel: Callable[[], bool] | None = None,
    ) -> ComposedReasoningContext:
        """Build a composed context from explicit links and/or pinned ``sameAs`` claims.

        When ``same_as_world`` is supplied, active positive claims with
        ``same_as_predicate`` (and ``different_from_predicate``) are read from
        ``view`` at its pinned horizon and canonicalized without mutating stored
        claims; retracting a ``sameAs`` claim in a newer horizon splits the
        equivalence class cleanly on the next pinned view.
        """
        if type(view) is not GraphReadView:
            raise ReasoningError("view must be a temporal GraphReadView")
        if not isinstance(scope, EqualityScope):
            raise ReasoningError("scope must be an EqualityScope")
        all_links: list[SameAs | DifferentFrom | FunctionalProperty] = list(links)
        support_versions: dict[SameAs, set[str]] = {}
        if same_as_world is not None:
            _text(same_as_world, "same_as_world")
            _text(same_as_predicate, "same_as_predicate")
            _text(different_from_predicate, "different_from_predicate")
            eff_selection = ClaimSelection() if selection is None else selection
            with PinnedClaimSource(
                view,
                world=same_as_world,
                ontology_revision="composed-equality-v1",
                selection=eff_selection,
                mapping=ClaimMapping(),
                limits=source_limits,
            ) as source:
                for item in source._iter_polarity(ClaimPolarity.POSITIVE, cancel=cancel):
                    fact = item.fact
                    if fact.predicate == same_as_predicate and fact.subject != fact.object:
                        link = SameAs(fact.subject, fact.object)
                        all_links.append(link)
                        support_versions.setdefault(link, set()).add(item.reference_id)
                    elif fact.predicate == different_from_predicate and fact.subject != fact.object:
                        all_links.append(DifferentFrom(fact.subject, fact.object))
        mapping = canonicalize((), all_links, scope=scope, max_entities=max_entities, cancel=cancel)
        return cls(
            view,
            canonical_mapping=mapping,
            equality_support_versions=support_versions.items(),
        )

    @property
    def provenance(self) -> ReadViewProvenance:
        return self._provenance

    @property
    def provenance_digest(self) -> str:
        return self._provenance_digest

    @property
    def canonical_mapping(self) -> CanonicalMapping:
        return self._canonical_mapping

    @property
    def equality_support_versions(self) -> tuple[tuple[SameAs, tuple[str, ...]], ...]:
        return self._equality_support_versions

    def _check_binding(self) -> None:
        if self._closed:
            raise ReasoningError("composed reasoning context is closed")
        if (
            self._original._graph is not self._graph
            or self._original.provenance != self._provenance
            or self._original.valid_time != self._time
            or self._graph.store is not self._store
            or self._graph.serializer is not self._serializer
        ):
            raise ProvenanceMismatchError("composed view was rebound to a different context")

    def verify_source(self) -> None:
        self._check_binding()
        _verify_graph(self._provenance, self._graph)
        self._check_binding()

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> ComposedReasoningContext:
        self.verify_source()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def evaluate_temporal_closure(
        self,
        program: GenericProgram,
        *,
        end_us: int,
        world: str,
        selection: ClaimSelection = ClaimSelection(),
        mapping: ClaimMapping = ClaimMapping(),
        limits: ReasoningLimits = ReasoningLimits(),
        source_limits: RangeSourceLimits = RangeSourceLimits(),
        cancel: Callable[[], bool] | None = None,
    ) -> ComposedTemporalClosureResult:
        """Project positive pinned claims over ``[view.valid_time, end_us)`` and run ``evaluate_range``."""
        if not isinstance(program, GenericProgram) or not isinstance(limits, ReasoningLimits):
            raise ReasoningError("expected GenericProgram and ReasoningLimits")
        if not isinstance(selection, ClaimSelection) or not isinstance(mapping, ClaimMapping):
            raise ReasoningError("explicit ClaimSelection and ClaimMapping required")
        if not isinstance(source_limits, RangeSourceLimits):
            raise ReasoningError("expected RangeSourceLimits")
        _text(world, "world")
        self.verify_source()
        start_us = self._provenance.valid_time_us
        source_id = _source(self._provenance, start_us, end_us)
        if self._provenance.commit_horizon > source_limits.max_commits:
            raise ReasoningLimitError("composed range exceeded max_commits")

        def check() -> None:
            check_cancelled(cancel)
            self._check_binding()

        _, segments = _history_segments(self._pinned, source_id, source_limits, check)
        found: dict[str, RangeEvidence] = {}
        scanned = 0
        for segment in segments:
            check()
            scope = SessionScope(world, segment.start, selection, mapping)
            agents, sources = _filters(scope)
            instant = TemporalInstant(segment.start)
            for version in self._pinned.iter_claims_as_of(
                valid_time=instant,
                world=world,
                polarity=ClaimPolarity.POSITIVE,
                object_kind=ClaimObjectKind.ENTITY,
            ):
                check()
                scanned += 1
                if scanned > source_limits.max_scanned_claims:
                    raise ReasoningLimitError("composed range exceeded max_scanned_claims")
                try:
                    claim = _check_version(
                        version, self._provenance.commit_horizon, instant, scope, agents, sources
                    )
                except _SkipVersion:
                    continue
                fact = _typed_fact(claim, mapping)
                key = version.version_id
                old = found.get(key)
                if old is not None and (old.logical_id != version.logical_id or old.fact != fact):
                    raise ProvenanceMismatchError("conflicting range evidence version")
                valid = IntervalSet([segment])
                found[key] = RangeEvidence(
                    key, version.logical_id, fact, valid if old is None else old.valid.union(valid)
                )
                if len(found) > source_limits.max_evidence:
                    raise ReasoningLimitError("composed range exceeded max_evidence")
        observed = tuple(found[key] for key in sorted(found))
        closure = evaluate_range(
            program,
            [TemporalFact(item.fact, item.valid) for item in observed],
            limits=limits,
            max_segments=source_limits.max_segments,
            max_supports=source_limits.max_supports,
            max_sweep_rows=source_limits.max_evidence,
            max_sweep_events=2 * source_limits.max_scanned_claims,
            max_sweep_memberships=source_limits.max_sweep_memberships,
            canonical_mapping=self._canonical_mapping,
            cancel=cancel,
        )
        self.verify_source()
        return ComposedTemporalClosureResult(
            provenance_digest=self._provenance_digest,
            provenance=self._provenance,
            canonical_mapping=self._canonical_mapping,
            closure=closure,
            observed_evidence=observed,
            extraction_segments=segments,
        )

    def evaluate_signed_closure(
        self,
        program: SignedProgram,
        *,
        end_us: int,
        world: str,
        selection: ClaimSelection = ClaimSelection(),
        limits: ReasoningLimits = ReasoningLimits(),
        source_limits: RangeSourceLimits = RangeSourceLimits(),
        cancel: Callable[[], bool] | None = None,
    ) -> ComposedSignedClosureResult:
        """Evaluate signed temporal closure (positive + explicit denials) under the pinned equality scope."""
        self.verify_source()
        signed_range = evaluate_signed_range(
            self._pinned,
            program,
            end_us=end_us,
            world=world,
            selection=selection,
            limits=limits,
            source_limits=source_limits,
            canonical_mapping=self._canonical_mapping,
            cancel=cancel,
        )
        self.verify_source()
        return ComposedSignedClosureResult(
            provenance_digest=self._provenance_digest,
            provenance=self._provenance,
            canonical_mapping=self._canonical_mapping,
            signed_range=signed_range,
            equality_support_versions=self._equality_support_versions,
        )

    def evaluate_modal(
        self,
        expression: ModalExpression | Mapping[str, object],
        *,
        world: str,
        max_depth: int = 4,
        max_states: int = 1_000,
        apply_equality: bool = True,
        equality_worlds: Iterable[str] | None = None,
    ) -> ComposedModalResult:
        """Evaluate a modal-epistemic formula under the same pinned GraphReadView.

        Set ``apply_equality=False`` to keep literal alias opacity, or pass
        ``equality_worlds`` to apply canonicalization only in selected worlds
        (for example, the objective world while keeping an agent's belief world
        opaque).
        """
        if type(apply_equality) is not bool:
            raise ReasoningError("apply_equality must be a bool")
        self.verify_source()
        active: CanonicalMapping | Mapping[str, CanonicalMapping] | None
        if not apply_equality:
            active = None
        elif equality_worlds is not None:
            active = {_text(w, "world"): self._canonical_mapping for w in equality_worlds}
        else:
            active = self._canonical_mapping
        result = _evaluate_modal(
            self._pinned,
            expression,
            world=world,
            max_depth=max_depth,
            max_states=max_states,
            canonical_mapping=active,
        )
        self.verify_source()
        return ComposedModalResult(
            provenance_digest=self._provenance_digest,
            provenance=self._provenance,
            canonical_mapping=self._canonical_mapping if apply_equality else None,
            result=result,
        )


__all__ = [
    "ComposedModalResult",
    "ComposedReasoningContext",
    "ComposedSignedClosureResult",
    "ComposedSignedProof",
    "ComposedTemporalClosureResult",
    "EqualityStep",
]
