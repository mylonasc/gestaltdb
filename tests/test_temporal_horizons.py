"""Tests for named ordered version horizons (generalized clocks) and knowledge_time."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone

import pytest

from gestaltdb import (
    ClaimStatus,
    HorizonBound,
    HorizonPolicy,
    ProvenanceMismatchError,
    ReadViewProvenance,
    TemporalInstant,
)
from gestaltdb._graph import temporal_indexes as _temporal_indexes
from gestaltdb._graph.temporal_keys import temporal_record_key
from gestaltdb.graphdb import Edge, GraphDB, Node
from gestaltdb.horizons import (
    EMPTY_HORIZON_POLICY,
    encode_horizon_value,
    intersect_horizon_policies,
    normalize_horizon_value,
)
from gestaltdb.ingestion import IndexMaintenanceMode
from gestaltdb.kvstores import LMDBStore, LevelDBStore, PyRexStore
from gestaltdb.ontology.compiler import compile_ontology
from gestaltdb.ontology.model import Ontology, SubClassOf
from gestaltdb.reasoning.adapters.claims import ClaimMapping, ClaimSelection, PinnedClaimSource
from gestaltdb.reasoning.adapters.range_generation import (
    RangeSourceLimits,
    evaluate_pinned_range,
)
from gestaltdb.reasoning.adapters.session_generation import catalog_for_typed_program
from gestaltdb.reasoning.adapters.signed_range import evaluate_signed_range
from gestaltdb.reasoning.model import ReasoningLimits, Variable
from gestaltdb.reasoning.signed import Denied, SignedProgram, SignedRule
from gestaltdb.reasoning.typed import GenericProgram, GenericRule, TypedAtom, TypedFact
from gestaltdb.serializers import JSONSerializer
from gestaltdb.versioning import (
    TemporalVersionError,
    canonical_json_bytes,
    decode_version_envelope,
)

BACKENDS = [
    pytest.param("lmdb", LMDBStore, marks=pytest.mark.skipif(importlib.util.find_spec("lmdb") is None, reason="lmdb not installed")),
    pytest.param("leveldb", LevelDBStore, marks=pytest.mark.skipif(importlib.util.find_spec("plyvel") is None, reason="plyvel not installed")),
    pytest.param("pyrex", PyRexStore, marks=pytest.mark.skipif(importlib.util.find_spec("pyrex") is None, reason="pyrex not installed")),
]

LMDB_MARK = pytest.mark.skipif(importlib.util.find_spec("lmdb") is None, reason="lmdb not installed")


def _open_lmdb(tmp_path, name: str = "db") -> GraphDB:
    return GraphDB.create(str(tmp_path / name), backend="lmdb", serializer="json")


# ---------------------------------------------------------------------------
# 1. Model validation, sortable encoding, kind isolation, and policy algebra
# ---------------------------------------------------------------------------


def test_horizon_value_validation_and_exact_sortable_order():
    # Exact 64-bit integer ordering, including values above 2^53 where float64 loses precision.
    big = 1 << 55
    ints = [-(1 << 63), -100, -1, 0, 1, 100, big, big + 1, (1 << 63) - 1]
    encoded_ints = [encode_horizon_value(v) for v in ints]
    assert encoded_ints == sorted(encoded_ints)
    assert len(set(encoded_ints)) == len(ints)
    assert all(b"\x00" not in item for item in encoded_ints)

    # Exact TemporalInstant ordering (chronological, including pre-1970 dates).
    instants = [
        TemporalInstant.parse("1889-05-04T00:00:00Z"),
        TemporalInstant.parse("1889-10-18T12:00:00Z"),
        TemporalInstant(-1_000_000),
        TemporalInstant(0),
        TemporalInstant.parse("2025-01-01T00:00:00Z"),
    ]
    encoded_instants = [encode_horizon_value(v) for v in instants]
    assert encoded_instants == sorted(encoded_instants)
    assert all(b"\x00" not in item for item in encoded_instants)

    # Timezone-aware datetime normalizes to TemporalInstant.
    dt = datetime(1889, 10, 18, 12, 0, tzinfo=timezone.utc)
    assert normalize_horizon_value(dt) == TemporalInstant.parse("1889-10-18T12:00:00Z")

    # Finite float ordering (including negative floats and -0.0 normalization).
    floats = [-1e9, -1.5, -0.001, 0.0, 0.001, 0.5, 1.0, 1e9]
    encoded_floats = [encode_horizon_value(v) for v in floats]
    assert encoded_floats == sorted(encoded_floats)
    assert normalize_horizon_value(-0.0) == 0.0
    assert encode_horizon_value(-0.0) == encode_horizon_value(0.0)

    # UTF-8 string ordering.
    strings = ["", "a", "ab", "b", "ch02", "ch12", "ch15"]
    encoded_strings = [encode_horizon_value(v) for v in strings]
    assert encoded_strings == sorted(encoded_strings)
    assert all(b"\x00" not in item for item in encoded_strings)

    # Fail closed on unsupported or malformed inputs.
    for bad in (True, False, None, float("nan"), float("inf"), float("-inf"), 1 << 63, -(1 << 63) - 1, b"bytes", [1], {"a": 1}):
        with pytest.raises(TemporalVersionError):
            normalize_horizon_value(bad)
    with pytest.raises(TemporalVersionError):
        normalize_horizon_value(datetime(2025, 1, 1))  # naive datetime
    with pytest.raises(TemporalVersionError):
        normalize_horizon_value("x" * 257)
    with pytest.raises(TemporalVersionError):
        HorizonBound()
    with pytest.raises(TemporalVersionError):
        HorizonBound.between(10, 5)
    with pytest.raises(TemporalVersionError):
        HorizonBound.between(5, 5, include_min=True, include_max=False)
    with pytest.raises(TemporalVersionError):
        HorizonBound.between(1, 2.0)


def test_horizon_policy_roundtrip_and_intersection_rules():
    p = HorizonPolicy.knowledge_horizon(12)
    assert HorizonPolicy.from_dict(p.to_dict()) == p

    outer = HorizonPolicy(
        bounds=(("chapter", HorizonBound.between(1, 15)),),
        order_by=("chapter",),
        missing="exclude",
    )
    tighter = HorizonPolicy(
        bounds=(("chapter", HorizonBound.between(5, 12)), ("confidence", HorizonBound.at_least(0.8))),
        order_by=("chapter",),
        missing="exclude",
    )
    merged = intersect_horizon_policies(outer, tighter, error_cls=ProvenanceMismatchError)
    assert merged.bounds_map["chapter"] == HorizonBound.between(5, 12)
    assert merged.bounds_map["confidence"] == HorizonBound.at_least(0.8)
    assert merged.order_by == ("chapter",)

    # Widening max fails closed.
    with pytest.raises(ProvenanceMismatchError):
        intersect_horizon_policies(
            outer,
            HorizonPolicy(bounds=(("chapter", HorizonBound.between(1, 16)),), order_by=("chapter",)),
            error_cls=ProvenanceMismatchError,
        )
    # Widening min fails closed.
    with pytest.raises(ProvenanceMismatchError):
        intersect_horizon_policies(
            outer,
            HorizonPolicy(bounds=(("chapter", HorizonBound.at_most(12)),), order_by=("chapter",)),
            error_cls=ProvenanceMismatchError,
        )
    # Relaxing missing='exclude' to 'include' fails closed.
    with pytest.raises(ProvenanceMismatchError):
        intersect_horizon_policies(
            outer,
            HorizonPolicy(bounds=(("chapter", HorizonBound.between(2, 12)),), missing="include"),
            error_cls=ProvenanceMismatchError,
        )
    # Conflicting order_by fails closed.
    with pytest.raises(ProvenanceMismatchError):
        intersect_horizon_policies(
            outer,
            HorizonPolicy(bounds=(("chapter", HorizonBound.between(2, 12)),), order_by=("scene",)),
            error_cls=ProvenanceMismatchError,
        )
    # Kind mismatch fails closed.
    with pytest.raises(ProvenanceMismatchError):
        intersect_horizon_policies(
            outer,
            HorizonPolicy(bounds=(("chapter", HorizonBound.at_most("12")),)),
            error_cls=ProvenanceMismatchError,
        )


# ---------------------------------------------------------------------------
# 2. Envelope compatibility, out-of-order backfills, corrections & retractions
# ---------------------------------------------------------------------------


@LMDB_MARK
def test_envelope_and_provenance_unchanged_when_horizons_omitted(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        v = graph.temporal.put_node_version(Node("n1", labels=["Person"]), valid=(0, 100))
        assert dict(v.horizons) == {}
        assert v.knowledge_time is None
        raw = graph.store.get_metadata(temporal_record_key(v.commit_id, v.commit_ordinal))
        assert raw is not None
        header, _ = decode_version_envelope(raw)
        assert "horizons" not in header

        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id, valid_time=50
        ) as view:
            payload = view.provenance.to_dict()
            assert "horizon_policy" not in payload
            assert ReadViewProvenance.from_dict(payload) == view.provenance

        # Empty ClaimSelection preserves v1 policy_id.
        sel_empty = ClaimSelection(agents=("a",))
        sel_explicit = ClaimSelection(agents=("a",), horizon_policy=EMPTY_HORIZON_POLICY)
        assert sel_empty.policy_id == sel_explicit.policy_id
        sel_kh = ClaimSelection(agents=("a",), knowledge_horizon=12)
        assert sel_kh.policy_id != sel_empty.policy_id
        assert sel_kh == ClaimSelection(agents=("a",), horizon_policy=HorizonPolicy.knowledge_horizon(12))
    finally:
        graph.close()


@LMDB_MARK
def test_out_of_order_backfill_correction_and_retraction_algebra(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        # Commit 1: Chapter 15 ingested FIRST (out of chronological order).
        v_ch15 = graph.temporal.put_node_version(
            Node("stapleton", labels=["Suspect"], properties={"status": "revealed_culprit"}),
            valid=(0, 100),
            knowledge_time=15,
        )
        # Commit 2: Chapter 12 backfilled LATER.
        v_ch12 = graph.temporal.put_node_version(
            Node("stapleton", labels=["Suspect"], properties={"status": "naturalist_buggy"}),
            valid=(0, 100),
            knowledge_time=12,
        )
        # At Ch.12, Ch.15 is invisible -> Ch.12 wins despite commit_id=2.
        got_12 = graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=12)
        assert got_12 is not None and got_12.version_id == v_ch12.version_id

        # At Ch.15, both are visible -> Ch.15 beats Ch.12 despite commit_id=1 < 2.
        got_15 = graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=15)
        assert got_15 is not None and got_15.version_id == v_ch15.version_id

        # At through_commit=1 and Ch.12, nothing is visible yet.
        assert graph.temporal.get_node_as_of(
            "stapleton", valid_time=50, knowledge_horizon=12, through_commit=v_ch15.commit_id
        ) is None

        # Commit 3: Erratum CORRECT on Ch.12 (omits knowledge_time -> inherits Ch.12!).
        v_ch12_fix = graph.temporal.correct_node_version(
            Node("stapleton", labels=["Suspect"], properties={"status": "naturalist"}),
            supersedes_version_id=v_ch12.version_id,
        )
        assert v_ch12_fix.knowledge_time == 12
        got_12_fixed = graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=12)
        assert got_12_fixed is not None and got_12_fixed.version_id == v_ch12_fix.version_id
        # Ch.15 still wins at Ch.15!
        got_15_after_fix = graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=15)
        assert got_15_after_fix is not None and got_15_after_fix.version_id == v_ch15.version_id

        # Commit 4: Disclosure retraction at Ch.13 -> hides Ch.12 at horizon 13..14,
        # preserves Ch.12 at horizon 12, and still loses to Ch.15 at horizon 15!
        graph.temporal.retract_node_version("stapleton", valid=(0, 100), knowledge_time=13)
        assert graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=12).version_id == v_ch12_fix.version_id
        assert graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=13) is None
        assert graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=14) is None
        assert graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=15).version_id == v_ch15.version_id

        # Commit 5: Erratum retraction on Ch.12 (inherits Ch.12 via supersedes_version_id) -> hides Ch.12 too.
        v_ch12_retract = graph.temporal.retract_node_version(
            "stapleton", supersedes_version_id=v_ch12_fix.version_id
        )
        assert v_ch12_retract.knowledge_time == 12
        assert graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=12) is None
        assert graph.temporal.get_node_as_of("stapleton", valid_time=50, knowledge_horizon=15).version_id == v_ch15.version_id
    finally:
        graph.close()


@LMDB_MARK
def test_multi_axis_policy_kind_isolation_and_missing_modes(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        # Timeless background fact (no horizons).
        bg = graph.temporal.put_node_version(
            Node("london", labels=["Place"]), valid=(0, 100)
        )
        # Multi-axis narrative versions (chapter + scene + confidence).
        v_1_2 = graph.temporal.put_node_version(
            Node("clue", labels=["Clue"], properties={"detail": "boot"}),
            valid=(0, 100),
            horizons={"chapter": 1, "scene": 2, "confidence": 0.9},
        )
        v_1_1 = graph.temporal.put_node_version(
            Node("clue", labels=["Clue"], properties={"detail": "footprint"}),
            valid=(0, 100),
            horizons={"chapter": 1, "scene": 1, "confidence": 0.7},
        )
        # Same axis name with a different kind (str vs int) to verify strict kind isolation.
        graph.temporal.put_node_version(
            Node("str_node", labels=["Tag"]),
            valid=(0, 100),
            horizons={"chapter": "01"},
        )

        # Ordered multi-clock lookup: (chapter=1, scene=2) beats backfilled (chapter=1, scene=1).
        policy = HorizonPolicy(
            bounds=(("chapter", HorizonBound.at_most(1)), ("scene", HorizonBound.at_most(2))),
            order_by=("chapter", "scene"),
            missing="exclude",
        )
        nodes = list(graph.temporal.iter_nodes_as_of(valid_time=50, horizon_policy=policy))
        assert [n.logical_id for n in nodes] == ["clue"]
        assert nodes[0].version_id == v_1_2.version_id

        # Narrow to scene <= 1 -> backfilled v_1_1 wins; string "01" is never matched by int bound!
        policy_s1 = HorizonPolicy(
            bounds=(("chapter", HorizonBound.at_most(1)), ("scene", HorizonBound.at_most(1))),
            order_by=("chapter", "scene"),
            missing="exclude",
        )
        nodes_s1 = list(graph.temporal.iter_nodes_as_of(valid_time=50, horizon_policy=policy_s1))
        assert [n.version_id for n in nodes_s1] == [v_1_1.version_id]

        # missing="include" keeps timeless background node alongside matching horizon nodes.
        policy_inc = HorizonPolicy(
            bounds=(("chapter", HorizonBound.at_most(1)),),
            order_by=("chapter", "scene"),
            missing="include",
        )
        nodes_inc = list(graph.temporal.iter_nodes_as_of(valid_time=50, horizon_policy=policy_inc))
        assert {n.logical_id for n in nodes_inc} == {"london", "clue"}
        assert any(n.version_id == bg.version_id for n in nodes_inc)

        # Filter-only float window (order_by=()): v_1_2 (conf=0.9) matches >= 0.8, v_1_1 (conf=0.7) excluded.
        conf_policy = HorizonPolicy(
            bounds=(("confidence", HorizonBound.between(0.8, 1.0)),),
        )
        conf_node = graph.temporal.get_node_as_of("clue", valid_time=50, horizon_policy=conf_policy)
        assert conf_node is not None and conf_node.version_id == v_1_2.version_id
    finally:
        graph.close()


# ---------------------------------------------------------------------------
# 3. Native pushdown (no hydration of excluded future versions) & oracle parity
# ---------------------------------------------------------------------------


@LMDB_MARK
def test_horizon_pushdown_skips_hydrating_future_versions(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        v_early = graph.temporal.put_node_version(
            Node("n1", labels=["Entity"], properties={"v": 1}),
            valid=(0, 100),
            knowledge_time=10,
        )
        future_versions = []
        for idx in range(1, 8):
            future_versions.append(
                graph.temporal.put_node_version(
                    Node(f"future-{idx}", labels=["Entity"], properties={"v": idx}),
                    valid=(0, 100),
                    knowledge_time=100 + idx,
                )
            )
            graph.epistemic.assert_claim(
                subject=f"future-{idx}", predicate="seen", object="moor",
                polarity="positive", agent="watson", world="story",
                valid=(0, 100), knowledge_time=100 + idx,
            )
        early_claim = graph.epistemic.assert_claim(
            subject="n1", predicate="seen", object="london",
            polarity="positive", agent="watson", world="story",
            valid=(0, 100), knowledge_time=10,
        )

        hydrated_locators: list[bytes] = []
        reader = graph.temporal.reader()

        def tracking_hydrate(locator: bytes):
            hydrated_locators.append(locator)
            return reader.get_version_at(locator)

        nodes = list(graph.temporal.iter_nodes_as_of(
            valid_time=50, knowledge_horizon=20, hydrate=tracking_hydrate
        ))
        assert [n.version_id for n in nodes] == [v_early.version_id]
        future_locators = {
            graph.temporal.locator(v.commit_id, v.commit_ordinal)
            for v in future_versions
        }
        assert set(hydrated_locators).isdisjoint(future_locators)

        # Claim versions iteration also pushes down via HORIZON_INDEX.
        claims = list(graph.epistemic.iter_claim_versions(knowledge_horizon=20))
        assert [c.version_id for c in claims] == [early_claim.version_id]
    finally:
        graph.close()


@LMDB_MARK
def test_indexed_pushdown_matches_bruteforce_oracle(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        # Mix assertions, out-of-order backfills, corrections, retractions across nodes/edges/claims.
        t1 = TemporalInstant(1_000)
        t2 = TemporalInstant(2_000)
        t3 = TemporalInstant(3_000)

        a_k3 = graph.temporal.put_node_version(Node("a", properties={"s": "k3"}), valid=(0, 100), knowledge_time=t3)
        a_k1 = graph.temporal.put_node_version(Node("a", properties={"s": "k1"}), valid=(0, 80), knowledge_time=t1)
        graph.temporal.correct_node_version(Node("a", properties={"s": "k1_fix"}), supersedes_version_id=a_k1.version_id)
        graph.temporal.retract_node_version("a", valid=(20, 60), knowledge_time=t2)

        e_k2 = graph.temporal.put_edge_version(Edge("e1", "a", "b", {"type": "knows", "w": 2}), valid=(0, 100), knowledge_time=t2)
        graph.temporal.put_edge_version(Edge("e1", "a", "b", {"type": "knows", "w": 1}), valid=(0, 100), knowledge_time=t1)

        c_k3 = graph.epistemic.assert_claim(
            subject="a", predicate="knows", object="b", polarity="positive",
            agent="w", world="main", valid=(0, 100), confidence=0.9, knowledge_time=t3,
        )
        c_k1 = graph.epistemic.assert_claim(
            subject="a", predicate="knows", object="b", polarity="positive",
            agent="w", world="main", valid=(0, 100), confidence=0.4, knowledge_time=t1,
        )
        graph.epistemic.retract_claim(c_k1.logical_id, valid=(40, 100), knowledge_time=t2)

        all_commits = list(graph.temporal.iter_temporal_commits())

        def oracle_resolve(kind: str, logical_id: str, valid_us: int, kh: TemporalInstant, commit_cap: int):
            policy = HorizonPolicy.knowledge_horizon(kh)
            instant = TemporalInstant(valid_us)
            winner = None
            winner_key = None
            for commit in all_commits:
                if commit.commit_id > commit_cap:
                    continue
                for ver in commit.versions:
                    vkind = "node" if hasattr(ver, "node") else ("edge" if hasattr(ver, "edge") else "claim")
                    if vkind != kind or ver.logical_id != logical_id:
                        continue
                    if not ver.valid.contains(instant) or not policy.matches(ver.horizons):
                        continue
                    key = policy.winner_key(ver.horizons, ver.commit_id, ver.commit_ordinal)
                    if winner_key is None or key > winner_key:
                        winner = ver
                        winner_key = key
            if winner is None or winner.operation.value == "retract":
                return None
            return winner.version_id

        for valid_us in (10, 30, 50, 90):
            for kh in (TemporalInstant(500), t1, t2, t3):
                for cap in (a_k3.commit_id, e_k2.commit_id, c_k3.commit_id, all_commits[-1].commit_id):
                    got_n = graph.temporal.get_node_as_of("a", valid_time=valid_us, knowledge_horizon=kh, through_commit=cap)
                    exp_n = oracle_resolve("node", "a", valid_us, kh, cap)
                    assert (None if got_n is None else got_n.version_id) == exp_n

                    got_e = graph.temporal.get_edge_as_of("e1", valid_time=valid_us, knowledge_horizon=kh, through_commit=cap)
                    exp_e = oracle_resolve("edge", "e1", valid_us, kh, cap)
                    assert (None if got_e is None else got_e.version_id) == exp_e

                    got_c = graph.epistemic.get_claim_as_of(c_k1.logical_id, valid_time=valid_us, knowledge_horizon=kh, through_commit=cap)
                    exp_c = oracle_resolve("claim", c_k1.logical_id, valid_us, kh, cap)
                    assert (None if got_c is None else got_c.version_id) == exp_c
    finally:
        graph.close()


# ---------------------------------------------------------------------------
# 4. Legacy format_version: 5 compatibility & rebuild upgrade
# ---------------------------------------------------------------------------


@LMDB_MARK
def test_legacy_v5_index_stays_readable_and_fails_closed_for_horizon_queries(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        v = graph.temporal.put_node_version(Node("n1", labels=["Item"]), valid=(0, 100))
        state = graph.temporal.load_index_state()
        assert state is not None and state["format_version"] == 6

        # Simulate a legacy format_version=5 index state record.
        v5_state = dict(state)
        v5_state["format_version"] = 5
        graph.store.put_metadata(_temporal_indexes.INDEX_STATE_KEY, canonical_json_bytes(v5_state))

        # Ordinary bitemporal read works without rebuild.
        got = graph.temporal.get_node_as_of("n1", valid_time=50)
        assert got is not None and got.version_id == v.version_id

        # Horizon query against v5 index fails closed.
        with pytest.raises(RuntimeError, match="stale indexes require rebuild before query: temporal"):
            graph.temporal.get_node_as_of("n1", valid_time=50, knowledge_horizon=10)

        # Rebuild upgrades cleanly to format_version=6.
        graph.temporal.rebuild_temporal_indexes()
        upgraded = graph.temporal.load_index_state()
        assert upgraded is not None and upgraded["format_version"] == 6
        assert graph.temporal.get_node_as_of("n1", valid_time=50, knowledge_horizon=10) is None
    finally:
        graph.close()


# ---------------------------------------------------------------------------
# 5. ReadView, ClaimSelection, PinnedClaimSource, Range, Modal, Stored Rules
# ---------------------------------------------------------------------------


@LMDB_MARK
def test_pinned_claim_source_range_modal_and_stored_rules_enforce_horizons(tmp_path):
    graph = _open_lmdb(tmp_path)
    try:
        # Epistemic claims across chapters 12 and 15 (backfilled out of order).
        graph.epistemic.assert_claim(
            subject="stapleton", predicate="rdf:type", object="Culprit",
            polarity="positive", agent="holmes", world="case",
            valid=(0, 100), knowledge_time=15,
        )
        graph.epistemic.assert_claim(
            subject="stapleton", predicate="rdf:type", object="Suspect",
            polarity="positive", agent="watson", world="case",
            valid=(0, 100), knowledge_time=12,
        )
        # Future-horizon denial + valid-time boundary at t=40 (should NOT create phantom segment at Ch.12!).
        graph.epistemic.assert_claim(
            subject="stapleton", predicate="alibi", object="london",
            polarity="negative", agent="holmes", world="case",
            valid=(40, 100), knowledge_time=15,
        )
        graph.epistemic.assert_claim(
            subject="stapleton", predicate="alibi", object="london",
            polarity="positive", agent="watson", world="case",
            valid=(0, 100), knowledge_time=12,
        )

        # Modal belief accessibility: Watson learns a second belief world only in Chapter 15.
        graph.epistemic.assert_world_accessibility(
            agent="watson", from_world="case", to_world="watson_ch12",
            kind="belief", valid=(0, 100), knowledge_time=12,
        )
        graph.epistemic.assert_claim(
            subject="beryl", predicate="sister_of", object="stapleton",
            polarity="positive", agent="watson", world="watson_ch12",
            valid=(0, 100), knowledge_time=12,
        )
        graph.epistemic.assert_world_accessibility(
            agent="watson", from_world="case", to_world="watson_ch15",
            kind="belief", valid=(0, 100), knowledge_time=15,
        )
        graph.epistemic.assert_claim(
            subject="beryl", predicate="sister_of", object="stapleton",
            polarity="negative", agent="watson", world="watson_ch15",
            valid=(0, 100), knowledge_time=15,
        )

        ontology = compile_ontology(
            Ontology("case-onto", axioms=(SubClassOf("Culprit", "Person"), SubClassOf("Suspect", "Person")))
        )

        # 5a. GraphReadView pinned at Ch.12 (anchored at valid_time=0 for [0, 100) range).
        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id,
            valid_time=0, knowledge_horizon=12,
        ) as view12:
            assert view12.horizon_policy == HorizonPolicy.knowledge_horizon(12)
            assert ReadViewProvenance.from_json(view12.provenance.to_json()) == view12.provenance

            with PinnedClaimSource(
                view12, world="case", ontology_revision=ontology.revision_id,
                selection=ClaimSelection(), mapping=ClaimMapping(),
            ) as source12:
                res12 = source12.evaluate(ontology, limits=ReasoningLimits())
                assert ("stapleton", "rdf:type", "Suspect") in {(f.subject, f.predicate, f.object) for f in res12.facts}
                assert ("stapleton", "rdf:type", "Culprit") not in {(f.subject, f.predicate, f.object) for f in res12.facts}

            # Widening beyond the view's pinned horizon in ClaimSelection must fail closed!
            with pytest.raises(ProvenanceMismatchError):
                PinnedClaimSource(
                    view12, world="case", ontology_revision=ontology.revision_id,
                    selection=ClaimSelection(knowledge_horizon=15), mapping=ClaimMapping(),
                )

            # Modal evaluation at Ch.12 sees only watson_ch12 -> SUPPORTED.
            modal12 = graph.epistemic.entails(
                view12, "watson",
                {"subject": "beryl", "predicate": "sister_of", "object": "stapleton"},
                "BELIEVES", world="case",
            )
            assert modal12.status is ClaimStatus.SUPPORTED
            assert "horizonPolicy" in modal12.explanation

            # Range generation & signed range at Ch.12 see NO phantom cut at t=40 from Ch.15!
            x = Variable("x")
            prog = GenericProgram((GenericRule("r1", (TypedAtom("rdf:type", (x, "Suspect")),), (), TypedAtom("watched", (x,))),))
            cat = catalog_for_typed_program(prog)
            range_res12 = evaluate_pinned_range(
                view12, prog, cat, valid_start_us=0, valid_end_us=100, world="case",
                selection=ClaimSelection(), mapping=ClaimMapping(),
                limits=ReasoningLimits(), source_limits=RangeSourceLimits(),
            )
            assert len(range_res12.extraction_segments) == 1
            assert TypedFact("watched", ("stapleton",)) in range_res12.closure.at(50)

            sprog = SignedProgram((
                SignedRule("broken_alibi", (Denied(TypedAtom("alibi", (x, "london"))),), TypedAtom("liar", (x,))),
            ))
            signed12 = evaluate_signed_range(
                view12, sprog, end_us=100, world="case",
                selection=ClaimSelection(), limits=ReasoningLimits(),
            )
            assert len(signed12.segments) == 1
            assert TypedFact("liar", ("stapleton",)) not in signed12.segments[0].result.facts

        # 5b. Unpinned view + ClaimSelection(knowledge_horizon=12) narrows natively; Ch.15 sees denial & modal BOTH/REFUTED.
        with graph.temporal.open_read_view(
            graph, manifest=graph.manifest, database_id=graph.database_id,
            valid_time=0, knowledge_horizon=15,
        ) as view15:
            # Narrowing Ch.15 view down to Ch.12 via ClaimSelection succeeds!
            with PinnedClaimSource(
                view15, world="case", ontology_revision=ontology.revision_id,
                selection=ClaimSelection(knowledge_horizon=12), mapping=ClaimMapping(),
            ) as narrowed:
                res_narrow = narrowed.evaluate(ontology, limits=ReasoningLimits())
                assert ("stapleton", "rdf:type", "Culprit") not in {(f.subject, f.predicate, f.object) for f in res_narrow.facts}

            # At Ch.15, watson_ch15 is accessible -> BELIEVES is REFUTED (universal quantifier fails in watson_ch15).
            modal15 = graph.epistemic.entails(
                view15, "watson",
                {"subject": "beryl", "predicate": "sister_of", "object": "stapleton"},
                "BELIEVES", world="case",
            )
            assert modal15.status is ClaimStatus.REFUTED

            # Signed range at Ch.15 splits at t=40 and derives liar(stapleton) on [40, 100)!
            signed15 = evaluate_signed_range(
                view15, sprog, end_us=100, world="case",
                selection=ClaimSelection(), limits=ReasoningLimits(),
            )
            assert len(signed15.segments) == 2
            assert TypedFact("liar", ("stapleton",)) not in signed15.segments[0].result.facts
            assert TypedFact("liar", ("stapleton",)) in signed15.segments[1].result.facts

        # 5c. Stored rules (graph.rules) enforce knowledge_horizon cleanly.
        graph.rules.create_rule(
            "flag_culprit",
            when=[("?x", "rdf:type", "Culprit")],
            then=("?x", "flagged", "arrest"),
        )
        run12 = graph.rules.run(as_of=50, world="case", knowledge_horizon=12)
        assert run12.derived_count == 0
        run15 = graph.rules.run(as_of=50, world="case", knowledge_horizon=15)
        assert run15.derived_count == 1
        derived = list(graph.epistemic.iter_claims_as_of(
            valid_time=50, world="case", predicate="flagged", knowledge_horizon=15
        ))
        assert len(derived) == 1
        assert derived[0].knowledge_time == 15
        assert not list(graph.epistemic.iter_claims_as_of(
            valid_time=50, world="case", predicate="flagged", knowledge_horizon=12
        ))
        assert graph.rules.explain(derived[0].logical_id, valid_time=50, knowledge_horizon=15) is not None
        assert graph.rules.explain(derived[0].logical_id, valid_time=50, knowledge_horizon=12) is None

        # Retracting the Ch.15 premise at Ch.15 retracts the derived conclusion during maintain().
        culprit_claim = next(graph.epistemic.iter_claims_as_of(
            valid_time=50, world="case", object="Culprit", knowledge_horizon=15
        ))
        graph.epistemic.retract_claim(culprit_claim.logical_id, valid=(0, 100), knowledge_time=15)
        maint = graph.rules.maintain(as_of=50, world="case", knowledge_horizon=15)
        assert maint.retracted_count == 1
        assert not list(graph.epistemic.iter_claims_as_of(
            valid_time=50, world="case", predicate="flagged", knowledge_horizon=15
        ))
    finally:
        graph.close()


# ---------------------------------------------------------------------------
# 6. Multi-backend persistence, DEFER/rebuild, and reopen matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("backend_name", "store_cls"), BACKENDS)
def test_horizons_persist_and_rebuild_across_backends(tmp_path, backend_name, store_cls):
    path = str(tmp_path / f"horizons-{backend_name}")
    graph = GraphDB(store_cls(path=path), JSONSerializer())
    try:
        v_late = graph.temporal.put_node_version(
            Node("doc", labels=["Record"], properties={"rev": 2}),
            valid=(0, 100),
            horizons={"knowledge_time": TemporalInstant(200), "release": "v2"},
            index_mode=IndexMaintenanceMode.DEFER,
        )
        v_early = graph.temporal.put_node_version(
            Node("doc", labels=["Record"], properties={"rev": 1}),
            valid=(0, 100),
            horizons={"knowledge_time": TemporalInstant(100), "release": "v1"},
            index_mode=IndexMaintenanceMode.DEFER,
        )
        graph.epistemic.assert_claim(
            subject="doc", predicate="status", object="draft",
            polarity="positive", agent="author", world="pub",
            valid=(0, 100), knowledge_time=TemporalInstant(100),
            index_mode=IndexMaintenanceMode.DEFER,
        )
        graph.temporal.rebuild_temporal_indexes()
    finally:
        graph.close()

    reopened = GraphDB(store_cls(path=path), JSONSerializer())
    try:
        assert reopened.temporal.get_node_as_of(
            "doc", valid_time=50, knowledge_horizon=TemporalInstant(100)
        ).version_id == v_early.version_id
        assert reopened.temporal.get_node_as_of(
            "doc", valid_time=50, knowledge_horizon=TemporalInstant(200)
        ).version_id == v_late.version_id
        assert reopened.epistemic.claim_status(
            "doc", "status", "draft", valid_time=50, world="pub",
            knowledge_horizon=TemporalInstant(100),
        ) is ClaimStatus.SUPPORTED
        assert reopened.epistemic.claim_status(
            "doc", "status", "draft", valid_time=50, world="pub",
            knowledge_horizon=TemporalInstant(50),
        ) is ClaimStatus.UNKNOWN

        # Rebuild a second time to exercise delete_temporal_index_generation with HORIZON_INDEX entries.
        reopened.temporal.rebuild_temporal_indexes()
        assert reopened.temporal.get_node_as_of(
            "doc", valid_time=50, knowledge_horizon=TemporalInstant(100)
        ).version_id == v_early.version_id
    finally:
        reopened.close()
