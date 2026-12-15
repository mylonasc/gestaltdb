"""GR-067/068: Horn-safe universal/value/self restrictions with explicit converses."""

import pytest

from gestaltdb.ontology import (
    ClassifyFromSelf,
    ClassifyFromValue,
    OnlyRestriction,
    Ontology,
    OntologyError,
    SelfRestriction,
    SubClassOf,
    TYPE_PREDICATE,
    ValueRestriction,
    compile_ontology,
)
from gestaltdb.reasoning import DatalogEngine, Fact, ReasoningLimits
from tests.test_reasoning_engine import _reference


def evaluate(compiled, facts):
    return DatalogEngine().evaluate(compiled.program, facts, limits=ReasoningLimits(), collect_proofs=True)


def test_only_restriction_classifies_existing_fillers_only():
    plan = compile_ontology(Ontology("bond", [
        SubClassOf("EuropeanBond", "Bond"),
        OnlyRestriction("EuropeanBond", "issuedBy", "EuropeanIssuer"),
    ]))
    facts = [Fact("b1", TYPE_PREDICATE, "EuropeanBond"), Fact("b1", "issuedBy", "issuer1"),
             Fact("b2", TYPE_PREDICATE, "EuropeanBond"), Fact("b3", "issuedBy", "issuer2")]
    result = evaluate(plan, facts)
    assert Fact("issuer1", TYPE_PREDICATE, "EuropeanIssuer") in result
    assert Fact("issuer2", TYPE_PREDICATE, "EuropeanIssuer") not in result
    assert Fact("b2", TYPE_PREDICATE, "Bond") in result
    assert set(result.facts) == _reference(plan.program, facts)
    assert not result.proofs.truncated


def test_value_restriction_and_explicit_converse():
    forward = compile_ontology(Ontology("o", [ValueRestriction("SwissBond", "hasCurrency", "CHF")]))
    derived = evaluate(forward, [Fact("b", TYPE_PREDICATE, "SwissBond")])
    assert Fact("b", "hasCurrency", "CHF") in derived
    # The converse never follows from the restriction alone.
    assert Fact("x", TYPE_PREDICATE, "SwissBond") not in evaluate(forward, [Fact("x", "hasCurrency", "CHF")])
    both = compile_ontology(Ontology("o", [
        ValueRestriction("SwissBond", "hasCurrency", "CHF"),
        ClassifyFromValue("SwissBond", "hasCurrency", "CHF"),
    ]))
    assert Fact("x", TYPE_PREDICATE, "SwissBond") in evaluate(both, [Fact("x", "hasCurrency", "CHF")])
    # A different value never classifies.
    assert Fact("y", TYPE_PREDICATE, "SwissBond") not in evaluate(both, [Fact("y", "hasCurrency", "EUR")])


def test_self_restriction_and_explicit_converse():
    forward = compile_ontology(Ontology("o", [SelfRestriction("HoldingCompany", "controls")]))
    derived = evaluate(forward, [Fact("hc", TYPE_PREDICATE, "HoldingCompany")])
    assert Fact("hc", "controls", "hc") in derived
    # The converse is a separate explicit axiom and only true self edges classify.
    converse = compile_ontology(Ontology("o", [ClassifyFromSelf("HoldingCompany", "controls")]))
    assert Fact("a", TYPE_PREDICATE, "HoldingCompany") in evaluate(converse, [Fact("a", "controls", "a")])
    assert Fact("a", TYPE_PREDICATE, "HoldingCompany") not in evaluate(converse, [Fact("a", "controls", "b")])


def test_restriction_axioms_validate_and_carry_origins():
    axiom = OnlyRestriction("S", "p", "D")
    plan = compile_ontology(Ontology("o", [axiom]))
    assert [(o.rule_id, o.axiom_id) for o in plan.origins] == [
        (plan.program.rules[0].rule_id, axiom.axiom_id)]
    for make in [lambda: OnlyRestriction("S", TYPE_PREDICATE, "D"),
                 lambda: OnlyRestriction("S", "", "D"),
                 lambda: ValueRestriction("S", "p", ""),
                 lambda: ValueRestriction("S", TYPE_PREDICATE, "v"),
                 lambda: ValueRestriction("S", "p", TYPE_PREDICATE),
                 lambda: SelfRestriction("", "p"),
                 lambda: SelfRestriction("S", TYPE_PREDICATE),
                 lambda: ClassifyFromValue("C", "p", TYPE_PREDICATE),
                 lambda: OnlyRestriction("S", "p", "http://www.w3.org/2002/07/owl#Nothing"),
                 lambda: ValueRestriction("S", "p", "_:anonymous"),
                 lambda: ClassifyFromSelf("_:anonymous", "p"),
                 lambda: ClassifyFromValue("C", TYPE_PREDICATE, "v"),
                 lambda: ClassifyFromSelf("C", TYPE_PREDICATE)]:
        with pytest.raises(OntologyError):
            make()
    assert ValueRestriction("S", "p", "v").axiom_id != ClassifyFromValue("S", "p", "v").axiom_id
