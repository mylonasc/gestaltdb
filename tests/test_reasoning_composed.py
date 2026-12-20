"""End-to-end tests for composed EqualityScope, signed temporal_closure, and modal-epistemic reasoning (#614)."""

from __future__ import annotations

import importlib.util

import pytest

from gestaltdb import ClaimStatus, ProvenanceMismatchError
from gestaltdb.graphdb import GraphDB
from gestaltdb.modal import evaluate_modal
from gestaltdb.ontology.compiler import compile_ontology
from gestaltdb.ontology.model import TYPE_PREDICATE, Ontology, SubClassOf
from gestaltdb.reasoning.adapters.claims import ClaimMapping, ClaimSelection, PinnedClaimSource
from gestaltdb.reasoning.adapters.composed import ComposedReasoningContext
from gestaltdb.reasoning.adapters.identity_history import resolve_history
from gestaltdb.reasoning.equality import EqualityScope, SameAs, canonicalize
from gestaltdb.reasoning.identity import InverseFunctionalProperty
from gestaltdb.reasoning.intervals import Interval, IntervalSet
from gestaltdb.reasoning.model import ReasoningError, ReasoningLimits, Variable
from gestaltdb.reasoning.signed import Denied, SignedProgram, SignedRule
from gestaltdb.reasoning.temporal_closure import TemporalFact, evaluate_range
from gestaltdb.reasoning.typed import GenericProgram, GenericRule, TypedAtom, TypedFact

LMDB_MARK = pytest.mark.skipif(importlib.util.find_spec("lmdb") is None, reason="lmdb not installed")


def _open_lmdb(tmp_path, name: str = "db") -> GraphDB:
    return GraphDB.create(str(tmp_path / name), backend="lmdb", serializer="json")


