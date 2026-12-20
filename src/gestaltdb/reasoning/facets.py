"""Bounded numeric range validation and interval-duration/gap filter facets.

This module implements the gated ``datatype-facets`` and
``interval-duration-facets`` constructs from :mod:`gestaltdb.reasoning.profiles`.

Termination & bounds contract:

- Every filter predicate (:class:`IntervalDurationFilter`,
  :class:`IntervalGapFilter`, :class:`NumericDeltaFilter`) is **filter-only**
  (non-generating): every variable it references must already be bound by a
  relational rule body atom, and no fresh values are ever invented in rule
  heads. Therefore fixpoint evaluation over any finite input remains strictly
  finite and terminating.
- All comparisons are kind-strict (``integer`` with ``integer``, ``float``
  with ``float``, ``instant`` with ``instant``; ``NaN`` and cross-kind operands
  never match, never coerce silently, and never raise during evaluation).
- Validation (:class:`NumericRangeFacet`, :func:`validate_facets`) is read-only
  and scoped to declared ``closed_classes``; open-world absence stays silent.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal as TypingLiteral

from .model import ReasoningError, Variable, _text, check_cancelled
from .terms import Literal

if TYPE_CHECKING:
    from .typed import Comparison, TypedFact

_VALID_OPS = ("==", "!=", "<", "<=", ">", ">=")
_NUMERIC_KINDS = ("integer", "float", "instant")
_VALID_OP_TYPE = TypingLiteral["==", "!=", "<", "<=", ">", ">="]


def _is_finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def _check_op(op: object) -> str:
    if not isinstance(op, str) or op not in _VALID_OPS:
        raise ReasoningError(f"facet comparison op must be one of {_VALID_OPS}, got {op!r}")
    return op


def _check_operand(value: object, name: str) -> Variable | Literal:
    if isinstance(value, Variable):
        return value
    if isinstance(value, Literal):
        if value.kind not in _NUMERIC_KINDS:
            raise ReasoningError(f"facet {name} literal must be integer, float, or instant")
        if value.kind == "float" and not _is_finite(value.value):
            raise ReasoningError(f"facet {name} float literal must be finite")
        return value
    raise ReasoningError(f"facet {name} must be a Variable or numeric/instant Literal")


def _encode_operand(term: Variable | Literal) -> list[object]:
    if isinstance(term, Variable):
        return ["variable", term.name]
    return ["literal", term.kind, term.lexical]


def _resolve_numeric(term: Variable | Literal, bindings: Mapping[Variable, object]) -> Literal | None:
    resolved = bindings.get(term, term) if isinstance(term, Variable) else term
    if isinstance(resolved, Variable):
        raise ReasoningError("facet filter evaluated with unbound variables")
    if not isinstance(resolved, Literal) or resolved.kind not in _NUMERIC_KINDS:
        return None
    if resolved.kind == "float" and not _is_finite(resolved.value):
        return None
    return resolved


def _apply_op(op: str, lhs: int | float, rhs: int | float) -> bool:
    if op == "==":
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    if op == "<":
        return lhs < rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">":
        return lhs > rhs
    return lhs >= rhs


class FacetFilter:
    """Base class for bounded, non-generating facet filters in typed Datalog rules."""

    @property
    def variables(self) -> frozenset[Variable]:
        raise NotImplementedError

    def holds(self, bindings: Mapping[Variable, object]) -> bool:
        raise NotImplementedError

    def ground(self, bindings: Mapping[Variable, object]) -> FacetFilter:
        raise NotImplementedError

    def digest_payload(self) -> list[object]:
        raise NotImplementedError


@dataclass(frozen=True)
class IntervalDurationFilter(FacetFilter):
    """Filter-only check ``(end - start) <op> threshold`` over bound interval endpoints.

    Inverted intervals (``end < start``) and cross-kind operands fail the match
    (return ``False``) rather than raising or coercing.
    """

    start: Variable | Literal
    end: Variable | Literal
    op: str
    threshold: Variable | Literal

    def __post_init__(self) -> None:
        _check_operand(self.start, "start")
        _check_operand(self.end, "end")
        _check_op(self.op)
        _check_operand(self.threshold, "threshold")

    @property
    def variables(self) -> frozenset[Variable]:
        return frozenset(
            term for term in (self.start, self.end, self.threshold) if isinstance(term, Variable)
        )

    def holds(self, bindings: Mapping[Variable, object]) -> bool:
        s = _resolve_numeric(self.start, bindings)
        e = _resolve_numeric(self.end, bindings)
        t = _resolve_numeric(self.threshold, bindings)
        if s is None or e is None or t is None:
            return False
        # Endpoints must match kind; instant durations accept instant or integer microsecond thresholds.
        if s.kind != e.kind:
            return False
        if s.kind == "instant":
            if t.kind not in ("instant", "integer"):
                return False
        elif t.kind != s.kind:
            return False
        duration = e.value - s.value
        if duration < 0:
            return False
        return _apply_op(self.op, duration, t.value)

    def ground(self, bindings: Mapping[Variable, object]) -> IntervalDurationFilter:
        return IntervalDurationFilter(
            bindings[self.start] if isinstance(self.start, Variable) else self.start,  # type: ignore[arg-type]
            bindings[self.end] if isinstance(self.end, Variable) else self.end,  # type: ignore[arg-type]
            self.op,
            bindings[self.threshold] if isinstance(self.threshold, Variable) else self.threshold,  # type: ignore[arg-type]
        )

    def digest_payload(self) -> list[object]:
        return [
            "interval-duration",
            self.op,
            _encode_operand(self.start),
            _encode_operand(self.end),
            _encode_operand(self.threshold),
        ]


@dataclass(frozen=True)
class IntervalGapFilter(FacetFilter):
    """Filter-only check ``gap_between([s1, e1), [s2, e2)) <op> threshold``.

    ``gap_between`` equals ``max(0, s2 - e1, s1 - e2)``: overlapping or
    touching intervals have gap ``0``; disjoint intervals have positive distance
    between their nearest endpoints. Inverted intervals (``e1 < s1`` or
    ``e2 < s2``) fail the match cleanly.
    """

    start1: Variable | Literal
    end1: Variable | Literal
    start2: Variable | Literal
    end2: Variable | Literal
    op: str
    threshold: Variable | Literal

    def __post_init__(self) -> None:
        _check_operand(self.start1, "start1")
        _check_operand(self.end1, "end1")
        _check_operand(self.start2, "start2")
        _check_operand(self.end2, "end2")
        _check_op(self.op)
        _check_operand(self.threshold, "threshold")

    @property
    def variables(self) -> frozenset[Variable]:
        return frozenset(
            term
            for term in (self.start1, self.end1, self.start2, self.end2, self.threshold)
            if isinstance(term, Variable)
        )

    def holds(self, bindings: Mapping[Variable, object]) -> bool:
        s1 = _resolve_numeric(self.start1, bindings)
        e1 = _resolve_numeric(self.end1, bindings)
        s2 = _resolve_numeric(self.start2, bindings)
        e2 = _resolve_numeric(self.end2, bindings)
        t = _resolve_numeric(self.threshold, bindings)
        if s1 is None or e1 is None or s2 is None or e2 is None or t is None:
            return False
        if len({s1.kind, e1.kind, s2.kind, e2.kind}) != 1:
            return False
        if s1.kind == "instant":
            if t.kind not in ("instant", "integer"):
                return False
        elif t.kind != s1.kind:
            return False
        if e1.value < s1.value or e2.value < s2.value:
            return False
        gap = max(0, s2.value - e1.value, s1.value - e2.value)
        return _apply_op(self.op, gap, t.value)

    def ground(self, bindings: Mapping[Variable, object]) -> IntervalGapFilter:
        return IntervalGapFilter(
            bindings[self.start1] if isinstance(self.start1, Variable) else self.start1,  # type: ignore[arg-type]
            bindings[self.end1] if isinstance(self.end1, Variable) else self.end1,  # type: ignore[arg-type]
            bindings[self.start2] if isinstance(self.start2, Variable) else self.start2,  # type: ignore[arg-type]
            bindings[self.end2] if isinstance(self.end2, Variable) else self.end2,  # type: ignore[arg-type]
            self.op,
            bindings[self.threshold] if isinstance(self.threshold, Variable) else self.threshold,  # type: ignore[arg-type]
        )

    def digest_payload(self) -> list[object]:
        return [
            "interval-gap",
            self.op,
            _encode_operand(self.start1),
            _encode_operand(self.end1),
            _encode_operand(self.start2),
            _encode_operand(self.end2),
            _encode_operand(self.threshold),
        ]


@dataclass(frozen=True)
class NumericDeltaFilter(FacetFilter):
    """Filter-only check ``abs(left - right) <op> threshold`` (or signed ``left - right``)."""

    left: Variable | Literal
    right: Variable | Literal
    op: str
    threshold: Variable | Literal
    absolute: bool = True

    def __post_init__(self) -> None:
        _check_operand(self.left, "left")
        _check_operand(self.right, "right")
        _check_op(self.op)
        _check_operand(self.threshold, "threshold")
        if not isinstance(self.absolute, bool):
            raise ReasoningError("absolute must be a bool")

    @property
    def variables(self) -> frozenset[Variable]:
        return frozenset(
            term for term in (self.left, self.right, self.threshold) if isinstance(term, Variable)
        )

    def holds(self, bindings: Mapping[Variable, object]) -> bool:
        lv = _resolve_numeric(self.left, bindings)
        rv = _resolve_numeric(self.right, bindings)
        tv = _resolve_numeric(self.threshold, bindings)
        if lv is None or rv is None or tv is None:
            return False
        if lv.kind != rv.kind:
            return False
        if lv.kind == "instant":
            if tv.kind not in ("instant", "integer"):
                return False
        elif tv.kind != lv.kind:
            return False
        diff = lv.value - rv.value
        if self.absolute:
            diff = abs(diff)
        return _apply_op(self.op, diff, tv.value)

    def ground(self, bindings: Mapping[Variable, object]) -> NumericDeltaFilter:
        return NumericDeltaFilter(
            bindings[self.left] if isinstance(self.left, Variable) else self.left,  # type: ignore[arg-type]
            bindings[self.right] if isinstance(self.right, Variable) else self.right,  # type: ignore[arg-type]
            self.op,
            bindings[self.threshold] if isinstance(self.threshold, Variable) else self.threshold,  # type: ignore[arg-type]
            absolute=self.absolute,
        )

    def digest_payload(self) -> list[object]:
        return [
            "numeric-delta",
            self.op,
            self.absolute,
            _encode_operand(self.left),
            _encode_operand(self.right),
            _encode_operand(self.threshold),
        ]


RuleFilter = "Comparison | FacetFilter"


def ground_filter(item: "Comparison | FacetFilter", bindings: Mapping[Variable, object]) -> "Comparison | FacetFilter":
    """Substitute bound values into one ``Comparison`` or ``FacetFilter``."""
    from .typed import Comparison

    if isinstance(item, Comparison):
        return Comparison(
            item.op,
            bindings.get(item.left, item.left) if isinstance(item.left, Variable) else item.left,  # type: ignore[arg-type]
            bindings.get(item.right, item.right) if isinstance(item.right, Variable) else item.right,  # type: ignore[arg-type]
        )
    return item.ground(bindings)


# ---------------------------------------------------------------------------
# Bounded numeric/instant datatype-facet validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NumericRangeFacet:
    """Bounded numeric/instant range constraint on a closed class's property values."""

    class_name: str
    predicate: str
    kind: str
    min_value: Literal | None = None
    max_value: Literal | None = None
    include_min: bool = True
    include_max: bool = True

    def __post_init__(self) -> None:
        _text(self.class_name, "facet class_name")
        _text(self.predicate, "facet predicate")
        if self.kind not in _NUMERIC_KINDS:
            raise ReasoningError(f"numeric range facet kind must be one of {_NUMERIC_KINDS}")
        if not isinstance(self.include_min, bool) or not isinstance(self.include_max, bool):
            raise ReasoningError("facet inclusivity flags must be bool")
        if self.min_value is None and self.max_value is None:
            raise ReasoningError("numeric range facet requires min_value, max_value, or both")
        for label, bound in (("min_value", self.min_value), ("max_value", self.max_value)):
            if bound is None:
                continue
            if not isinstance(bound, Literal) or bound.kind != self.kind:
                raise ReasoningError(f"facet {label} must be a Literal of kind {self.kind!r}")
            if bound.kind == "float" and not _is_finite(bound.value):
                raise ReasoningError(f"facet {label} must be finite")
        if self.min_value is not None and self.max_value is not None:
            if self.min_value.value > self.max_value.value or (
                self.min_value.value == self.max_value.value
                and not (self.include_min and self.include_max)
            ):
                raise ReasoningError("numeric range facet bounds are empty or inverted")

    def admits(self, value: object) -> bool:
        if not isinstance(value, Literal) or value.kind != self.kind:
            return False
        if value.kind == "float" and not _is_finite(value.value):
            return False
        if self.min_value is not None:
            if value.value < self.min_value.value or (
                value.value == self.min_value.value and not self.include_min
            ):
                return False
        if self.max_value is not None:
            if value.value > self.max_value.value or (
                value.value == self.max_value.value and not self.include_max
            ):
                return False
        return True


