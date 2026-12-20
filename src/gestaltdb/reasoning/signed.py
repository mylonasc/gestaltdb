"""Explicitly denied inputs for the typed positive fixpoint engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Callable, Iterable

from .facets import FacetFilter
from .model import ReasoningError, ReasoningLimits, check_cancelled
from .typed import Comparison, GenericEngine, GenericProgram, GenericRule, TypedAtom, TypedFact
from .typed_results import GenericResult
from .validation import Denial


@dataclass(frozen=True)
class Denied:
    """A binding premise matched only by explicitly supplied ground denials."""

    atom: TypedAtom

    def __post_init__(self) -> None:
        if not isinstance(self.atom, TypedAtom):
            raise ReasoningError('Denied requires a TypedAtom')


def _encode(atom: TypedAtom, denied: bool) -> TypedAtom:
    # Encode *every* predicate, including heads and user names starting with +/-.
    if not isinstance(atom, TypedAtom) or not isinstance(atom.predicate, str):
        raise ReasoningError('signed rules require constant relational predicates')
    return TypedAtom(('-' if denied else '+') + atom.predicate, atom.args)


@dataclass(frozen=True)
class SignedRule:
    rule_id: str
    body: tuple[TypedAtom | Denied, ...]
    head: TypedAtom
    filters: tuple[Comparison | FacetFilter, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.body, (list, tuple)):
            raise ReasoningError('expected signed body atoms')
        object.__setattr__(self, 'body', tuple(self.body))
        object.__setattr__(self, 'filters', self._lower().filters)

    def _lower(self) -> GenericRule:
        body = tuple(_encode(a.atom, True) if isinstance(a, Denied) else _encode(a, False)
                     for a in self.body)
        return GenericRule(self.rule_id, body, self.filters, _encode(self.head, False))


@dataclass(frozen=True)
class SignedProgram:
    rules: tuple[SignedRule, ...]
    _compiled: GenericProgram = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.rules, (tuple, list)) or not all(isinstance(r, SignedRule) for r in self.rules):
            raise ReasoningError('expected SignedRule values')
        object.__setattr__(self, 'rules', tuple(self.rules))
        object.__setattr__(self, '_compiled', GenericProgram(tuple(r._lower() for r in self.rules)))

    @property
    def digest(self) -> str:
        return 'sha256:' + sha256(('signed-typed-v1:' + self._compiled.digest).encode()).hexdigest()


def _decode(fact: TypedFact) -> TypedFact | Denial:
    cls = Denial if fact.predicate.startswith('-') else TypedFact
    return cls(fact.predicate[1:], fact.values)


@dataclass(frozen=True)
class SignedWitness:
    fact: TypedFact | Denial
    rule_id: str | None
    premises: tuple[TypedFact | Denial, ...]
    comparisons: tuple[Comparison | FacetFilter, ...]


@dataclass(frozen=True)
class SignedExplanation:
    nodes: tuple[SignedWitness, ...]
    truncated: bool


@dataclass(frozen=True)
class SignedResult:
    facts: tuple[TypedFact, ...]
    program_digest: str
    _result: GenericResult = field(repr=False)

    def explain(self, fact: TypedFact, *, max_nodes: int = 1000) -> SignedExplanation:
        if not isinstance(fact, TypedFact) or self._result.proofs is None:
            raise ReasoningError('supply a TypedFact and enable proof collection')
        trace = self._result.proofs.explain(TypedFact('+' + fact.predicate, fact.values), max_nodes=max_nodes)
        return SignedExplanation(tuple(SignedWitness(
            _decode(node.fact), node.rule.rule_id if node.rule else None,
            tuple(map(_decode, node.premises)), node.comparisons,
        ) for node in trace.nodes), trace.truncated)


def evaluate_signed(program: SignedProgram, inputs: Iterable[TypedFact | Denial], *,
                    limits: ReasoningLimits, collect_proofs: bool = True,
                    cancel: Callable[[], bool] | None = None) -> SignedResult:
    """Evaluate signed inputs; only positive facts and conclusions enter the answer."""
    if not isinstance(program, SignedProgram):
        raise ReasoningError('expected a SignedProgram')

    def encoded():
        for item in inputs:
            if not isinstance(item, (TypedFact, Denial)):
                raise ReasoningError('expected a TypedFact or Denial')
            yield TypedFact(('-' if isinstance(item, Denial) else '+') + item.predicate, item.values)

    result = GenericEngine().evaluate(program._compiled, encoded(), limits=limits,
                                      collect_proofs=collect_proofs, cancel=cancel)
    check_cancelled(cancel)
    return SignedResult(tuple(TypedFact(f.predicate[1:], f.values) for f in result.facts
                              if f.predicate.startswith('+')), program.digest, result)
