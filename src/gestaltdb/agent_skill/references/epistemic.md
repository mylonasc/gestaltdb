# Epistemic Claims For Library Users

Read this topic when storing sourced assertions or denials, querying them at
valid/system time, or distinguishing contradictory evidence from uncertainty.

The human learning path is `docs/claims-introduction.rst` (assert, contradict,
derive, explain, retract and maintain), `docs/stored-rules.rst` (independent
supports and explicit absence), then `docs/modal-epistemic.rst` (bounded linked
worlds). `docs/inference-audit.rst` describes historical evidence export, not
independent proof verification. Standalone database-free rules live in the
packaged `datalog` topic, not on `graph.rules`.

## Rules

- `Claim.statement_id` deterministically identifies the subject-predicate-object proposition.
- `Claim.claim_id` also includes polarity, agent, source, and world. Confidence and provenance do not affect identity.
- `polarity` is `"positive"` or `"negative"`; `confidence` is independently `None` or a finite number from 0 through 1.
- Objects are entity IDs by default. Use `object_kind="literal"` for canonical JSON-compatible literals.
- Claims append to temporal history and do not create current-state graph edges or participate in Cypher matching.
- Use `get_claim_as_of` for one claim identity and `iter_claims_as_of` for indexed statement/source/agent/world/polarity lookup.
- Claim iteration buffers winners and groups full commit integrity checks. Exhaust the iterator and discard partial output on error; early close is not authenticated completion. This does not create a backend snapshot or impose a hard memory bound.
- Use `correct_claim` to revise confidence or provenance and `retract_claim` to withdraw a claim over a valid interval. Both preserve history.
- `correct_claim` accepts a `Claim` or its ID. Explicit confidence/provenance keywords override the object/superseded values; omitted keywords preserve them. Use `confidence=None` or `provenance={}` to clear a value.
- `retract_claim` rejects unknown identities, including with an explicit validity interval. Published assertions (or earlier assertions in the same commit batch) establish identity; a retraction-only history does not. Use `iter_claim_versions` to inspect retraction history.
- `claim_status` returns `ClaimStatus.SUPPORTED`, `REFUTED`, `BOTH`, or `UNKNOWN` under open-world semantics.
- Pass either `system_time` or `through_commit` for historical knowledge. A `GraphReadView` pins the horizon and supplies a default valid time.
- Pass optional `horizons={...}` or `knowledge_time=...` on `assert_claim`, `correct_claim`, `retract_claim`, and `assert_world_accessibility` to index domain observation/discourse clocks separately from `commit_id`. Pin reads with `knowledge_horizon=...` or `horizon_policy=HorizonPolicy(...)` on `open_read_view`, `get_claim_as_of`, `iter_claims_as_of`, `claim_status`, `ClaimSelection`, and `graph.rules` (`run`, `maintain`, `explain`); `PinnedClaimSource` intersects view and selection horizons and fails closed on widening or `order_by` conflicts.
- Deferred claim writes make the temporal index family stale; rebuild the temporal indexes before indexed reads.
- All claim writes/reads live on `graph.epistemic` (`assert_claim`, `correct_claim`, `retract_claim`, `iter_claims_as_of`, `claim_status`).
- `graph.rules.create_rule(name, when=[...], then=..., where=[...], target_world=...)` versions safe Horn rules; head and comparison variables must be bound in `when` and predicates must be constants. Use `RuleAtom(..., polarity="negative")` for explicit signed-denial premises, `RuleAtom(..., object_kind="literal")` + `where=[RuleComparison(op, left, right)]` for scalar literal comparisons, and `RuleAtom(..., world=...)` + `target_world=...` for opt-in cross-world premises.
- `graph.rules.run(as_of=...)` evaluates rules over matching claims, intersects premise validity, and stores conclusions under the `gestaltdb:rules` agent with rule/premise version justifications.
- Set `max_iterations`, `max_derivations`, and `max_justifications` for workload bounds. A limit error persists no partial conclusions, and an unchanged repeat run is idempotent.
- Call `graph.rules.maintain(as_of=...)` after premise or rule changes. It keeps independent supports, corrects changed justifications, and retracts a conclusion only after its final support disappears — including across comparison-filtered literal claims, signed denials, and declared cross-world premises. Later calls can omit `as_of` to resume the previous valid time.
- `graph.rules.explain(claim_id, valid_time=..., system_time=...)` returns exact claim/rule version nodes and ordered derivation edges. Use `max_depth` and `max_nodes` to bound traversal; inspect `truncated` to detect a reached bound.
- `assert_world_accessibility(agent=..., from_world=..., to_world=..., kind=...)` stores positive temporal links in independent `belief`, `knowledge`, and `modal` frames.
- `graph.epistemic.entails(view, agent, proposition, mode, world=..., canonical_mapping=...)` evaluates `BELIEVES`, `KNOWS`, `POSSIBLE`, or `NECESSARY`. Supply a pinned temporal view selecting valid/system time; always set finite `max_depth` and `max_states` appropriate to the workload. Pass an optional `CanonicalMapping` (or per-world mapping) for read-time entity canonicalization without mutating stored claims.
- Modal formulas accept atoms plus `NOT`, `AND`, `OR`, and nested modal operators. They use four-valued paraconsistent semantics; missing accessibility is `unknown`, and contradictions do not entail unrelated atoms.
- `CALL kg.entails(...) YIELD status, confidence, explanation RETURN ...` exposes the same bounded evaluator. Options require `world` and `validTime`; `systemTime` selects historical knowledge.

## Example

```python
from tempfile import TemporaryDirectory

from gestaltdb import ClaimStatus
from gestaltdb.graphdb import GraphDB

with TemporaryDirectory() as tmpdir:
    graph = GraphDB.create(tmpdir, backend="leveldb", serializer="json")
    try:
        positive = graph.epistemic.assert_claim(
            subject="alice", predicate="WORKS_FOR", object="acme",
            polarity="positive", agent="source:hr", source="hr.csv",
            confidence=0.97, world="reported",
            valid_from="2024-01-01T00:00:00Z",
        )
        graph.epistemic.assert_claim(
            subject="alice", predicate="WORKS_FOR", object="acme",
            polarity="negative", agent="source:audit", confidence=0.7,
            world="reported", valid_from="2024-01-01T00:00:00Z",
        )
        assert graph.epistemic.claim_status(
            "alice", "WORKS_FOR", "acme",
            valid_time="2024-06-01T00:00:00Z", world="reported",
        ) is ClaimStatus.BOTH

        graph.epistemic.correct_claim(
            positive.logical_id,
            supersedes_version_id=positive.version_id,
            confidence=0.99,
            provenance={"reviewed": True},
        )

        graph.epistemic.assert_claim(
            subject="acme", predicate="MEMBER_OF", object="industry",
            polarity="positive", agent="source:registry", world="reported",
            valid_from="2024-03-01T00:00:00Z",
        )
        graph.rules.create_rule(
            "employment-implies-affiliation",
            when=[("?p", "WORKS_FOR", "?c"), ("?c", "MEMBER_OF", "?g")],
            then=("?p", "AFFILIATED_WITH", "?g"),
        )
        result = graph.rules.run(as_of="2024-06-01T00:00:00Z")
        assert result.derived_count == 1
        derived = result.versions[0]
        explanation = graph.rules.explain(
            derived.logical_id, valid_time="2024-06-01T00:00:00Z"
        )
        assert explanation.root_version_id == derived.version_id
    finally:
        graph.close()
```
