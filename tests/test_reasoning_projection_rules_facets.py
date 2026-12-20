"""Tests for Issue #615: temporal attributed projection, richer stored rules, and bounded facets."""

from __future__ import annotations

import importlib.util

import pytest

from gestaltdb import RuleAtom, RuleComparison, RuleError
from gestaltdb.epistemic import ClaimObjectKind, ClaimPolarity
from gestaltdb.graphdb import Edge, GraphDB, Node
from gestaltdb.reasoning.adapters.claims import ClaimSelection
from gestaltdb.reasoning.adapters.temporal_typed import (
    ClaimProjectionMapping,
    PinnedTemporalTypedSource,
    project_temporal_range,
)
from gestaltdb.reasoning.adapters.typed_graph import TypedGraphMapping
from gestaltdb.reasoning.facets import (
    IntervalDurationFilter,
    IntervalGapFilter,
    NumericDeltaFilter,
    NumericRangeFacet,
    validate_facets,
)
from gestaltdb.reasoning.model import ReasoningError, ReasoningLimits, Variable
from gestaltdb.reasoning.profiles import check_construct
from gestaltdb.reasoning.signed import Denied, SignedProgram, SignedRule, evaluate_signed
from gestaltdb.reasoning.temporal_closure import evaluate_range
from gestaltdb.reasoning.terms import Literal
from gestaltdb.reasoning.typed import Comparison, GenericEngine, GenericProgram, GenericRule, TypedAtom, TypedFact
from gestaltdb.reasoning.validation import Denial

LMDB_MARK = pytest.mark.skipif(importlib.util.find_spec("lmdb") is None, reason="lmdb not installed")


def _open_lmdb(tmp_path, name: str = "db") -> GraphDB:
    return GraphDB.create(str(tmp_path / name), backend="lmdb", serializer="json")


# ---------------------------------------------------------------------------
# 1. Pinned temporal attributed-record projection to TypedFact with version IDs
# ---------------------------------------------------------------------------


@LMDB_MARK
def test_temporal_attributed_projection_carries_version_ids_for_generic_and_range(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        n1 = graph.temporal.put_node_version(
            Node(
                "plan_steal",
                labels=["Plan"],
                properties={
                    "agent": "stapleton",
                    "priority": 9,
                    "valence": -0.8,
                    "is_covert": True,
                },
            ),
            valid=(0, 100),
        )
        n2 = graph.temporal.put_node_version(
            Node("stapleton", labels=["Agent"], properties={"location": "dartmoor"}),
            valid=(0, 100),
        )
        e1 = graph.temporal.put_edge_version(
            Edge(
                "exec_1", "stapleton", "plan_steal",
                properties={"type": "EXECUTES", "chapter_index": 12},
            ),
            valid=(20, 80),
        )
        c1 = graph.epistemic.assert_claim(
            subject="stapleton", predicate="suspicion_score", object=0.92,
            object_kind=ClaimObjectKind.LITERAL, polarity="positive",
            agent="holmes", world="case", confidence=0.85,
            provenance={"chapter": 12}, valid=(0, 100),
        )

        mapping = TypedGraphMapping(
            labels=(("Plan", "Plan"), ("Agent", "Agent")),
            node_properties=(("agent", "plan_agent"),),
            node_attributes=(
                ("priority", "priority"),
                ("valence", "valence"),
                ("is_covert", "is_covert"),
                ("location", "location"),
            ),
            edge_types=(("EXECUTES", "executes"),),
            edge_attributes=(("chapter_index", "executes_chapter"),),
        )
        claim_mapping = ClaimProjectionMapping(
            world="case",
            selection=ClaimSelection(),
            include_literal_claims=True,
            include_confidence_predicate="claim_confidence",
            provenance_attributes=(("chapter", "claim_chapter"),),
        )

        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=50,
        ) as view:
            with PinnedTemporalTypedSource(view, mapping=mapping, claim_mapping=claim_mapping) as src:
                evidence = list(src.iter_evidence())

            by_fact = {ev.fact: ev for ev in evidence}
            assert by_fact[TypedFact("priority", ("plan_steal", Literal("integer", 9)))].version_id == n1.version_id
            assert by_fact[TypedFact("valence", ("plan_steal", Literal("float", -0.8)))].version_id == n1.version_id
            assert by_fact[TypedFact("is_covert", ("plan_steal", Literal("boolean", True)))].version_id == n1.version_id
            assert by_fact[TypedFact("location", ("stapleton", Literal("text", "dartmoor")))].version_id == n2.version_id
            assert by_fact[TypedFact("executes", ("stapleton", "plan_steal"))].version_id == e1.version_id
            assert by_fact[TypedFact("executes_chapter", ("stapleton", "plan_steal", Literal("integer", 12)))].version_id == e1.version_id
            assert by_fact[TypedFact("suspicion_score", ("stapleton", Literal("float", 0.92)))].version_id == c1.version_id
            assert by_fact[TypedFact("claim_chapter", ("stapleton", Literal("integer", 12)))].version_id == c1.version_id

            # Feed projected facts directly into GenericEngine with Comparison filters.
            p, a, prio, val = Variable("p"), Variable("a"), Variable("prio"), Variable("val")
            prog = GenericProgram((
                GenericRule(
                    "covert_high_priority_threat",
                    (
                        TypedAtom("executes", (a, p)),
                        TypedAtom("priority", (p, prio)),
                        TypedAtom("valence", (p, val)),
                        TypedAtom("is_covert", (p, Literal("boolean", True))),
                    ),
                    (
                        Comparison(">=", prio, Literal("integer", 8)),
                        Comparison("<", val, Literal("float", 0.0)),
                    ),
                    TypedAtom("threat_agent", (a,)),
                ),
            ))
            res = GenericEngine().evaluate(
                prog, [ev.fact for ev in evidence], limits=ReasoningLimits(), collect_proofs=True,
            )
            assert TypedFact("threat_agent", ("stapleton",)) in res.facts

        # Range projection over [0, 100) feeds temporal_closure.evaluate_range:
        # threat_agent only holds on [20, 80) when EXECUTES edge is active!
        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=0,
        ) as range_view:
            proj = project_temporal_range(range_view, end_us=100, mapping=mapping, claim_mapping=claim_mapping)
            closure = evaluate_range(prog, proj.temporal_facts, limits=ReasoningLimits())
            assert TypedFact("threat_agent", ("stapleton",)) not in closure.at(10)
            assert TypedFact("threat_agent", ("stapleton",)) in closure.at(50)
            assert TypedFact("threat_agent", ("stapleton",)) not in closure.at(90)
            # Source version IDs preserved on projection evidence.
            assert {ev.version_id for ev in proj.evidence} >= {n1.version_id, n2.version_id, e1.version_id, c1.version_id}
    finally:
        graph.close()


