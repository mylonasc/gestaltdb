"""Local object-property identity resolution over a bounded fact set."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from .equality import (CanonicalMapping, DifferentFrom, EqualityScope, FunctionalProperty,
                       SameAs, canonicalize)
from .model import ReasoningError, ReasoningLimitError, _text, check_cancelled
from .typed import TypedFact, _sort_key


@dataclass(frozen=True)
class InverseFunctionalProperty:
    property: str

    def __post_init__(self):
        _text(self.property, 'property')


Declaration = FunctionalProperty | InverseFunctionalProperty


@dataclass(frozen=True)
class Match:
    declaration: Declaration
    link: SameAs
    premises: tuple[TypedFact, ...]
    round: int


@dataclass(frozen=True)
class Resolution:
    mapping: CanonicalMapping
    matches: tuple[Match, ...]
    inferred: bool


def _pair(fact):
    if len(fact.values) != 2 or not all(isinstance(v, str) for v in fact.values):
        raise ReasoningError('identity properties require two entity arguments')
    return fact.values


def _matches(declaration, facts, rep, tick):
    inverse = isinstance(declaration, InverseFunctionalProperty)
    groups = {}
    for fact in facts:
        tick()
        if fact.predicate != declaration.property:
            continue
        left, right = _pair(fact)
        key, member = (right, left) if inverse else (left, right)
        groups.setdefault(rep[key], {}).setdefault(rep[member], fact)
    # A star witnesses each group without emitting all quadratic pairs.
    for group in groups.values():
        first = min(group)
        for other in sorted(group):
            if first != other:
                yield SameAs(first, other), (group[first], group[other])


def resolve(facts: Iterable[TypedFact], declarations: Iterable[Declaration], *,
            scope: EqualityScope, links: Iterable[SameAs | DifferentFrom] = (),
            infer: bool = False, max_work: int = 1_000_000, max_entities: int = 100_000,
            cancel: Callable[[], bool] | None = None) -> Resolution:
    """Report matches, or explicitly infer until no classes change. Rebuild after removal."""
    if type(infer) is not bool or type(max_work) is not int or max_work < 1:
        raise ReasoningError('expected bool infer and positive max_work')
    remaining = max_work

    def tick():
        nonlocal remaining
        check_cancelled(cancel)
        remaining -= 1
        if remaining < 0:
            raise ReasoningLimitError('identity exceeded max_work')

    def checked(items, kinds):
        for item in items:
            tick()
            if not isinstance(item, kinds):
                raise ReasoningError('invalid identity input')
            yield item

    rows = sorted(set(checked(facts, TypedFact)), key=_sort_key)
    rules = sorted(set(checked(declarations, Declaration)), key=repr)
    edges = set(checked(links, SameAs | DifferentFrom))
    witnesses = []
    step = 0
    while True:
        step += 1
        mapping = canonicalize(rows, edges, scope=scope, cancel=cancel, max_entities=max_entities)
        rep = {member: root for root, members in mapping.classes for member in members}
        found = []
        for rule in rules:
            for link, premises in _matches(rule, rows, rep, tick):
                tick()
                found.append(Match(rule, link, premises, step))
        witnesses.extend(found)
        if not infer or not found:
            return Resolution(mapping, tuple(witnesses), infer)
        edges.update(match.link for match in found)
