"""Read-only finite signed ranges over the canonical historical point selector."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ...epistemic import ClaimObjectKind
from ...readview import GraphReadView, ProvenanceMismatchError
from ...temporal import TemporalInstant
from ..generation import TemporalRangeSourceIdentity
from ..intervals import Interval, IntervalSet
from ..model import ReasoningError, ReasoningLimitError, ReasoningLimits, check_cancelled
from ..signed import SignedProgram, SignedResult, evaluate_signed
from ..typed import TypedFact
from .claims import ClaimMapping, ClaimSelection, ClaimSourceLimits, PinnedClaimSource, _digest
from .range_generation import RangeSourceLimits, _history_segments, _source
from .signed import ClaimSupport, _supports_at, _explain


@dataclass(frozen=True)
class SignedSegment:
    valid: Interval
    supports: tuple[ClaimSupport, ...]
    result: SignedResult

    def explain(self, fact: TypedFact, *, max_nodes: int = 1000):
        """One exact input version per recorded leaf, as in evaluate_point."""
        return _explain(self.result, self.supports, fact, max_nodes)


@dataclass(frozen=True)
class SignedRange:
    source: TemporalRangeSourceIdentity
    world: str
    selection: ClaimSelection
    program_digest: str
    segments: tuple[SignedSegment, ...]

    @property
    def identity(self) -> str:
        src = self.source
        return _digest(['signed-typed-range-v1', src.database_id, src.commit_horizon,
                        src.provenance_token, src.valid_start_us, src.valid_end_us,
                        self.world, self.selection.policy_id, self.program_digest])

    def intervals(self, fact: TypedFact) -> IntervalSet:
        """Coalesce truth only; the individual evidence segments remain available."""
        return IntervalSet(tuple(s.valid for s in self.segments if fact in s.result.facts),
                           max_intervals=len(self.segments))


def evaluate_signed_range(view: GraphReadView, program: SignedProgram, *, end_us: int,
                          world: str, selection: ClaimSelection, limits: ReasoningLimits,
                          source_limits: RangeSourceLimits = RangeSourceLimits(),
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
            result = evaluate_signed(program, (s.fact for s in supports), limits=limits, cancel=cancel)
            retained += len(result.facts)
            if retained > source_limits.max_supports:
                raise ReasoningLimitError('signed range exceeded max_supports')
            segments.append(SignedSegment(span, supports, result))
        check()
        pinned.verify_source()
        return SignedRange(source, world, selection, program.digest, tuple(segments))