@dataclass(frozen=True)
class FacetViolation:
    """One deterministic datatype-facet validation violation with exact fact evidence."""

    entity: str
    class_name: str
    predicate: str
    reason: str
    evidence: tuple[TypedFact, ...]


@dataclass(frozen=True)
class FacetValidationReport:
    """Read-only result of validating bounded datatype facets over a finite fact set."""

    violations: tuple[FacetViolation, ...]
    checked_facts: int

    @property
    def valid(self) -> bool:
        return not self.violations


def validate_facets(
    facts: Iterable["TypedFact"],
    facets: Iterable[NumericRangeFacet],
    *,
    closed_classes: Iterable[str],
    membership_predicate: str = "type",
    max_violations: int = 10_000,
    cancel=None,
) -> FacetValidationReport:
    """Validate declared numeric/instant range facets over explicitly closed classes."""
    from .typed import TypedFact, _sort_key

    _text(membership_predicate, "membership_predicate")
    if isinstance(max_violations, bool) or not isinstance(max_violations, int) or max_violations < 1:
        raise ReasoningError("max_violations must be a positive integer")
    closed = frozenset(_text(name, "closed class") for name in closed_classes)
    facet_list = tuple(facets)
    if not all(isinstance(item, NumericRangeFacet) for item in facet_list):
        raise ReasoningError("facets must contain only NumericRangeFacet values")
    fact_list = tuple(sorted(set(facts), key=_sort_key))
    if not all(isinstance(item, TypedFact) for item in fact_list):
        raise ReasoningError("facts must contain only TypedFact values")

    memberships: dict[str, set[str]] = {}
    for fact in fact_list:
        check_cancelled(cancel)
        if (
            fact.predicate == membership_predicate
            and len(fact.values) == 2
            and isinstance(fact.values[0], str)
            and isinstance(fact.values[1], str)
            and fact.values[1] in closed
        ):
            memberships.setdefault(fact.values[0], set()).add(fact.values[1])

    by_predicate: dict[str, list[NumericRangeFacet]] = {}
    for facet in facet_list:
        if facet.class_name in closed:
            by_predicate.setdefault(facet.predicate, []).append(facet)

    violations: list[FacetViolation] = []
    checked = 0
    for fact in fact_list:
        check_cancelled(cancel)
        applicable = by_predicate.get(fact.predicate)
        if not applicable or len(fact.values) < 2 or not isinstance(fact.values[0], str):
            continue
        entity = fact.values[0]
        entity_classes = memberships.get(entity)
        if not entity_classes:
            continue
        for facet in applicable:
            if facet.class_name not in entity_classes:
                continue
            checked += 1
            for val in fact.values[1:]:
                if not facet.admits(val):
                    violations.append(FacetViolation(
                        entity=entity,
                        class_name=facet.class_name,
                        predicate=facet.predicate,
                        reason=f"value {val!r} violates {facet.kind} range facet",
                        evidence=(fact,),
                    ))
                    if len(violations) >= max_violations:
                        return FacetValidationReport(tuple(violations), checked)
                    break
    return FacetValidationReport(tuple(violations), checked)


__all__ = [
    "FacetFilter",
    "FacetValidationReport",
    "FacetViolation",
    "IntervalDurationFilter",
    "IntervalGapFilter",
    "NumericDeltaFilter",
    "NumericRangeFacet",
    "RuleFilter",
    "ground_filter",
    "validate_facets",
]
