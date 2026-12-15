"""Read-only pinned identity resolution over selected positive entity claims."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ...epistemic import ClaimPolarity
from ...readview import GraphReadView, ReadViewProvenance
from ..equality import DifferentFrom, EqualityScope
from ..identity import Declaration, Resolution, resolve
from ..model import ReasoningError, ReasoningLimitError, ReasoningLimits, _text, check_cancelled
from ..typed import TypedFact
from .claims import ClaimMapping, ClaimSelection, ClaimSourceLimits, PinnedClaimSource
from .signed import ClaimSupport


@dataclass(frozen=True)
class DifferenceSupport:
    link: DifferentFrom
    version_id: str


@dataclass(frozen=True)
class IdentityHistory:
    provenance: ReadViewProvenance
    world: str
    selection: ClaimSelection
    supports: tuple[ClaimSupport, ...]
    differences: tuple[DifferenceSupport, ...]
    resolution: Resolution

    def versions_for(self, premises: tuple[TypedFact, ...]) -> tuple[ClaimSupport, ...]:
        """One deterministic version per matched premise tuple."""
        wanted = set(premises)
        chosen = {}
        for support in self.supports:
            if support.fact in wanted:
                chosen.setdefault(support.fact, support)
        return tuple(chosen[fact] for fact in premises if fact in chosen)


def resolve_history(view: GraphReadView, declarations, *, world: str,
                    selection: ClaimSelection, scope: EqualityScope,
                    infer: bool = False, different_from_predicate: str = 'differentFrom',
                    limits: ReasoningLimits,
                    source_limits: ClaimSourceLimits = ClaimSourceLimits(),
                    max_work: int = 1_000_000, max_entities: int = 100_000,
                    cancel: Callable[[], bool] | None = None) -> IdentityHistory:
    """Report at the view's pinned horizon; only infer with ``infer=True``.

    Positive entity claims become `TypedFact(predicate, (subject, object))`;
    positive claims whose predicate equals `different_from_predicate` become
    `DifferentFrom` links instead of ordinary facts.
    """
    if type(view) is not GraphReadView:
        raise ReasoningError('expected temporal GraphReadView')
    if not isinstance(selection, ClaimSelection) or selection.include_derived:
        raise ReasoningError('identity history requires an explicit base-claim selection')
    if not isinstance(scope, EqualityScope):
        raise ReasoningError('expected EqualityScope')
    if type(infer) is not bool:
        raise ReasoningError('infer must be bool')
    _text(different_from_predicate, 'different_from_predicate')
    _text(world, 'world')
    if not isinstance(limits, ReasoningLimits):
        raise ReasoningError('expected ReasoningLimits')
    check_cancelled(cancel)
    scanned = 0

    def tick():
        nonlocal scanned
        scanned += 1
        if scanned > source_limits.max_scanned_claims:
            raise ReasoningLimitError('identity history exceeded max_scanned_claims')

    with PinnedClaimSource(view, world=world, ontology_revision='identity-history-v1',
                           selection=selection, mapping=ClaimMapping(),
                           limits=source_limits) as source:
        supports: list[ClaimSupport] = []
        differences: list[DifferenceSupport] = []
        for item in source._iter_polarity(ClaimPolarity.POSITIVE, scanned=tick, cancel=cancel):
            if len(supports) + len(differences) >= limits.max_input_facts:
                raise ReasoningLimitError('identity history exceeded max_input_facts')
            fact = item.fact
            if fact.predicate == different_from_predicate:
                differences.append(DifferenceSupport(
                    DifferentFrom(fact.subject, fact.object), item.reference_id))
            else:
                supports.append(ClaimSupport(
                    TypedFact(fact.predicate, (fact.subject, fact.object)), item.reference_id))
        check_cancelled(cancel)
        resolution = resolve(
            [s.fact for s in supports], declarations, scope=scope,
            links=[d.link for d in differences], infer=infer,
            max_work=max_work, max_entities=max_entities, cancel=cancel)
        source.verify_source()
        return IdentityHistory(
            source.provenance, world, selection,
            tuple(sorted(supports, key=lambda s: s.version_id)),
            tuple(sorted(differences, key=lambda d: d.version_id)),
            resolution)