@LMDB_MARK
def test_composed_equality_signed_closure_and_modal_over_single_view(tmp_path):
    """End-to-end narrative scenario: EqualityScope + signed temporal_closure + modal over one GraphReadView."""
    graph = _open_lmdb(tmp_path)
    try:
        # World 'case': objective evidence split across two aliases:
        #   - 'jack_stapleton' (alibi broken on [10, 20), present on moor)
        #   - 'rodger_son'     (motive: heir to Baskerville estate on [0, 30))
        #   - both share inverse-functional property 'son_of' -> 'rodger_baskerville'
        id_claim_1 = graph.epistemic.assert_claim(
            subject="jack_stapleton", predicate="son_of", object="rodger_baskerville",
            polarity="positive", agent="holmes", world="case", valid=(0, 30),
        )
        id_claim_2 = graph.epistemic.assert_claim(
            subject="rodger_son", predicate="son_of", object="rodger_baskerville",
            polarity="positive", agent="registry", world="case", valid=(0, 30),
        )
        motive_claim = graph.epistemic.assert_claim(
            subject="rodger_son", predicate="has_motive", object="baskerville_estate",
            polarity="positive", agent="holmes", world="case", valid=(0, 30),
        )
        alibi_denial = graph.epistemic.assert_claim(
            subject="jack_stapleton", predicate="at_location", object="london",
            polarity="negative", agent="holmes", world="case", valid=(10, 20),
        )
        # Objective world refutes sister(beryl, rodger_son); Watson's belief world supports sister(beryl, jack_stapleton).
        graph.epistemic.assert_claim(
            subject="beryl", predicate="sister_of", object="rodger_son",
            polarity="negative", agent="holmes", world="case", valid=(0, 30),
        )
        graph.epistemic.assert_world_accessibility(
            agent="watson", from_world="case", to_world="watson_beliefs",
            kind="belief", valid=(0, 30),
        )
        graph.epistemic.assert_claim(
            subject="beryl", predicate="sister_of", object="jack_stapleton",
            polarity="positive", agent="watson", world="watson_beliefs", valid=(0, 30),
        )

        x = Variable("x")
        signed_prog = SignedProgram((
            SignedRule(
                "prime_suspect_rule",
                (
                    TypedAtom("has_motive", (x, "baskerville_estate")),
                    Denied(TypedAtom("at_location", (x, "london"))),
                ),
                TypedAtom("prime_suspect", (x,)),
            ),
        ))
        pos_prog = GenericProgram((
            GenericRule(
                "motive_flag",
                (TypedAtom("has_motive", (x, "baskerville_estate")),),
                (),
                TypedAtom("has_estate_motive", (x,)),
            ),
        ))

        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=0,
        ) as view:
            id_hist = resolve_history(
                view,
                (InverseFunctionalProperty("son_of"),),
                world="case",
                selection=ClaimSelection(),
                scope=EqualityScope("baskerville-ch15"),
                infer=True,
                limits=ReasoningLimits(),
            )
            assert id_hist.resolution.mapping.representative("rodger_son") == "jack_stapleton"

            with ComposedReasoningContext.from_identity_history(view, id_hist) as ctx:
                signed_res = ctx.evaluate_signed_closure(
                    signed_prog, end_us=30, world="case",
                    selection=ClaimSelection(), limits=ReasoningLimits(),
                )
                pos_res = ctx.evaluate_temporal_closure(
                    pos_prog, end_us=30, world="case",
                    selection=ClaimSelection(), limits=ReasoningLimits(),
                )
                # Shared provenance digest across all evaluations on this composed view.
                assert signed_res.provenance_digest == ctx.provenance_digest
                assert pos_res.provenance_digest == ctx.provenance_digest

                # Positive temporal closure canonicalizes rodger_son -> jack_stapleton.
                assert TypedFact("has_estate_motive", ("jack_stapleton",)) in pos_res.closure.at(15)
                assert pos_res.closure.equality_digest == ctx.canonical_mapping.digest

                # Signed temporal closure derives prime_suspect(jack_stapleton) strictly on [10, 20).
                suspect = TypedFact("prime_suspect", ("jack_stapleton",))
                assert signed_res.intervals(suspect).intervals == (Interval(10, 20),)

                # 3-layer proof trace strictly separates observed facts, equality steps, and derivations.
                seg_idx = next(
                    i for i, seg in enumerate(signed_res.signed_range.segments)
                    if seg.valid == Interval(10, 20)
                )
                proof = signed_res.explain_segment(seg_idx, suspect)
                assert proof.provenance_digest == ctx.provenance_digest
                # Layer 1: Observed facts retain original unmutated alias 'rodger_son' and exact version IDs.
                observed_ids = {s.version_id for s in proof.observed_supports}
                assert observed_ids == {motive_claim.version_id, alibi_denial.version_id}
                assert any(s.fact == TypedFact("has_motive", ("rodger_son", "baskerville_estate")) for s in proof.observed_supports)
                # Layer 2: Equality step traces 'rodger_son' -> 'jack_stapleton' with SameAs + identity version supports.
                assert len(proof.equality_steps) == 1
                step = proof.equality_steps[0]
                assert step.alias == "rodger_son"
                assert step.representative == "jack_stapleton"
                assert SameAs("jack_stapleton", "rodger_son") in step.links
                assert set(step.support_versions) == {id_claim_1.version_id, id_claim_2.version_id}
                # Layer 3: Derived trace records the rule firing on canonicalized representatives.
                assert any(node.rule_id == "prime_suspect_rule" and node.fact == suspect for node in proof.derived_trace.nodes)

                # Modal-epistemic evaluation over the exact same pinned view:
                # 1) Dramatic irony: Watson believes sister_of(beryl, jack_stapleton) in watson_beliefs.
                watson_bel = ctx.evaluate_modal(
                    {
                        "operator": "BELIEVES",
                        "agent": "watson",
                        "formula": {"subject": "beryl", "predicate": "sister_of", "object": "jack_stapleton"},
                    },
                    world="case",
                    equality_worlds=["case"],  # keep watson_beliefs opaque; canonicalize 'case'
                )
                assert watson_bel.provenance_digest == ctx.provenance_digest
                assert watson_bel.result.status is ClaimStatus.SUPPORTED

                # 2) Objective world 'case' refutes sister_of(beryl, jack_stapleton) via rodger_son alias!
                obj_ref = ctx.evaluate_modal(
                    {"subject": "beryl", "predicate": "sister_of", "object": "jack_stapleton"},
                    world="case",
                    apply_equality=True,
                )
                assert obj_ref.result.status is ClaimStatus.REFUTED
                assert obj_ref.result.explanation["equality"]["mappingDigest"] == ctx.canonical_mapping.digest
                assert obj_ref.result.explanation["evaluation"]["canonicalization"]["objectRepresentative"] == "jack_stapleton"
                # Without equality, the raw alias query in 'case' is UNKNOWN (underlying claims are untouched!).
                obj_raw = ctx.evaluate_modal(
                    {"subject": "beryl", "predicate": "sister_of", "object": "jack_stapleton"},
                    world="case",
                    apply_equality=False,
                )
                assert obj_raw.result.status is ClaimStatus.UNKNOWN
    finally:
        graph.close()


