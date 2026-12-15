"""Read-only, point-pinned entity evidence for signed typed rules."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ...epistemic import ClaimPolarity
from ...readview import GraphReadView, ReadViewProvenance
from ..model import ReasoningError, ReasoningLimitError, ReasoningLimits, check_cancelled
from ..signed import SignedExplanation, SignedProgram, SignedResult, evaluate_signed
from ..typed import TypedFact
from ..validation import Denial
from .claims import ClaimMapping, ClaimSelection, ClaimSourceLimits, PinnedClaimSource


@dataclass(frozen=True)
class ClaimSupport:
    fact: TypedFact | Denial
    version_id: str


@dataclass(frozen=True)
class PointEvidence:
    provenance: ReadViewProvenance
    world: str
    selection: ClaimSelection
    supports: tuple[ClaimSupport, ...]


def select_point(view: GraphReadView, *, world: str, selection: ClaimSelection,
                 limits: ReasoningLimits, source_limits: ClaimSourceLimits = ClaimSourceLimits(),
                 cancel: Callable[[], bool] | None = None) -> PointEvidence:
    with _point_source(view, world, selection, limits, source_limits, cancel) as source:
        return _point_evidence(source, limits, source_limits, cancel)


def _point_source(view, world, selection, limits, source_limits, cancel):
    if not isinstance(selection, ClaimSelection) or selection.include_derived:
        raise ReasoningError('signed selection requires an explicit base-claim policy')
    if not isinstance(limits, ReasoningLimits):
        raise ReasoningError('expected ReasoningLimits')
    check_cancelled(cancel)
    return PinnedClaimSource(view, world=world, ontology_revision='signed-point-v1',
                             selection=selection, mapping=ClaimMapping(), limits=source_limits)


def _point_evidence(source, limits, source_limits, cancel):
    count = 0

    def scanned():
        nonlocal count
        count += 1
        if count > source_limits.max_scanned_claims:
            raise ReasoningLimitError('signed extraction exceeded max_scanned_claims')

    supports = _supports_at(source, limits, scanned, cancel)
    check_cancelled(cancel)
    source.verify_source()
    return PointEvidence(source.provenance, source.context.world, source._selection, supports)


def _supports_at(source, limits, scanned, cancel, at=None):
    supports = []
    for polarity, cls in ((ClaimPolarity.POSITIVE, TypedFact), (ClaimPolarity.NEGATIVE, Denial)):
        for item in source._iter_polarity(polarity, scanned=scanned, cancel=cancel, at=at):
            if len(supports) >= limits.max_input_facts:
                raise ReasoningLimitError('signed extraction exceeded max_input_facts')
            fact = item.fact
            supports.append(ClaimSupport(cls(fact.predicate, (fact.subject, fact.object)), item.reference_id))
    return tuple(sorted(supports, key=lambda s: s.version_id))


@dataclass(frozen=True)
class PointResult:
    evidence: PointEvidence
    result: SignedResult

    def explain(self, fact: TypedFact, *, max_nodes: int = 1000) -> tuple[SignedExplanation, tuple[ClaimSupport, ...]]:
        """Return the trace and one deterministic version per recorded input leaf."""
        return _explain(self.result, self.evidence.supports, fact, max_nodes)


def _explain(result, supports, fact, max_nodes):
    trace = result.explain(fact, max_nodes=max_nodes)
    leaves = {n.fact for n in trace.nodes if n.rule_id is None}
    chosen = {}
    for support in supports:
        if support.fact in leaves:
            chosen.setdefault(support.fact, support)
    return trace, tuple(chosen.values())


def evaluate_point(view: GraphReadView, program: SignedProgram, *, world: str,
                   selection: ClaimSelection, limits: ReasoningLimits,
                   source_limits: ClaimSourceLimits = ClaimSourceLimits(),
                   cancel: Callable[[], bool] | None = None) -> PointResult:
    if not isinstance(program, SignedProgram):
        raise ReasoningError('expected a SignedProgram')
    with _point_source(view, world, selection, limits, source_limits, cancel) as source:
        evidence = _point_evidence(source, limits, source_limits, cancel)
        result = evaluate_signed(program, (s.fact for s in evidence.supports), limits=limits, cancel=cancel)
        source.verify_source()
        return PointResult(evidence, result)