# ---------------------------------------------------------------------------
# 2. Richer stored rules: comparisons, signed denials, cross-world + maintain()
# ---------------------------------------------------------------------------


@LMDB_MARK
def test_stored_rules_comparisons_signed_denials_cross_world_and_maintenance(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        # 2a. Comparison filter over literal claims + truth maintenance on change.
        val_claim = graph.epistemic.assert_claim(
            subject="henry", predicate="valence", object=-0.7,
            object_kind=ClaimObjectKind.LITERAL, polarity="positive",
            agent="narrator", world="case", valid=(0, 100),
        )
        graph.epistemic.assert_claim(
            subject="henry", predicate="priority", object=9,
            object_kind=ClaimObjectKind.LITERAL, polarity="positive",
            agent="narrator", world="case", valid=(0, 100),
        )
        graph.rules.create_rule(
            "occ_distress",
            when=[
                RuleAtom("?a", "valence", "?v", object_kind=ClaimObjectKind.LITERAL),
                RuleAtom("?a", "priority", "?p", object_kind=ClaimObjectKind.LITERAL),
            ],
            where=[
                RuleComparison("<", "?v", 0.0),
                RuleComparison(">=", "?p", 8),
            ],
            then=("?a", "appraisal", "high_distress"),
        )
        run1 = graph.rules.run(as_of=50, world="case")
        assert run1.derived_count == 1
        distress = next(graph.epistemic.iter_claims_as_of(valid_time=50, world="case", predicate="appraisal"))
        assert distress.claim.subject == "henry" and distress.claim.object == "high_distress"

        # Retract negative valence and assert positive valence -> maintain() retracts high_distress!
        graph.epistemic.retract_claim(val_claim.logical_id, valid=(0, 100))
        graph.epistemic.assert_claim(
            subject="henry", predicate="valence", object=0.6,
            object_kind=ClaimObjectKind.LITERAL, polarity="positive",
            agent="narrator", world="case", valid=(0, 100),
        )
        maint1 = graph.rules.maintain(as_of=50, world="case")
        assert maint1.retracted_count == 1
        assert not list(graph.epistemic.iter_claims_as_of(valid_time=50, world="case", predicate="appraisal"))

        # 2b. Signed denial premise (polarity="negative") + truth maintenance on retraction.
        graph.epistemic.assert_claim(
            subject="stapleton", predicate="motive", object="estate",
            polarity="positive", agent="holmes", world="case", valid=(0, 100),
        )
        alibi_denial = graph.epistemic.assert_claim(
            subject="stapleton", predicate="alibi", object="london",
            polarity="negative", agent="holmes", world="case", valid=(0, 100),
        )
        graph.rules.create_rule(
            "broken_alibi_suspect",
            when=[
                ("?x", "motive", "estate"),
                RuleAtom("?x", "alibi", "london", polarity=ClaimPolarity.NEGATIVE),
            ],
            then=("?x", "status", "prime_suspect"),
        )
        run2 = graph.rules.run(as_of=50, world="case")
        assert run2.derived_count == 1
        suspect = next(graph.epistemic.iter_claims_as_of(valid_time=50, world="case", predicate="status"))
        assert suspect.claim.subject == "stapleton"
        explanation = graph.rules.explain(suspect.logical_id, valid_time=50)
        assert explanation is not None
        assert any(node.node_id == alibi_denial.version_id for node in explanation.nodes)

        # Retract the signed denial -> maintain() retracts derived prime_suspect!
        graph.epistemic.retract_claim(alibi_denial.logical_id, valid=(0, 100))
        maint2 = graph.rules.maintain(as_of=50, world="case")
        assert maint2.retracted_count == 1
        assert not list(graph.epistemic.iter_claims_as_of(valid_time=50, world="case", predicate="status"))

        # 2c. Opt-in cross-world epistemic premises + maintenance across worlds.
        watson_belief = graph.epistemic.assert_claim(
            subject="beryl", predicate="relation", object="sister",
            polarity="positive", agent="watson", world="watson_beliefs", valid=(0, 100),
        )
        graph.epistemic.assert_claim(
            subject="beryl", predicate="relation", object="sister",
            polarity="negative", agent="holmes", world="objective", valid=(0, 100),
        )
        graph.rules.create_rule(
            "dramatic_irony",
            when=[
                RuleAtom("?x", "relation", "?r", world="watson_beliefs"),
                RuleAtom("?x", "relation", "?r", polarity=ClaimPolarity.NEGATIVE, world="objective"),
            ],
            then=("?x", "irony_on", "?r"),
            target_world="analysis",
        )
        run3 = graph.rules.run(as_of=50, world="analysis")
        assert run3.derived_count == 1
        irony = next(graph.epistemic.iter_claims_as_of(valid_time=50, world="analysis", predicate="irony_on"))
        assert irony.claim.subject == "beryl" and irony.claim.object == "sister"

        # Retracting Watson's belief in 'watson_beliefs' retracts derived irony in 'analysis'!
        graph.epistemic.retract_claim(watson_belief.logical_id, valid=(0, 100))
        maint3 = graph.rules.maintain(as_of=50, world="analysis")
        assert maint3.retracted_count == 1
        assert not list(graph.epistemic.iter_claims_as_of(valid_time=50, world="analysis", predicate="irony_on"))

        # Fail closed on unsafe comparison variable or ambiguous all-explicit-world rule without target_world.
        with pytest.raises(RuleError, match="unsafe comparison variables"):
            graph.rules.create_rule(
                "bad_comp",
                when=[("?x", "p", "?y")],
                where=[RuleComparison(">", "?unbound", 1)],
                then=("?x", "q", "?y"),
            )
        with pytest.raises(RuleError, match="target_world"):
            graph.rules.create_rule(
                "bad_world",
                when=[RuleAtom("?x", "p", "?y", world="w1")],
                then=("?x", "q", "?y"),
            )
    finally:
        graph.close()


# ---------------------------------------------------------------------------
# 3. Bounded interval-duration & numeric facets gated via profiles.py
# ---------------------------------------------------------------------------


def test_bounded_facets_gated_in_profiles_with_spatiotemporal_and_validation_parity():
    # Profile gating: both rows admitted under gestaltdb-validation-v1, rejected under rl-core-v1.
    df_row = check_construct("datatype-facets", "gestaltdb-validation-v1")
    idf_row = check_construct("interval-duration-facets", "gestaltdb-validation-v1")
    assert df_row.mechanism == "reasoning.facets" and df_row.standing == "validation-only"
    assert idf_row.mechanism == "reasoning.facets" and idf_row.standing == "validation-only"
    with pytest.raises(ReasoningError):
        check_construct("datatype-facets", "gestaltdb-rl-core-v1")
    with pytest.raises(ReasoningError):
        check_construct("interval-duration-facets", "gestaltdb-rl-core-v1")

    # Spatio-temporal alibi: travel between London and Dartmoor takes >= 4h (240 min).
    # Agent seen in London [100, 200) and Dartmoor [250, 350) -> gap 50 < 240 -> impossible_travel!
    # Agent seen in London [100, 200) and Dartmoor [500, 600) -> gap 300 >= 240 -> feasible (no match).
    a, l1, l2 = Variable("a"), Variable("l1"), Variable("l2")
    s1, e1, s2, e2, min_dur = Variable("s1"), Variable("e1"), Variable("s2"), Variable("e2"), Variable("min_dur")

    alibi_rule = GenericRule(
        "impossible_travel",
        (
            TypedAtom("sighting", (a, l1, s1, e1)),
            TypedAtom("sighting", (a, l2, s2, e2)),
            TypedAtom("min_travel_minutes", (l1, l2, min_dur)),
        ),
        (
            IntervalGapFilter(s1, e1, s2, e2, "<", min_dur),
            IntervalDurationFilter(s1, e1, ">=", Literal("integer", 30)),
        ),
        TypedAtom("impossible_travel", (a, l1, l2)),
    )
    program = GenericProgram((alibi_rule,))
    facts = (
        TypedFact("min_travel_minutes", ("london", "dartmoor", Literal("integer", 240))),
        # Impossible: gap = 50 < 240
        TypedFact("sighting", ("stapleton", "london", Literal("integer", 100), Literal("integer", 200))),
        TypedFact("sighting", ("stapleton", "dartmoor", Literal("integer", 250), Literal("integer", 350))),
        # Feasible: gap = 300 >= 240
        TypedFact("sighting", ("watson", "london", Literal("integer", 100), Literal("integer", 200))),
        TypedFact("sighting", ("watson", "dartmoor", Literal("integer", 500), Literal("integer", 600))),
        # Inverted interval (ignored cleanly, never raises)
        TypedFact("sighting", ("bad_log", "london", Literal("integer", 200), Literal("integer", 100))),
        TypedFact("sighting", ("bad_log", "dartmoor", Literal("integer", 210), Literal("integer", 250))),
    )
    res = GenericEngine().evaluate(program, facts, limits=ReasoningLimits(), collect_proofs=True)
    target = TypedFact("impossible_travel", ("stapleton", "london", "dartmoor"))
    assert target in res.facts
    assert TypedFact("impossible_travel", ("watson", "london", "dartmoor")) not in res.facts
    assert TypedFact("impossible_travel", ("bad_log", "london", "dartmoor")) not in res.facts
    # Proof trace validates grounded FacetFilters cleanly!
    trace = res.proofs.explain(target)
    assert any(node.fact == target and len(node.comparisons) == 2 for node in trace.nodes)

    # NumericDeltaFilter inside SignedProgram (combined with Denied premise).
    v1, v2 = Variable("v1"), Variable("v2")
    sprog = SignedProgram((
        SignedRule(
            "valence_shift",
            (
                TypedAtom("valence_before", (a, v1)),
                TypedAtom("valence_after", (a, v2)),
                Denied(TypedAtom("calmed", (a,))),
            ),
            TypedAtom("emotional_shock", (a,)),
            filters=(NumericDeltaFilter(v1, v2, ">=", Literal("float", 1.0)),),
        ),
    ))
    sres = evaluate_signed(
        sprog,
        (
            TypedFact("valence_before", ("henry", Literal("float", 0.5))),
            TypedFact("valence_after", ("henry", Literal("float", -0.8))),
            Denial("calmed", ("henry",)),
        ),
        limits=ReasoningLimits(),
    )
    assert TypedFact("emotional_shock", ("henry",)) in sres.facts

    # Unbound variable in FacetFilter fails closed at GenericRule construction (termination guarantee).
    with pytest.raises(ReasoningError, match="filter variables must occur in the relational body"):
        GenericRule(
            "unsafe_facet",
            (TypedAtom("sighting", (a, l1, s1, e1)),),
            (IntervalDurationFilter(s1, e1, "<", Variable("unbound")),),
            TypedAtom("flag", (a,)),
        )

    # NumericRangeFacet validation over closed classes (open-world classes remain silent).
    val_facts = (
        TypedFact("type", ("e1", "Event")),
        TypedFact("type", ("e2", "Event")),
        TypedFact("type", ("open_e", "Unclosed")),
        TypedFact("priority", ("e1", Literal("integer", 5))),
        TypedFact("priority", ("e2", Literal("integer", 15))),  # out of [1, 10]
        TypedFact("priority", ("open_e", Literal("integer", 999))),  # ignored: Unclosed
    )
    report = validate_facets(
        val_facts,
        (
            NumericRangeFacet(
                "Event", "priority", "integer",
                min_value=Literal("integer", 1), max_value=Literal("integer", 10),
            ),
        ),
        closed_classes=("Event",),
    )
    assert not report.valid
    assert len(report.violations) == 1
    assert report.violations[0].entity == "e2"