@LMDB_MARK
def test_removing_equality_link_in_newer_horizon_changes_conclusions_cleanly(tmp_path):
    """Retracting a sameAs claim splits the equivalence class in a newer horizon without mutating base claims."""
    graph = _open_lmdb(tmp_path)
    try:
        same_as = graph.epistemic.assert_claim(
            subject="jack_stapleton", predicate="sameAs", object="rodger_son",
            polarity="positive", agent="holmes", world="case", valid=(0, 30),
        )
        graph.epistemic.assert_claim(
            subject="rodger_son", predicate="has_motive", object="estate",
            polarity="positive", agent="holmes", world="case", valid=(0, 30),
        )
        graph.epistemic.assert_claim(
            subject="jack_stapleton", predicate="alibi", object="london",
            polarity="negative", agent="holmes", world="case", valid=(0, 30),
        )
        commit_with_link = graph.temporal.sequence()[0]

        # Retract ONLY the sameAs link in a newer commit; underlying motive & alibi claims are untouched.
        graph.epistemic.retract_claim(same_as.logical_id, valid=(0, 30))

        x = Variable("x")
        prog = SignedProgram((
            SignedRule(
                "suspect",
                (TypedAtom("has_motive", (x, "estate")), Denied(TypedAtom("alibi", (x, "london")))),
                TypedAtom("prime_suspect", (x,)),
            ),
        ))

        # Older commit horizon: equality link is active -> prime_suspect(jack_stapleton) derives.
        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id,
            valid_time=0, through_commit=commit_with_link,
        ) as old_view:
            with ComposedReasoningContext.from_equality_scope(
                old_view, EqualityScope("horizon-old"), same_as_world="case",
            ) as old_ctx:
                old_res = old_ctx.evaluate_signed_closure(prog, end_us=30, world="case")
                assert old_res.intervals(TypedFact("prime_suspect", ("jack_stapleton",))).intervals == (Interval(0, 30),)
                proof = old_res.explain_segment(0, TypedFact("prime_suspect", ("jack_stapleton",)))
                assert proof.equality_steps[0].support_versions == (same_as.version_id,)

        # Newer commit horizon: equality link retracted -> classes split -> conclusion disappears cleanly.
        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=0,
        ) as new_view:
            with ComposedReasoningContext.from_equality_scope(
                new_view, EqualityScope("horizon-new"), same_as_world="case",
            ) as new_ctx:
                new_res = new_ctx.evaluate_signed_closure(prog, end_us=30, world="case")
                assert not new_res.intervals(TypedFact("prime_suspect", ("jack_stapleton",))).intervals
                assert not new_res.intervals(TypedFact("prime_suspect", ("rodger_son",))).intervals
                assert new_ctx.provenance_digest != old_ctx.provenance_digest
    finally:
        graph.close()


@LMDB_MARK
def test_direct_equality_support_on_pinned_source_evaluate_range_modal_and_fail_closed(tmp_path):
    """Direct opt-in CanonicalMapping/EqualityScope on PinnedClaimSource, evaluate_range, and evaluate_modal."""
    graph = _open_lmdb(tmp_path)
    try:
        graph.epistemic.assert_claim(
            subject="alias_b", predicate=TYPE_PREDICATE, object="Culprit",
            polarity="positive", agent="holmes", world="case", valid=(0, 50),
        )
        mapping = canonicalize(
            (), (SameAs("alias_a", "alias_b"),), scope=EqualityScope("direct-scope")
        )
        ontology = compile_ontology(Ontology("o", axioms=(SubClassOf("Culprit", "Suspect"),)))

        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=10,
        ) as view:
            with PinnedClaimSource(
                view, world="case", ontology_revision=ontology.revision_id,
                selection=ClaimSelection(), mapping=ClaimMapping(),
                canonical_mapping=mapping,
            ) as src:
                res = src.evaluate(ontology, limits=ReasoningLimits())
                assert ("alias_a", TYPE_PREDICATE, "Suspect") in {(f.subject, f.predicate, f.object) for f in res.facts}
                assert res.canonical_mapping == mapping

            # Direct evaluate_modal with CanonicalMapping.
            modal_res = evaluate_modal(
                view,
                {"subject": "alias_a", "predicate": TYPE_PREDICATE, "object": "Culprit"},
                world="case",
                canonical_mapping=mapping,
            )
            assert modal_res.status is ClaimStatus.SUPPORTED

            # Fail closed when IdentityHistory provenance does not match the GraphReadView.
            id_hist = resolve_history(
                view, (), world="case", selection=ClaimSelection(),
                scope=EqualityScope("s1"), limits=ReasoningLimits(),
            )

        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=25,
        ) as different_view:
            with pytest.raises(ProvenanceMismatchError):
                ComposedReasoningContext.from_identity_history(different_view, id_hist)

            ctx = ComposedReasoningContext(different_view, canonical_mapping=mapping)
            ctx.close()
            with pytest.raises(ReasoningError):
                ctx.evaluate_modal(
                    {"subject": "alias_a", "predicate": "rdf:type", "object": "Culprit"},
                    world="case",
                )
    finally:
        graph.close()

    # Standalone temporal_closure.evaluate_range with equality_scope + equality_links.
    x = Variable("x")
    prog = GenericProgram((
        GenericRule("join", (TypedAtom("p", (x,)), TypedAtom("q", (x,))), (), TypedAtom("pq", (x,))),
    ))
    base = (
        TemporalFact(TypedFact("p", ("a",)), IntervalSet([Interval(0, 20)])),
        TemporalFact(TypedFact("q", ("b",)), IntervalSet([Interval(10, 30)])),
    )
    closure = evaluate_range(
        prog, base, limits=ReasoningLimits(),
        equality_scope=EqualityScope("standalone-eq"),
        equality_links=(SameAs("a", "b"),),
    )
    assert closure.equality_digest is not None
    assert TypedFact("pq", ("a",)) not in closure.at(5)
    assert TypedFact("pq", ("a",)) in closure.at(15)
    assert TypedFact("pq", ("a",)) not in closure.at(25)
