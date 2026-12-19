"""Pure compilation from the selected ontology fragment to positive Datalog."""

from __future__ import annotations

from dataclasses import dataclass

from ..reasoning.model import Atom, Program, Rule, Variable
from .model import (
    ClassifyFromSelf, ClassifyFromValue, Domain, EquivalentClasses, EquivalentProperties,
    IntersectionSubClassOf, InverseOf, Ontology, OntologyError, OnlyRestriction, PropertyChain,
    PropertyChainN, Range, Reflexive, SelfRestriction, SubClassOf, SubPropertyOf, Symmetric,
    Transitive, UnionSubClassOf, ValueRestriction, TYPE_PREDICATE, _identifier,
)


@dataclass(frozen=True, order=True)
class RuleOrigin:
    """Exact source axiom for one generated rule, in its containing revision."""

    rule_id: str
    axiom_id: str

    def __post_init__(self) -> None:
        _identifier(self.rule_id, "rule_id")
        _identifier(self.axiom_id, "axiom_id")


@dataclass(frozen=True)
class CompiledOntology:
    """Immutable execution plan and complete rule-to-axiom origin table."""

    ontology: Ontology
    program: Program
    origins: tuple[RuleOrigin, ...]

    def __post_init__(self) -> None:
        if type(self.ontology) is not Ontology:
            raise OntologyError("compiled ontology must contain an Ontology")
        if not isinstance(self.program, Program):
            raise OntologyError("compiled program must be a Program")
        if not isinstance(self.origins, (tuple, list)) or not all(
            isinstance(origin, RuleOrigin) for origin in self.origins
        ):
            raise OntologyError("origins must be a tuple or list of RuleOrigin values")
        origins = tuple(sorted(self.origins))
        if tuple(origin.rule_id for origin in origins) != tuple(rule.rule_id for rule in self.program.rules):
            raise OntologyError("origins must identify each program rule exactly once")
        if {origin.axiom_id for origin in origins} != {axiom.axiom_id for axiom in self.ontology.axioms}:
            raise OntologyError("origins must cover exactly the source ontology's axioms")
        object.__setattr__(self, "origins", origins)

    @property
    def ontology_id(self) -> str:
        return self.ontology.ontology_id

    @property
    def revision_id(self) -> str:
        return self.ontology.revision_id

    @property
    def profile(self) -> str:
        return self.ontology.profile


