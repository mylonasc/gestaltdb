"""Validation against direct, selected claim versions at one authenticated point."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Callable

from ...readview import GraphReadView, ProvenanceMismatchError, ReadViewProvenance
from ..model import ReasoningError, ReasoningLimits, _text, check_cancelled
from ..typed import TypedFact, _sort_key
from ..validation import Denial, ValidationSuite, Violation, validate
from .claims import ClaimSelection, ClaimSourceLimits
from .signed import ClaimSupport, _point_evidence, _point_source


@dataclass(frozen=True)
class AxiomRef:
    """Caller-supplied constraint metadata, separate from verified claim references."""

    kind: str
    terms: tuple[str, ...]
    axiom_id: str
    revision: str

    def __post_init__(self) -> None:
        _text(self.kind, 'constraint kind')
        _text(self.axiom_id, 'axiom ID')
        _text(self.revision, 'ontology revision')
        if not isinstance(self.terms, tuple) or not self.terms:
            raise ReasoningError('expected constraint terms')
        for term in self.terms:
            _text(term, 'constraint term')


@dataclass(frozen=True)
class Conflict:
    violation: Violation
    supports: tuple[ClaimSupport, ...]
    truncated: bool
    axiom: AxiomRef | None


@dataclass(frozen=True)
class ConflictReport:
    provenance: ReadViewProvenance
    world: str
    selection: ClaimSelection
    suite_digest: str
    conflicts: tuple[Conflict, ...]
    truncated: bool


def _axiom_index(suite, refs, revision):
    constraints = {('disjoint-members', pair) for pair in suite.disjoint}
    constraints.update(('disjoint-properties', pair) for pair in suite.disjoint_properties)
    constraints.update(('reflexive-loop', (p,)) for p in suite.irreflexive)
    constraints.update(('functional-conflict', (p,)) for p in suite.functional)
    index = {}
    for ref in refs:
        if not isinstance(ref, AxiomRef) or ref.revision != revision:
            raise ProvenanceMismatchError('expected matching ontology revision')
        key = (ref.kind, ref.terms)
        if key not in constraints or key in index:
            raise ReasoningError('unmatched or duplicate axiom binding')
        index[key] = ref
    return index


def validate_point(view: GraphReadView, suite: ValidationSuite, *, world: str,
                   selection: ClaimSelection, limits: ReasoningLimits,
                   expected_provenance: ReadViewProvenance,
                   axioms: tuple[AxiomRef, ...] = (), ontology_revision: str | None = None,
                   max_supports_per_fact: int = 8, max_violations: int = 1000,
                   source_limits: ClaimSourceLimits = ClaimSourceLimits(),
                   cancel: Callable[[], bool] | None = None) -> ConflictReport:
    """Select both signs from the view. Axiom references are supplied, not authenticated."""
    if not isinstance(suite, ValidationSuite) or suite.denials:
        raise ReasoningError('supply a ValidationSuite without external denials')
    if type(max_supports_per_fact) is not int or max_supports_per_fact < 1:
        raise ReasoningError('expected a positive per-fact support limit')
    index = _axiom_index(suite, axioms, ontology_revision)
    with _point_source(view, world, selection, limits, source_limits, cancel) as source:
        if source.provenance != expected_provenance:
            raise ProvenanceMismatchError('unexpected validation view')
        evidence = _point_evidence(source, limits, source_limits, cancel)
        report = _report(evidence, suite, index, max_violations, max_supports_per_fact, cancel)
        check_cancelled(cancel)
        source.verify_source()
        return report


def _report(evidence, suite, index, max_violations, max_supports_per_fact, cancel):
    refs = defaultdict(list)
    for support in evidence.supports:
        refs[support.fact].append(support)
    positive = sorted((f for f in refs if isinstance(f, TypedFact)), key=_sort_key)
    # Only denials matching an assertion can produce a conflict.
    denials = tuple(d for f in positive if (d := Denial(f.predicate, f.values)) in refs)
    scoped = replace(suite, denials=denials)
    report = validate(positive, scoped, max_violations=max_violations, cancel=cancel)
    conflicts = []
    for violation in report.violations:
        check_cancelled(cancel)
        first = violation.facts[0]
        keys = list(violation.facts)
        terms = (first.predicate,)
        if violation.kind == 'denied-positive':
            keys.append(Denial(first.predicate, first.values))
        elif violation.kind == 'disjoint-members':
            terms = tuple(sorted(f.values[1] for f in keys))
        elif violation.kind == 'disjoint-properties':
            terms = tuple(sorted(f.predicate for f in keys))
        supports = tuple(s for key in keys for s in refs[key][:max_supports_per_fact])
        truncated = any(len(refs[key]) > max_supports_per_fact for key in keys)
        conflicts.append(Conflict(violation, supports, truncated, index.get((violation.kind, terms))))
    return ConflictReport(evidence.provenance, evidence.world, evidence.selection, scoped.digest,
                          tuple(conflicts), report.truncated)
