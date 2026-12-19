"""Immutable, canonical ontology values with no database or temporal coupling."""

from __future__ import annotations

from dataclasses import dataclass, fields
import hashlib
import json
from typing import ClassVar

from ..reasoning.model import ReasoningError, _text


PROFILE = "gestalt-core-v1"
TYPE_PREDICATE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


class OntologyError(ReasoningError):
    """Invalid or unsupported content in the selected ontology fragment."""


def _identifier(value: object, name: str) -> str:
    try:
        return _text(value, name)
    except ReasoningError as exc:
        raise OntologyError(str(exc)) from exc


def _digest(payload: object) -> str:
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class _Axiom:
    _property_fields: ClassVar[tuple[str, ...]] = ()
    _symmetric: ClassVar[bool] = False

    def __post_init__(self) -> None:
        for field in fields(self):
            _identifier(getattr(self, field.name), field.name)
        for name in self._property_fields:
            if getattr(self, name) == TYPE_PREDICATE:
                raise OntologyError("rdf:type is reserved for class membership")
        if self._symmetric and self.left > self.right:
            left, right = self.left, self.right
            object.__setattr__(self, "left", right)
            object.__setattr__(self, "right", left)

    def _signature(self) -> list[str]:
        return [type(self).__name__, *(getattr(self, field.name) for field in fields(self))]

    @property
    def axiom_id(self) -> str:
        """Content identity, shared when the same axiom occurs in two ontologies."""
        return _digest(["gestaltdb-axiom-v1", self._signature()])


@dataclass(frozen=True)
class SubClassOf(_Axiom):
    subclass: str
    superclass: str


@dataclass(frozen=True)
class SubPropertyOf(_Axiom):
    subproperty: str
    superproperty: str
    _property_fields: ClassVar[tuple[str, ...]] = ("subproperty", "superproperty")


@dataclass(frozen=True)
class EquivalentClasses(_Axiom):
    left: str
    right: str
    _symmetric: ClassVar[bool] = True


@dataclass(frozen=True)
class EquivalentProperties(_Axiom):
    left: str
    right: str
    _property_fields: ClassVar[tuple[str, ...]] = ("left", "right")
    _symmetric: ClassVar[bool] = True


@dataclass(frozen=True)
class Domain(_Axiom):
    property: str
    class_id: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class Range(_Axiom):
    property: str
    class_id: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class InverseOf(_Axiom):
    left: str
    right: str
    _property_fields: ClassVar[tuple[str, ...]] = ("left", "right")
    _symmetric: ClassVar[bool] = True


@dataclass(frozen=True)
class Symmetric(_Axiom):
    property: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class Transitive(_Axiom):
    property: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class PropertyChain(_Axiom):
    """Typed role composition: ``result(X, Z) :- first(X, Y), second(Y, Z)``."""

    first: str
    second: str
    result: str
    _property_fields: ClassVar[tuple[str, ...]] = ("first", "second", "result")


@dataclass(frozen=True)
class PropertyChainN(_Axiom):
    """Ordered role composition of 2..8 links, in declaration order.

    ``PropertyChainN((p1, ..., pn), r)`` compiles to
    ``r(X0, Xn) :- p1(X0, X1), ..., pn(X(n-1), Xn)`` with fresh intermediate
    variables. Step order is significant and repetition is allowed; the legacy
    two-link ``PropertyChain`` value keeps its own identity.
    """

    steps: tuple[str, ...]
    result: str

    def __post_init__(self) -> None:
        if not isinstance(self.steps, (tuple, list)):
            raise OntologyError("chain steps must be a tuple or list")
        if not 2 <= len(self.steps) <= 8:
            raise OntologyError("chain steps must contain between 2 and 8 properties")
        for step in self.steps:
            _identifier(step, "step")
            if step == TYPE_PREDICATE:
                raise OntologyError("rdf:type is reserved for class membership")
        _identifier(self.result, "result")
        if self.result == TYPE_PREDICATE:
            raise OntologyError("rdf:type is reserved for class membership")
        object.__setattr__(self, "steps", tuple(self.steps))


@dataclass(frozen=True)
class IntersectionSubClassOf(_Axiom):
    """Named conjunction on the left: members share one Horn-safe implication.

    Members are deduplicated and canonically sorted; the axiom identity does
    not depend on declaration order or repetition.
    """

    members: tuple[str, ...]
    superclass: str

    def __post_init__(self) -> None:
        if not isinstance(self.members, (tuple, list)) or not self.members:
            raise OntologyError("intersection members must be a non-empty tuple or list")
        for member in self.members:
            _identifier(member, "member")
        _identifier(self.superclass, "superclass")
        object.__setattr__(self, "members", tuple(sorted(set(self.members))))