def compile_ontology(ontology: Ontology) -> CompiledOntology:
    """Compile semantic axioms into a program with exact axiom origins.

    Examples:
        Classify an employee and retain a bounded witness for the conclusion::

            >>> from gestaltdb.ontology import Ontology, SubClassOf, compile_ontology
            >>> from gestaltdb.reasoning.engine import DatalogEngine
            >>> from gestaltdb.reasoning.model import Fact, ReasoningLimits
            >>> from gestaltdb.ontology.model import TYPE_PREDICATE
            >>> compiled = compile_ontology(Ontology("people", [SubClassOf("Employee", "Person")]))
            >>> result = DatalogEngine().evaluate(compiled.program,
            ...     [Fact("alice", TYPE_PREDICATE, "Employee")],
            ...     limits=ReasoningLimits(), collect_proofs=True)
            >>> conclusion = Fact("alice", TYPE_PREDICATE, "Person")
            >>> assert conclusion in result
            >>> assert not result.explain(conclusion).truncated

    Compilation needs no database and does not evaluate facts or modify a rule
    catalog. ``compiled.origins`` connects rules to source axioms; the ontology
    guide documents the selected fragment and explicit graph/claim adapters.
    """
    if type(ontology) is not Ontology:
        raise OntologyError("ontology must be an Ontology")
    rules = []
    origins = []
    x, y, z = Variable("x"), Variable("y"), Variable("z")
    for axiom in ontology.axioms:
        axiom_id = axiom.axiom_id

        def add(body: list[Atom], head: Atom, direction: str = "forward") -> None:
            rule_id = f"ontology:{axiom_id}:{direction}"
            rules.append(Rule(rule_id, body, head))
            origins.append(RuleOrigin(rule_id, axiom_id))

        if isinstance(axiom, SubClassOf):
            add([Atom(x, TYPE_PREDICATE, axiom.subclass)], Atom(x, TYPE_PREDICATE, axiom.superclass))
        elif isinstance(axiom, SubPropertyOf):
            add([Atom(x, axiom.subproperty, y)], Atom(x, axiom.superproperty, y))
        elif isinstance(axiom, EquivalentClasses):
            add([Atom(x, TYPE_PREDICATE, axiom.left)], Atom(x, TYPE_PREDICATE, axiom.right))
            add([Atom(x, TYPE_PREDICATE, axiom.right)], Atom(x, TYPE_PREDICATE, axiom.left), "reverse")
        elif isinstance(axiom, EquivalentProperties):
            add([Atom(x, axiom.left, y)], Atom(x, axiom.right, y))
            add([Atom(x, axiom.right, y)], Atom(x, axiom.left, y), "reverse")
        elif isinstance(axiom, Domain):
            add([Atom(x, axiom.property, y)], Atom(x, TYPE_PREDICATE, axiom.class_id))
        elif isinstance(axiom, Range):
            add([Atom(x, axiom.property, y)], Atom(y, TYPE_PREDICATE, axiom.class_id))
        elif isinstance(axiom, InverseOf):
            add([Atom(x, axiom.left, y)], Atom(y, axiom.right, x))
            add([Atom(x, axiom.right, y)], Atom(y, axiom.left, x), "reverse")
        elif isinstance(axiom, Symmetric):
            add([Atom(x, axiom.property, y)], Atom(y, axiom.property, x))
        elif isinstance(axiom, Transitive):
            add([Atom(x, axiom.property, y), Atom(y, axiom.property, z)], Atom(x, axiom.property, z))
        elif isinstance(axiom, PropertyChain):
            add([Atom(x, axiom.first, y), Atom(y, axiom.second, z)], Atom(x, axiom.result, z))
        elif isinstance(axiom, PropertyChainN):
            variables = [Variable(f"x{index}") for index in range(len(axiom.steps) + 1)]
            add([Atom(variables[index], step, variables[index + 1])
                 for index, step in enumerate(axiom.steps)],
                Atom(variables[0], axiom.result, variables[-1]))
        elif isinstance(axiom, IntersectionSubClassOf):
            add([Atom(x, TYPE_PREDICATE, member) for member in axiom.members],
                Atom(x, TYPE_PREDICATE, axiom.superclass))
        elif isinstance(axiom, UnionSubClassOf):
            for index, member in enumerate(axiom.members):
                add([Atom(x, TYPE_PREDICATE, member)],
                    Atom(x, TYPE_PREDICATE, axiom.superclass), f"union-{index}")
        elif isinstance(axiom, Reflexive):
            add([Atom(x, TYPE_PREDICATE, axiom.scope)], Atom(x, axiom.property, x))
        elif isinstance(axiom, OnlyRestriction):
            add([Atom(x, TYPE_PREDICATE, axiom.subclass), Atom(x, axiom.property, y)],
                Atom(y, TYPE_PREDICATE, axiom.filler_class))
        elif isinstance(axiom, ValueRestriction):
            add([Atom(x, TYPE_PREDICATE, axiom.subclass)], Atom(x, axiom.property, axiom.value))
        elif isinstance(axiom, SelfRestriction):
            add([Atom(x, TYPE_PREDICATE, axiom.scope)], Atom(x, axiom.property, x))
        elif isinstance(axiom, ClassifyFromValue):
            add([Atom(x, axiom.property, axiom.value)], Atom(x, TYPE_PREDICATE, axiom.class_id))
        elif isinstance(axiom, ClassifyFromSelf):
            add([Atom(x, axiom.property, x)], Atom(x, TYPE_PREDICATE, axiom.class_id))
        else:
            # Ontology validation is strict; retain a fail-closed guard if the
            # model's supported set is expanded without compiler support.
            raise OntologyError(f"unsupported axiom: {type(axiom).__name__}")
    return CompiledOntology(ontology, Program(rules), origins)


class CompiledSchemaCache:
    """Bounded revision-keyed cache of compiled ontologies; no evaluation.

    Compilation is deterministic, so a revision hit returns the identical
    object. A hit refreshes recency; overflow evicts the least-recently-used
    entry. The cache performs
    no locking: sharing one instance across threads requires external
    synchronization, or use one cache per thread. Cached plans are immutable
    and safe to share once published.
    """

    def __init__(self, maxsize: int = 64) -> None:
        if isinstance(maxsize, bool) or not isinstance(maxsize, int) or maxsize < 1:
            raise OntologyError("maxsize must be a positive integer")
        self._maxsize = maxsize
        self._entries: dict[str, CompiledOntology] = {}

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def __len__(self) -> int:
        return len(self._entries)

    def compile(self, ontology: Ontology) -> CompiledOntology:
        """Compile or reuse the plan bound to the ontology's revision."""
        if type(ontology) is not Ontology:
            raise OntologyError("ontology must be an Ontology")
        key = ontology.revision_id
        hit = self._entries.get(key)
        if hit is not None and hit.ontology == ontology:
            self._entries[key] = self._entries.pop(key)
            return hit
        compiled = compile_ontology(ontology)
        self._entries[key] = compiled
        while len(self._entries) > self._maxsize:
            self._entries.pop(next(iter(self._entries)))
        return compiled

    def clear(self) -> None:
        """Drop all cached plans; in-flight users keep immutable results."""
        self._entries.clear()
