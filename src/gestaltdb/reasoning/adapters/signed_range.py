"""Read-only finite signed ranges over the canonical historical point selector."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ...epistemic import ClaimObjectKind
from ...readview import GraphReadView, ProvenanceMismatchError
from ...temporal import TemporalInstant
from ..equality import CanonicalMapping
from ..generation import TemporalRangeSourceIdentity
from ..intervals import Interval, IntervalSet
from ..model import ReasoningError, ReasoningLimitError, ReasoningLimits, check_cancelled
from ..signed import SignedProgram, SignedResult, evaluate_signed
from ..typed import TypedFact
from ..validation import Denial
from .claims import ClaimMapping, ClaimSelection, ClaimSourceLimits, PinnedClaimSource, _digest
from .range_generation import RangeSourceLimits, _history_segments, _source
from .signed import ClaimSupport, _supports_at, _explain


def _canonicalize_signed_fact(fact: TypedFact | Denial, mapping: CanonicalMapping) -> TypedFact | Denial:
    values = tuple(
        mapping.representative(value) if isinstance(value, str) else value
        for value in fact.values
    )
    if isinstance(fact, Denial):
        return Denial(fact.predicate, values)
    return TypedFact(fact.predicate, values)


@dataclass(frozen=True)
class SignedSegment:
    valid: Interval
    supports: tuple[ClaimSupport, ...]
    result: SignedResult
    canonical_mapping: CanonicalMapping | None = None

    def explain(self, fact: TypedFact, *, max_nodes: int = 1000):
        """One exact input version per recorded leaf, as in evaluate_point.

        When ``canonical_mapping`` is present, observed supports remain
        unmutated on ``self.supports`` while leaves match through canonical
        representatives so callers can separate observation from equality.
        """
        if self.canonical_mapping is None:
            return _explain(self.result, self.supports, fact, max_nodes)
        trace = self.result.explain(fact, max_nodes=max_nodes)
        leaves = {node.fact for node in trace.nodes if node.rule_id is None}
        chosen = {}
        for support in self.supports:
            canonical = _canonicalize_signed_fact(support.fact, self.canonical_mapping)
            if canonical in leaves:
                chosen.setdefault(canonical, support)
        return trace, tuple(chosen.values())


@dataclass(frozen=True)
class SignedRange:
    source: TemporalRangeSourceIdentity
    world: str
    selection: ClaimSelection
    program_digest: str
    segments: tuple[SignedSegment, ...]
    canonical_mapping: CanonicalMapping | None = None

    @property
    def identity(self) -> str:
        src = self.source
        if self.canonical_mapping is None:
            return _digest(['signed-typed-range-v1', src.database_id, src.commit_horizon,
                            src.provenance_token, src.valid_start_us, src.valid_end_us,
                            self.world, self.selection.policy_id, self.program_digest])
        return _digest(['signed-typed-range-v2', src.database_id, src.commit_horizon,
                        src.provenance_token, src.valid_start_us, src.valid_end_us,
                        self.world, self.selection.policy_id, self.program_digest,
                        self.canonical_mapping.digest])

    def intervals(self, fact: TypedFact) -> IntervalSet:
        """Coalesce truth only; the individual evidence segments remain available."""
        return IntervalSet(tuple(s.valid for s in self.segments if fact in s.result.facts),
                           max_intervals=len(self.segments))


def evaluate_signed_range(view: GraphReadView, program: SignedProgram, *, end_us: int,
                          world: str, selection: ClaimSelection, limits: ReasoningLimits,
                          source_limits: RangeSourceLimits = RangeSourceLimits(),
                          canonical_mapping: CanonicalMapping | None = None,
                          cancel: Callable[[], bool] | None = None) -> SignedRange:
    """Evaluate [view.valid_time, end_us) under the view's one commit horizon.

    Source bounds are cumulative. ReasoningLimits apply independently to each
    complete point evaluation. No publication or persisted generation admission.
    """
    if not isinstance(program, SignedProgram) or not isinstance(limits, ReasoningLimits):
        raise ReasoningError('expected SignedProgram and ReasoningLimits')
    if not isinstance(source_limits, RangeSourceLimits):
        raise ReasoningError('expected RangeSourceLimits')
    if not isinstance(selection, ClaimSelection) or selection.include_derived:
        raise ReasoningError('signed ranges require a base-claim selection')
    if canonical_mapping is not None and not isinstance(canonical_mapping, CanonicalMapping):
        raise ReasoningError('canonical_mapping must be a CanonicalMapping or None')
    check_cancelled(cancel)
    if type(view) is not GraphReadView:
        raise ReasoningError('expected temporal GraphReadView')
    if view.commit_horizon > source_limits.max_commits:
        raise ReasoningLimitError('signed range exceeded max_commits')
    scanned = memberships = retained = 0
    versions = {}

    def scan():
        nonlocal scanned
        scanned += 1
        if scanned > source_limits.max_scanned_claims:
            raise ReasoningLimitError('signed range exceeded max_scanned_claims')

    with PinnedClaimSource(view, world=world, selection=selection, mapping=ClaimMapping(),
                           ontology_revision='signed-range-v1',
                           limits=ClaimSourceLimits(source_limits.max_scanned_claims)) as pinned:
        source = _source(pinned.provenance, pinned.provenance.valid_time_us, end_us)

        def check():
            check_cancelled(cancel)
            pinned._check_binding()

        # These fields are part of the stable claim ID. Do not filter on
        # provenance here: a correction can change whether a winner is derived.
        agents = None if selection.agents is None else frozenset(selection.agents)
        sources = None if selection.sources is None else frozenset(selection.sources)

        def selects_claim(claim):
            return (claim.world == world and claim.object_kind is ClaimObjectKind.ENTITY
                    and (agents is None or claim.agent in agents)
                    and (sources is None or claim.source in sources))

        _, spans = _history_segments(
            pinned._pinned, source, source_limits, check,
            selects_claim=selects_claim, horizon_policy=pinned._effective_horizon,
        )
        segments = []
        for span in spans:
            check()
            supports = _supports_at(pinned, limits, scan, cancel, TemporalInstant(span.start))
            memberships += len(supports)
            if memberships > source_limits.max_sweep_memberships:
                raise ReasoningLimitError('signed range exceeded max_sweep_memberships')
            for item in supports:
                if versions.setdefault(item.version_id, item.fact) != item.fact:
                    raise ProvenanceMismatchError('conflicting signed version')
                if len(versions) > source_limits.max_evidence:
                    raise ReasoningLimitError('signed range exceeded max_evidence')
            eval_inputs = (
                (_canonicalize_signed_fact(s.fact, canonical_mapping) for s in supports)
                if canonical_mapping is not None
                else (s.fact for s in supports)
            )
            result = evaluate_signed(program, eval_inputs, limits=limits, cancel=cancel)
            retained += len(result.facts)
            if retained > source_limits.max_supports:
                raise ReasoningLimitError('signed range exceeded max_supports')
            segments.append(SignedSegment(span, supports, result, canonical_mapping=canonical_mapping))
        check()
        pinned.verify_source()
        return SignedRange(source, world, selection, program.digest, tuple(segments),
                           canonical_mapping=canonical_mapping)