@dataclass(frozen=True)
class UnionSubClassOf(_Axiom):
    """Named disjunction on the left: each member implies the superclass.

    Only the left (body) position is supported; unions on the right of an
    implication are disjunctive heads outside positive Horn logic.
    """

    members: tuple[str, ...]
    superclass: str

    def __post_init__(self) -> None:
        if not isinstance(self.members, (tuple, list)) or not self.members:
            raise OntologyError("union members must be a non-empty tuple or list")
        for member in self.members:
            _identifier(member, "member")
        _identifier(self.superclass, "superclass")
        object.__setattr__(self, "members", tuple(sorted(set(self.members))))


@dataclass(frozen=True)
class Reflexive(_Axiom):
    """Scoped reflexivity: ``property(X, X)`` for members of ``scope`` only.

    Unscoped (global) reflexivity is not represented: it is unbounded outside
    a finite evaluated domain.
    """

    property: str
    scope: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class _NamedRestriction(_Axiom):
    def __post_init__(self) -> None:
        super().__post_init__()
        for field in fields(self):
            if getattr(self, field.name).startswith((
                '_:', 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
                'http://www.w3.org/2000/01/rdf-schema#', 'http://www.w3.org/2002/07/owl#',
                'http://www.w3.org/2001/XMLSchema#',
            )):
                raise OntologyError(f'{field.name} must be a named non-builtin term')


@dataclass(frozen=True)
class OnlyRestriction(_NamedRestriction):
    """Named allValuesFrom direction: ``T(x,S) AND P(x,y) -> T(y,D)``.

    Classifies existing fillers of members of ``subclass``; it never
    generates a filler for a member that has none.
    """

    subclass: str
    property: str
    filler_class: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class ValueRestriction(_NamedRestriction):
    """Named hasValue direction: ``T(x,S) -> P(x,value)``.

    The value is a named entity constant; literal-typed values stay in the
    typed evaluation layer and are not compiled here.
    """

    subclass: str
    property: str
    value: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class SelfRestriction(_NamedRestriction):
    """Named hasSelf direction: ``T(x,S) -> P(x,x)`` for members of ``scope``."""

    scope: str
    property: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class ClassifyFromValue(_NamedRestriction):
    """Explicit converse of ``ValueRestriction``: ``P(x,value) -> T(x,C)``.

    The reverse classification direction is only active when this axiom is
    declared; a ``ValueRestriction`` never implies it.
    """

    class_id: str
    property: str
    value: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


@dataclass(frozen=True)
class ClassifyFromSelf(_NamedRestriction):
    """Explicit converse of ``SelfRestriction``: ``P(x,x) -> T(x,C)``.

    Only observed self edges classify; an edge between distinct individuals
    never does.
    """

    class_id: str
    property: str
    _property_fields: ClassVar[tuple[str, ...]] = ("property",)


Axiom = (
    SubClassOf | SubPropertyOf | EquivalentClasses | EquivalentProperties |
    Domain | Range | InverseOf | Symmetric | Transitive |
    PropertyChain | PropertyChainN | IntersectionSubClassOf | UnionSubClassOf | Reflexive |
    OnlyRestriction | ValueRestriction | SelfRestriction | ClassifyFromValue | ClassifyFromSelf
)
_SUPPORTED = frozenset({
    SubClassOf, SubPropertyOf, EquivalentClasses, EquivalentProperties,
    Domain, Range, InverseOf, Symmetric, Transitive,
    PropertyChain, PropertyChainN, IntersectionSubClassOf, UnionSubClassOf, Reflexive,
    OnlyRestriction, ValueRestriction, SelfRestriction, ClassifyFromValue, ClassifyFromSelf,
})


@dataclass(frozen=True)
class Ontology:
    """One explicit immutable ontology revision; no clock or import resolution.

    Axiom order and duplicate occurrences do not affect revision identity.
    Ontology identity does participate. This is a structural content revision,
    not equivalence checking between logically equivalent collections of axioms.
    """

    ontology_id: str
    axioms: tuple[Axiom, ...] = ()
    profile: str = PROFILE

    def __post_init__(self) -> None:
        _identifier(self.ontology_id, "ontology_id")
        if self.profile != PROFILE:
            raise OntologyError(f"unsupported ontology profile: {self.profile!r}")
        if not isinstance(self.axioms, (tuple, list)):
            raise OntologyError("axioms must be a tuple or list")
        if not all(type(axiom) in _SUPPORTED for axiom in self.axioms):
            raise OntologyError("unsupported axiom: gestalt-core-v1 accepts only its named axiom values")
        canonical = tuple(sorted(set(self.axioms), key=lambda axiom: axiom._signature()))
        object.__setattr__(self, "axioms", canonical)

    @property
    def revision_id(self) -> str:
        return _digest([
            "gestaltdb-ontology-v1", self.profile, self.ontology_id,
            [axiom._signature() for axiom in self.axioms],
        ])
