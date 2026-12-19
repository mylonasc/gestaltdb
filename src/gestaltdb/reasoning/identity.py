"""Local object-property identity resolution over a bounded fact set."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from .equality import (CanonicalMapping, DifferentFrom, EqualityScope, FunctionalProperty,
                       SameAs, _canonicalize)
from .model import ReasoningError, ReasoningLimitError, _text, check_cancelled
from .typed import TypedFact, _sort_key
from .structural import CardinalityBound


@dataclass(frozen=True)
class InverseFunctionalProperty:
    property: str

    def __post_init__(self):
        _text(self.property, 'property')


@dataclass(frozen=True)
class HasKey:
    """Named members sharing at least one entity value per key component."""

    class_name: str
    properties: tuple[str, ...]
    membership: str = 'type'

    def __post_init__(self):
        _text(self.class_name, 'class')
        _text(self.membership, 'membership')
        if not isinstance(self.properties, (tuple, list)) or not 1 <= len(self.properties) <= 64:
            raise ReasoningError('expected 1..64 key properties')
        for p in self.properties:
            _text(p, 'key property')
        if self.membership in self.properties or len(set(self.properties)) != len(self.properties):
            raise ReasoningError('expected distinct non-membership key properties')
        object.__setattr__(self, 'properties', tuple(sorted(self.properties)))


Declaration = FunctionalProperty | InverseFunctionalProperty | HasKey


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


def _keys(rule, facts, rep, tick):
    members = {}
    components = {p: {} for p in rule.properties}
    for fact in facts:
        tick()
        if fact.predicate == rule.membership:
            entity, name = _pair(fact)
            if name == rule.class_name:
                members.setdefault(rep[entity], fact)
        elif fact.predicate in components:
            entity, value = _pair(fact)
            bucket = components[fact.predicate].setdefault(rep[entity], {})
            bucket.setdefault(rep[value], fact)
    # Generate pairs on one component and test the rest, without a value product.
    buckets = {}
    for entity in sorted(members):
        for value in components[rule.properties[0]].get(entity, {}):
            tick()
            buckets.setdefault(value, []).append(entity)
    seen = set()
    for group in buckets.values():
        for i, a in enumerate(group):
            for j in range(i + 1, len(group)):
                tick()
                b = group[j]
                if (a,b) in seen:
                    continue
                evidence = [members[a], members[b]]
                for index in components.values():
                    tick()
                    left, right = index.get(a, {}), index.get(b, {})
                    for v in left:
                        tick()
                        if v in right:
                            evidence.extend((left[v], right[v]))
                            break
                    else:
                        break
                else:
                    seen.add((a,b))
                    yield SameAs(a,b), tuple(evidence)


def _matches(declaration, facts, rep, tick):
    if isinstance(declaration, HasKey):
        yield from _keys(declaration, facts, rep, tick)
        return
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

    def tick(cost=1):
        nonlocal remaining
        check_cancelled(cancel)
        remaining -= cost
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
        mapping = _canonicalize(rows, edges, scope=scope, cancel=cancel,
                                max_entities=max_entities, charge=tick)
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


@dataclass(frozen=True)
class FillerCount:
    subject: str
    count: int
    violated: bool
    evidence: tuple[TypedFact, ...]


def count_fillers(facts: Iterable[TypedFact], bound: CardinalityBound, mapping: CanonicalMapping,
                  *, scope: EqualityScope, closed_classes: tuple[str, ...], membership: str = 'type',
                  max_rows: int = 100_000, cancel=None) -> tuple[FillerCount, ...]:
    """Observed distinct fillers for explicitly complete class members, modulo known aliases."""
    if not isinstance(mapping, CanonicalMapping) or scope != mapping.scope:
        raise ReasoningError('equality scope mismatch')
    if not isinstance(bound, CardinalityBound) or not isinstance(closed_classes, (tuple, list)) or bound.class_name not in closed_classes:
        raise ReasoningError('explicit closed class required')
    _text(membership, 'membership')
    if membership == bound.predicate or type(max_rows) is not int or max_rows < 1:
        raise ReasoningError('invalid count policy')
    rep = {m: r for r, members in mapping.classes for m in members}
    members, values, evidence = set(), {}, {}
    for i, f in enumerate(facts):
        check_cancelled(cancel)
        if i >= max_rows:
            raise ReasoningLimitError('count exceeded max_rows')
        if not isinstance(f, TypedFact):
            raise ReasoningError('expected TypedFact')
        if f.predicate not in (membership, bound.predicate):
            continue
        if len(f.values) != 2 or not isinstance(f.values[0], str):
            raise ReasoningError('expected binary property with an entity subject')
        subject, value = f.values
        root = rep.get(subject, subject)
        if f.predicate == membership:
            if value != bound.class_name:
                continue
            members.add(root)
        else:
            values.setdefault(root, set()).add(rep.get(value, value) if isinstance(value, str) else value)
        evidence.setdefault(root, set()).add(f)
    results = []
    for root in sorted(members):
        n = len(values.get(root, ()))
        bad = n < bound.min_count or (bound.max_count is not None and n > bound.max_count)
        results.append(FillerCount(root, n, bad, tuple(sorted(evidence[root], key=_sort_key))))
    return tuple(results)
