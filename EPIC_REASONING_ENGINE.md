# Reasoning engine: delivered scope and remaining roadmap

**Reviewed at:** 2026-12-20T16:22:07Z (UTC).

**Reviewed source:** [`8f143f9faddd775331d19baa6b491f8b23fc3793`](https://github.com/mylonasc/gestaltdb/commit/8f143f9faddd775331d19baa6b491f8b23fc3793), the published [v0.18.0](https://github.com/mylonasc/gestaltdb/releases/tag/v0.18.0) source.

For version boundaries, see the [changelog](CHANGELOG.md) and [published releases](https://github.com/mylonasc/gestaltdb/releases).

**Authority:** this file is the reasoning roadmap/status source of truth. GitHub records work and dependencies; code/tests establish behavior. The companion spreadsheet is linked from the [feature register](#7-live-136-feature-register).

## 1. Current disposition

- **Delivered:** parent [#156](https://github.com/mylonasc/gestaltdb/issues/156), RE-01–RE-27 and all five phase epics are closed. Delivery includes explicitly bounded implementations, experiments and approved defer decisions; it does **not** mean every aspirational native/OWL acceptance criterion is implemented.
- **Delivered composability:** [#391](https://github.com/mylonasc/gestaltdb/issues/391) covers typed first-witness explanations, selected temporal negation and aggregates, structural validation, explicit inferred Cypher, and typed graph mappings. See section 2 for the supported fragments.
- **In v0.18.0:** [#566](https://github.com/mylonasc/gestaltdb/pull/566) adds explicit signed premises and pinned conflict evidence. [#584](https://github.com/mylonasc/gestaltdb/pull/584) adds named identity resolution, historical replay, and bounded ontology chains and restrictions. These capabilities have distinct entry points; they do not imply a single combined executor.
- **Native extraction is opt-in.** Ordinary extraction remains the default; see section 4 for the decision and its evidence.

## 2. Supported surfaces and composition boundaries

The core/compiler remain storage-independent. Database extraction, source authentication, mutable snapshots and publication are explicit adapters; no second unsynchronized backend handle or silent capability fallback is assumed.

| Surface | Delivered behavior | Boundary that callers must retain |
| --- | --- | --- |
| Binary Datalog | `DatalogEngine`: indexed predicate/subject/object candidates, repeated-variable unification, exact set membership, designated delta pivots and predicate-triggered dispatch | Python execution; finite positive binary entity facts. Not a native vectorized executor. |
| Prepared binary plans | Positive SCCs, reusable compilation identities, dynamic smallest-bound-bucket ordering, `explain_plan` and optional telemetry | Heuristic, not general cost-based optimization; component-round limits differ from the binary default's global rounds. |
| Typed Datalog | `GenericEngine`: n-ary facts, strict literal kinds/comparisons, multi-head normalization, explicit predicate-domain expansion, stratified absence and nonrecursive aggregates | Positive and stratified entry points are explicit. No recursive/lattice aggregates, arbitrary structured terms or implicit predicate-variable execution. Explicit `Denied` premises use the separate signed API. |
| Signed rules and conflict evidence | `reasoning.signed` matches explicit `Denied` premises; point/range adapters retain exact supporting claim versions. Pinned conflict validation reports verified supports and can include caller-supplied `AxiomRef` metadata | A denial is not successful absence. The signed evaluator supports positive heads and comparisons, not absence, aggregates or stored-rule dispatch. A caller-supplied `AxiomRef` is not authenticated axiom provenance. |
| Compact/Arrow/Polars | Snapshot-local dictionaries, immutable compact relation buffers, optional Arrow exchange and explicit binary closure-only Polars prototype | Dictionary/context must match exactly. Imports may copy; no universal zero-copy/RSS guarantee. Polars has no proof/maintenance/publication parity and is not selected automatically. |
| Ontology compiler/RDF | Named Horn axioms, ordered property chains of two to eight links, named universal/value/self restrictions and explicit value/self converse axioms; selected offline RDF normalization | No full RDFS/OWL RL/DL, anonymous class logic or existential filler generation. RDF identity declarations and disjoint-property constraints stay separate from compiled entailment. `CompiledSchemaCache` caches compilation, not evaluated TBox closure. |
| Equality, identity and validation | Snapshot-local representatives and inequality conflicts; named functional/inverse-functional/class-key identity resolution and historical replay; observed filler counts modulo known equality; bounded conflict reports | Identity resolution reports matches by default; opt-in inference emits explicit `SameAs` links, never physical merges. Observed counts are not OWL cardinality entailment. Disjoint-property validation does not emit denials. Equality changes require an explicit scoped rebuild. |
| Structural validation | Required fields, min/max fact cardinality, literal-kind checks and exclusive/exactly-one groups on explicitly complete classes | Read-only logical-fact evidence, not full SHACL, datatype facets or exact claim-version provenance. Input is buffered; report caps are not memory caps. |
| Typed proofs | Opt-in generation-bound first witnesses with ordered premises, grounded comparisons, scoped successful absence and aggregate evidence; truncation is explicit | Direct `GenericEngine` proof collection is available. Typed application executor/session dispatch remains closure-only. First witnesses are not all-support maintenance or independent certification. Reevaluate after support/program changes. |
| Stored claim rules | `graph.rules.create_rule/run/maintain/explain`, `not_when`/`closed_world`, versioned justifications and historical explanations | Entity-claim, point-selected rule service with recomputation-based reconciliation; not automatically the standalone typed DRed API. Partial negative-interval overlap conservatively blocks a derivation. |
| Support maintenance | Exact bounded dependency indexes, changed-predicate insertion propagation and DRed-style reverse overdeletion/rederivation | `maintenance.py` excludes negation, aggregates and closed scopes. Deletion evaluates survivors and rediscovers supports; not exclusively local work. Changed rules/equality demand explicit rebuild, not stale-index reuse. |
| Sessions/admission | Exact assertion-version multiplicities, corrections/retractions, bounded commit-delta advance, durable atomic JSON replacement, locking/CAS and separately authenticated resume | File checksums alone do not authenticate source facts or prove closure. Positive typed/session and binary/current-source profiles are distinct. |
| Temporal closure | Disjoint half-open interval sets, event-scheduled change segments, per-segment evaluation/evidence, selected negation/nonrecursive aggregates, equality scopes, memoized updates and independent point-conformance gate | No native interval join or arbitrary temporal calculus. Changed/truncated generations rebuild explicitly; segment reuse is not signed differential execution. Proof truncation must not truncate answers. |
| Publication | Explicit staged point generations and bound range extraction/computation, guarded freshness checks, target-history CAS and visibility-marked interval commits | Raw caller-supplied staging is not authenticated admission. Persistence guarantees are backend/capability-qualified; no transparent global materialization store is implied. |
| Demand/query/sampler | Magic-set/demand specialization; temporal/current authenticated frontiers; typed graph projection; explicit inferred artifacts; generation-pinned asserted-only/asserted-plus-inferred Cypher | Inferred Cypher is current binary entity, read-only single-node/fixed-one-hop projection. No ordinary-query rewrite, physical edge multiplicity/properties or unrestricted inferred paths. Selected adapters do not universally compose all typed/range features. |
| Native extraction | Explicit plain-PyRex full-record and historical index-locator sources; native world/predicate/subject prefixes, exact evidence and canonical correction/retraction conformance | Full catalog authentication/canonical reads remain. Object/agent/source filters are post-selection. Raw transactional scans and verifiable mutable snapshots do not automatically admit transactional native claims. No speed/adoption claim. |

Runtime defaults remain indexed Python (`reasoning/executors.py`). Confidence stays metadata; `CalculusRegistry` has no approved calculus by default. `SpillBudget`/`WorkerPolicy` are admission policies, not a spill engine or parallel fixpoint implementation. `checkpoint_closure` binds program/fact/support/index consistency, not arbitrary caller-data authentication or resumable native mid-join execution.

## 3. What was implemented when

The original delivery ledger records GitHub merge times in UTC. A merged change is not necessarily included in a published release.

### RE delivery ledger (replaces “implementation started” diaries)

| Feature | Merged UTC | PR / integration commit | Delivered outcome |
| --- | --- | --- | --- |
| RE-01 | 2026-10-20T22:10:00Z | #189 / `1c69373` | Relational contracts, baseline audit, budgets and structural inspection; not executable general n-ary IR. |
| RE-02 | 2026-10-20T22:22:11Z | #190 / `865f3b1` | Context-bound compact dictionaries/batches and Arrow copy/lifetime contract. |
| RE-03 | 2026-10-20T22:42:43Z | #191 / `b320c33` | Optional Polars binary delta-fixpoint prototype and measured tradeoffs. |
| RE-04 | 2026-10-20T23:15:47Z | #192 / `07588ae` | Reusable positive SCC plans, indexed delta sites and opt-in telemetry. |
| RE-05 | 2026-10-21T00:40:47Z | #193 / `0b9f32d` | Pinned batched claim extraction and capability-gated raw native scans. |
| RE-06 | 2026-10-21T00:52:37Z | #195 / `79e4369` | Explicit executor decision, cooperative cancellation and no-bespoke-kernel defer. |
| RE-07 | 2026-10-21T01:23:20Z | #196 / `15c2d78` | Strict literals, n-ary rules, comparisons, normalization and restricted aggregates. |
| RE-08 | 2026-10-21T05:46:32Z | #197 / `3919287` | Two-link property chains, directional class forms and compilation cache/offline normalization. |
| RE-09 | 2026-10-21T05:55:33Z | #198 / `684d7a8` | Ground-denial/conflict validation and static class-conflict checks; not signed premises. |
| RE-10 | 2026-10-21T06:10:37Z | #199 / `f035847` | Explicit closed predicates and stratified typed absence. |
| RE-11 | 2026-10-21T06:30:49Z | #201 / `bf43570` | Snapshot-local equality/inequality, explicit functional links and safe rebuild boundaries. |
| RE-12 | 2026-10-21T06:47:24Z | #202 / `48a9d12` | Goal-directed demand specialization and identity-bound cache; no longer “in review”. |
| RE-13 | 2026-10-21T07:01:15Z | #203 / `8034231` | Explicit relation expansion/fanout and inferred seed handoff. |
| RE-14 | 2026-10-21T07:09:36Z | #204 / `ea38931` | Staged point generations, compare-and-publish and explicit orphan recovery. |
| RE-15 | 2026-10-21T07:18:15Z | #205 / `31f72d5` | Bounded supports/dependency indexes and insertion propagation. |
| RE-16 | 2026-10-22T00:23:45Z | #206 / `8b2dcce` | DRed-style support-safe deletion, rebuild fallback and randomized parity. |
| RE-17 | 2026-10-22T00:32:07Z | #218 / `cec7e0a` | Pinned indexed catalog, migration and explicit compatibility/rebind gates. |
| RE-18 | 2026-10-22T00:42:08Z | #219 / `f8cc14e` | Incremental/recovery workload gates and measured maintenance scenarios. |
| RE-19 | 2026-10-22T00:52:21Z | #220 / `ebd652d` | Storage-neutral interval-set and support-segment algebra. |
| RE-20 | 2026-10-22T01:01:23Z | #231 / `93ce554` | Change-segment full-range closure and scoped equality, initially positive. |
| RE-21 | 2026-10-22T01:20:45Z | #235 / `cfd35a7` | Segment-memoized updates, range fallback and managed interval publication. |
| RE-22 | 2026-10-22T01:30:07Z | #236 / `1eb4f6e` | Independent temporal conformance, cost evidence and historical workflows. |
| RE-23 | 2026-10-22T01:39:17Z | #237 / `0e0ec9a` | Named construct/profile admission matrix; no full-OWL claim. |
| RE-24 | 2026-10-22T01:52:01Z | #238 / `1c64d3a` | Bounded experimental EL completion, proof replay and finite-model oracle. |
| RE-25 | 2026-10-22T02:00:38Z | #239 / `3341b83` | Context/modal/confidence policy gates; no new combination/inheritance evaluator. |
| RE-26 | 2026-10-22T02:09:37Z | #240 / `59cc1a4` | Join/deletion measurements and explicit advanced-runtime/spill defer decisions. |
| RE-27 | 2026-10-22T02:20:21Z | #241 / `3b14d61` | Bounded one-step minimal/top-k witnesses, export and closure checkpoint validation. |

## 4. Pending work and deliberate deferrals

GitHub issues are the source for live status. This table records the scope and
decisions relevant to reasoning maintenance.

| Issue | Disposition | Boundary / next decision |
| --- | --- | --- |
| [#194](https://github.com/mylonasc/gestaltdb/issues/194) | Closed; actual-adapter evidence | Keep ordinary extraction as the default. The [acceptance record](planning/reasoning-followthrough/native-extraction-acceptance.md) explains why raw scans and full-record reads do not substitute for locator evidence. |
| [#451](https://github.com/mylonasc/gestaltdb/issues/451) | Closed; HSA-05 deferred | Selective native reads did not meet the ordinary-source latency/RSS goal. See the [paired benchmark report](planning/reasoning-followthrough/hsa-06-pilot.md) for scope and limits and [#458](https://github.com/mylonasc/gestaltdb/issues/458) for the optional index/vectorization experiment. |
| [#124](https://github.com/mylonasc/gestaltdb/issues/124) | Design-gated proposal | Choose probabilistic, fuzzy, or importance semantics; specify combination, retraction, convergence, and provenance. Confidence is metadata, not a weight to multiply by default. |
| [#128](https://github.com/mylonasc/gestaltdb/issues/128) | Composition proposal | Explicit model/task/version provenance, bounded iteration, and leakage controls. Weighted feedback depends on #124; deterministic feedback need not. |
| [#388](https://github.com/mylonasc/gestaltdb/issues/388) | Closed; separate architecture work | See the [architecture guide](docs/architecture.rst) for current service boundaries. |
| [#410](https://github.com/mylonasc/gestaltdb/issues/410) | Separate typing track | Read-view and optional-adapter contracts, diagnostics, and installed consumer checks. |
| [#273](https://github.com/mylonasc/gestaltdb/issues/273) | Separate documentation track | Tutorial coverage, not a missing engine feature. |
| [#409](https://github.com/mylonasc/gestaltdb/issues/409) | Separate application track | CDM workflows do not imply automatic CDM/Rune translation or financial-calculation semantics. |

Native extraction changes must preserve exact correction/retraction winners,
evidence IDs, pinned horizons, and fail-closed source validation. The cited
results apply only to their measured workloads and are not wheel certification.

### Deferred or experimental, not scheduled by closed RE issues

- Bespoke C++/Rust reasoning kernel, automatic Polars/native adoption, general cost-based/parallel joins, B/F/differential maintenance and out-of-core spill. RE-06/RE-26 delivered benchmark-gated decisions instead.
- Full OWL RL/DL, production EL classification, unrestricted existential witnesses, disjunctive heads, general OWL keys and class restrictions, complement semantics, datatype facets, and recursive/lattice aggregation or unstratified negation. For bounded implementations, see the [ontology guide](docs/ontology.rst) and the reviewed GR-067, GR-068, and GR-070 rows in section 7.
- Reusable evaluated TBox closure, general executable cross-context inheritance/temporal-modal closure, and probabilistic propagation. The bounded signed evaluator does not implement these calculi, and policy objects or approval registries do not execute them.
- Globally minimal recursive proofs, arbitrary independent closure certification, hard RSS bounds and pausing/resuming arbitrary native joins.

Select a deferred capability only through a new bounded issue with semantic, termination, composition and validation gates. Some deferrals have closed disposition records rather than open implementation issues; they are not implicitly “in implementation”.

## 5. Completed feature issue index and original dependencies

**All 27 issues below are closed.** Dependencies describe original delivery order, not current blockers. Section 3 records actual dates/outcomes; section 7 records whether each broader GR acceptance criterion is complete, partial, experimental or deferred.

| Feature | Issue | Delivered scope / disposition | Prerequisites |
| --- | --- | --- | --- |
| RE-01 | [#162](https://github.com/mylonasc/gestaltdb/issues/162) | Contracts, baseline reconciliation and budgets | None |
| RE-02 | [#163](https://github.com/mylonasc/gestaltdb/issues/163) | Compact dictionaries, batches and Arrow boundaries | 01 |
| RE-03 | [#164](https://github.com/mylonasc/gestaltdb/issues/164) | Experimental Polars join/delta prototype | 02 |
| RE-04 | [#165](https://github.com/mylonasc/gestaltdb/issues/165) | Binary SCC plans, selected indexes and telemetry | 01, 02 |
| RE-05 | [#166](https://github.com/mylonasc/gestaltdb/issues/166) | Pinned batched extraction and capability gates | 02 |
| RE-06 | [#167](https://github.com/mylonasc/gestaltdb/issues/167) | Executor decision; bespoke kernel explicitly deferred | 03, 04, 05 |
| RE-07 | [#168](https://github.com/mylonasc/gestaltdb/issues/168) | Literals, n-ary rules, comparisons and restricted aggregates | 01, 04 |
| RE-08 | [#169](https://github.com/mylonasc/gestaltdb/issues/169) | Chains, directional class forms and compilation memoization | 04 |
| RE-09 | [#170](https://github.com/mylonasc/gestaltdb/issues/170) | Ground-denial/conflict validation; signed premises deferred | 07, 08 |
| RE-10 | [#171](https://github.com/mylonasc/gestaltdb/issues/171) | Scoped stratified absence | 07, 09 |
| RE-11 | [#172](https://github.com/mylonasc/gestaltdb/issues/172) | Snapshot-local equality, inequality and functionality subset | 07, 09 |
| RE-12 | [#173](https://github.com/mylonasc/gestaltdb/issues/173) | Demand queries and identity-bound caching | 04, 08 |
| RE-13 | [#174](https://github.com/mylonasc/gestaltdb/issues/174) | Explicit graph/query/sampler handoff | 08, 12 |
| RE-14 | [#175](https://github.com/mylonasc/gestaltdb/issues/175) | Recoverable point generations and compare-and-publish | 01, 05, 06 |
| RE-15 | [#176](https://github.com/mylonasc/gestaltdb/issues/176) | Bounded supports/dependencies and insertions | 04, 14 |
| RE-16 | [#177](https://github.com/mylonasc/gestaltdb/issues/177) | DRed-style deletion and explicit rule-change rebuild | 15, 10, 11 |
| RE-17 | [#178](https://github.com/mylonasc/gestaltdb/issues/178) | Pinned catalog and compatibility gates | 14, 15, 16 |
| RE-18 | [#179](https://github.com/mylonasc/gestaltdb/issues/179) | Incremental correctness/recovery workload gates | 16, 17 |
| RE-19 | [#180](https://github.com/mylonasc/gestaltdb/issues/180) | Interval-set and support-segment algebra | 01, 15 |
| RE-20 | [#181](https://github.com/mylonasc/gestaltdb/issues/181) | Change-segment range closure and scoped evidence | 19, 08, 11 |
| RE-21 | [#182](https://github.com/mylonasc/gestaltdb/issues/182) | Segment-memoized updates and interval publication | 16, 20, 14 |
| RE-22 | [#183](https://github.com/mylonasc/gestaltdb/issues/183) | Temporal conformance and audit scenarios | 20, 21 |
| RE-23 | [#184](https://github.com/mylonasc/gestaltdb/issues/184) | Gated named-profile matrix, not complete OWL RL | 09, 11, 22 |
| RE-24 | [#185](https://github.com/mylonasc/gestaltdb/issues/185) | Experimental bounded EL feasibility | 23 |
| RE-25 | [#186](https://github.com/mylonasc/gestaltdb/issues/186) | Context/modal/confidence design gates only | 22 |
| RE-26 | [#187](https://github.com/mylonasc/gestaltdb/issues/187) | Measured advanced-runtime/spill deferrals | 06, 18, 22 |
| RE-27 | [#188](https://github.com/mylonasc/gestaltdb/issues/188) | Bounded ranked witnesses and closure checkpoint contracts | 18, 22 |

## 6. Evidence catalogue for the live register

Paths are repository-relative. The register uses these keys to cite implementation, tests, and measurements. A passing test establishes its declared fragment, not a general performance or standards guarantee.

| Key | Implementation / decision | Tests / measurements |
| --- | --- | --- |
| F | `src/gestaltdb/epistemic_engine.py`, `src/gestaltdb/epistemic.py` | `tests/test_epistemic.py`, `tests/test_temporal_epistemic_workflow.py` |
| R | `src/gestaltdb/reasoning/engine.py`, `src/gestaltdb/reasoning/typed.py` | `tests/test_reasoning_engine.py`, `tests/test_reasoning_typed.py`, `tests/test_reasoning_negation.py` |
| B | `src/gestaltdb/reasoning/batches.py`, `src/gestaltdb/reasoning/adapters/arrow.py` | `tests/test_reasoning_batches.py`, `tests/test_reasoning_arrow.py` |
| P | `src/gestaltdb/reasoning/plans.py`, `src/gestaltdb/reasoning/relational.py` | `tests/test_reasoning_plans.py`, `tests/test_reasoning_relational.py` |
| O | `src/gestaltdb/ontology/compiler.py`, `src/gestaltdb/ontology/adapters/rdf.py`, `docs/ontology.rst` | `tests/test_ontology_compiler.py`, `tests/test_ontology_chains.py`, `tests/test_ontology_restrictions.py`, `tests/test_ontology_rdf.py`, `tests/test_ontology_conformance.py` |
| E | `src/gestaltdb/reasoning/equality.py` | `tests/test_reasoning_equality.py` |
| V | `src/gestaltdb/reasoning/validation.py`, `src/gestaltdb/reasoning/structural.py` | `tests/test_reasoning_validation.py`, `tests/test_reasoning_structural.py` |
| U | `src/gestaltdb/reasoning/signed.py`, `src/gestaltdb/reasoning/adapters/signed.py`, `src/gestaltdb/reasoning/adapters/signed_range.py`, `src/gestaltdb/reasoning/adapters/conflicts.py`, `docs/reasoning-validation.rst` | `tests/test_reasoning_signed.py`, `tests/test_reasoning_signed_range.py`, `tests/test_reasoning_conflicts.py` |
| Y | `src/gestaltdb/reasoning/identity.py`, `src/gestaltdb/reasoning/adapters/identity_history.py`, `docs/counterparty-reconciliation.rst` | `tests/test_reasoning_identity.py`, `tests/test_reasoning_identity_history.py`, `tests/test_counterparty_reconciliation.py` |
| M | `src/gestaltdb/reasoning/maintenance.py`, `src/gestaltdb/_graph/truth_maintenance.py` | `tests/test_reasoning_maintenance.py`, `tests/test_reasoning_deletion.py`, `tests/test_truth_maintenance.py`, `tests/test_reasoning_dependency_lookups.py` |
| S | `src/gestaltdb/reasoning/adapters/session_store.py`, `src/gestaltdb/reasoning/adapters/authenticated_sessions.py` | `tests/test_reasoning_sessions_durable.py`, `tests/test_reasoning_authenticated_sessions.py`, `tests/test_reasoning_crash_evidence.py` |
| G | `src/gestaltdb/reasoning/adapters/publication.py`, `src/gestaltdb/reasoning/adapters/range_publication.py`, `src/gestaltdb/reasoning/generation.py` | `tests/test_reasoning_generations.py`, `tests/test_reasoning_publication_freshness.py`, `tests/test_reasoning_bound_range_publication.py` |
| I | `src/gestaltdb/reasoning/intervals.py`, `src/gestaltdb/reasoning/temporal_closure.py`, `src/gestaltdb/reasoning/temporal_sweep.py` | `tests/test_reasoning_intervals.py`, `tests/test_reasoning_temporal.py`, `tests/test_reasoning_temporal_negation_aggregates.py`, `tests/test_reasoning_conformance.py` |
| X | `src/gestaltdb/reasoning/explanations.py`, `src/gestaltdb/reasoning/typed_proofs.py` | `tests/test_reasoning_explanations.py`, `tests/test_reasoning_typed_proofs.py` |
| N | `src/gestaltdb/reasoning/adapters/native.py`, `src/gestaltdb/reasoning/adapters/native_locator_claims.py`, `src/gestaltdb/reasoning/adapters/native_claims.py` | `tests/test_reasoning_native_scan.py`, `tests/test_reasoning_native_locator_claims.py`, `tests/test_reasoning_native_claims.py` |
| Q | `src/gestaltdb/reasoning/demand.py`, `src/gestaltdb/reasoning/adapters/frontier.py`, `src/gestaltdb/reasoning/adapters/queries.py` | `tests/test_reasoning_demand.py`, `tests/test_reasoning_frontier.py`, `tests/test_reasoning_queries.py` |
| T | `src/gestaltdb/reasoning/terms.py`, `src/gestaltdb/reasoning/typed.py` | `tests/test_reasoning_terms.py`, `tests/test_reasoning_typed.py`, `tests/test_reasoning_aggregate_rows.py`, `tests/test_reasoning_expansion.py` |
| A | `src/gestaltdb/reasoning/adapters/polars.py` | `tests/test_reasoning_polars.py`, `benchmarks/results/reasoning-re03-comparison.json` |
| C | `src/gestaltdb/reasoning/profiles.py`, `src/gestaltdb/reasoning/scopes.py`, `src/gestaltdb/reasoning/scale.py` | `tests/test_reasoning_profiles.py`, `tests/test_reasoning_scopes.py`, `tests/test_reasoning_scale.py`, `planning/reasoning-engine/design-dispositions.md` |
| L | `src/gestaltdb/reasoning/el.py` | `tests/test_reasoning_el.py` |
| H | `src/gestaltdb/temporal_engine.py`, `src/gestaltdb/kvstores.py`, `src/gestaltdb/modal.py` | `tests/test_readview.py`, `tests/test_graphdb_versions.py`, `tests/test_modal.py`, `tests/test_pyrex_verifiable_snapshots.py` |
| K | `src/gestaltdb/ingestion_service.py`, `src/gestaltdb/_graph/ingest_edges.py` | `tests/test_ingestion_service.py`, `tests/test_ingestion.py` |
| Z | `benchmarks/reasoning_pipeline.py`, `benchmarks/reasoning_maintenance.py`, `benchmarks/reasoning_temporal.py`, `benchmarks/reasoning_frontier_pipeline.py` | `tests/test_reasoning_pipeline_benchmark.py`, `tests/test_reasoning_matrix.py`, `tests/test_reasoning_frontier_pipeline.py` |

<a name="7-live-136-feature-register-excel-source"></a>

## 7. Live 136-feature register

See the [reasoning feature tracker in Google Sheets](https://docs.google.com/spreadsheets/d/1pepdtWs8E32yY_EqWIpftSMYiNjSw92TJup98PiwBTU/edit?usp=sharing) for the spreadsheet view, including stable GR IDs, original construct names and original acceptance criteria.

**Available** means implemented for the scope stated here; **Partial** means a broader criterion remains unmet; **Experimental** means prototype-only; **Deferred** means not implemented/selected for delivery, not necessarily actively pending. Suggested native layers in the original audit are proposals, not requirements to reimplement correct Python behavior. Explicitly native/scale criteria remain partial/deferred where unproven. No row status is inferred merely from a closed RE issue.

| ID | Construct | Status | Evidence | Delivered scope / remaining boundary |
| --- | --- | --- | --- | --- |
| GR-001 | Stable entity & relationship IDs | Available | F,H | Stable external IDs and immutable version identities survive reopen. |
| GR-002 | Typed binary relationships | Available | R,H | Stored directed typed adjacency and binary fact relations. |
| GR-003 | Subject-predicate-object claims | Available | F | Sourced claims remain separate from mutable graph edges. |
| GR-004 | Positive/negative evidence | Available | F,U | Independent claim polarity with supported/refuted/both/unknown status. A negative claim is data; a `Denied` premise explicitly matches that evidence. |
| GR-005 | Sourced claim metadata | Available | F | Agent/source/world/confidence persisted; confidence is metadata. |
| GR-006 | Bitemporal immutable versions | Available | F,H | Append-only versions and valid/system horizons. |
| GR-007 | Arbitrary-arity internal relations | Available | T | Executable typed n-ary facts/rules; structural relational IR remains a separate surface. |
| GR-008 | Typed literals in rules | Available | T | Strict finite literal vocabulary and comparisons, no implicit entity/literal coercion. |
| GR-009 | Integer symbol/entity dictionary | Available | B | Deterministic snapshot-local uint64 IDs; not a persistent/native symbol service. |
| GR-010 | Base vs inferred fact stores | Available | G,M | Explicit managed derived worlds/generations preserve authoritative base claims. |
| GR-011 | Canonical fact identity | Available | F,B | Proposition/fact identity is distinct from independent evidence IDs. |
| GR-012 | Deduplicated set relations | Available | B,R | Exact bounded set membership and iteration deduplication; no unlimited-scale guarantee. |
| GR-013 | Equality/equivalence facts | Available | E | Explicit snapshot-local equality links and rewrite. |
| GR-014 | Equivalence-class representatives | Available | E | Canonical smallest-member aliases, explicit deletion rebuild. |
| GR-015 | Context-scoped fact partitions | Available | B,G | Explicit context/dictionary/source identities; contexts never join implicitly. |
| GR-016 | Compressed columnar fact segments | Partial | B,C | Compact contiguous buffers exist; compressed spill/reload executor deferred. |
| GR-017 | Predicate-indexed relation scan | Available | N,R | Pinned predicate extraction and explicit native prefixes; complete native catalog authentication retained. |
| GR-018 | Variable binding & unification | Available | R | Constants/repeated variables checked in binary/typed engines. |
| GR-019 | Selection & projection | Available | T,A | Typed filters and optional batched Polars projection/selection. |
| GR-020 | Multi-relation equijoins | Available | R,T | Indexed multi-atom joins in supported binary/n-ary fragments. |
| GR-021 | Hash join | Partial | A,P | Native Polars equijoin and Python hashed indexes; no explicit partitioned hash-join runtime contract. |
| GR-022 | Index nested-loop join | Available | R,P | Bound endpoint/position buckets and exact probes avoid unbound relation scans. |
| GR-023 | Sort-merge join | Deferred | C | No dedicated selectable sorted-batch reasoning operator; benchmark-gated. |
| GR-024 | Semi-join | Experimental | A | Internal bounded Polars semi-join; not a general public native algebra. |
| GR-025 | Anti-join | Available | R,A | Exact scoped stratified absence; Polars internal anti-join is set difference, not user NAF. |
| GR-026 | Union and distinct | Available | B,R | Exact set union/dedup across alternatives and rounds. |
| GR-027 | Difference | Available | B,A | Stable/new delta difference and optional native column operations. |
| GR-028 | Group/reduce | Available | T | Nonrecursive aggregate stratum with explicit grouping/type semantics. |
| GR-029 | Typed arithmetic/comparisons | Partial | T | Kind-strict comparisons/reductions exist; general arithmetic-expression rule algebra absent. |
| GR-030 | Predicate-position variables | Available | T | Controlled explicit finite-domain expansion, not implicit unrestricted predicates. |
| GR-031 | Cost-based join ordering | Deferred | P,C | Current smallest-bound-bucket heuristic is not a general cost model/operator optimizer. |
| GR-032 | Cardinality/selectivity statistics | Partial | P | Optional relation/bucket/skew observations; no persistent multicolumn optimizer statistics. |
| GR-033 | Vectorized batch executor | Experimental | A | Explicit binary closure-only Polars native operators; Python fixpoint orchestration remains. |
| GR-034 | Worst-case-optimal multiway joins | Deferred | C | No dedicated multiway join engine; retain measured revisit gate. |
| GR-035 | Safe positive Horn rules | Available | R | Unsafe heads rejected before execution. |
| GR-036 | Recursive rules and fixpoint | Available | R | Bounded least fixpoint over supported finite positive programs. |
| GR-037 | Semi-naive delta filtering | Available | R | Delta-sensitive evaluation with exact dedup. |
| GR-038 | Per-atom delta-join variants | Available | R,P | Explicit body-position pivots and prepared delta occurrences. |
| GR-039 | Stable/delta/new relation lifecycle | Available | B,R | Immutable/reference relation generations and exact per-round new sets; not persistent native delta stores. |
| GR-040 | Rule dependency graph | Available | P,T | Positive/negative predicate dependencies and explicit safety checks. |
| GR-041 | SCC and stratum scheduling | Available | P,T | Prepared positive SCCs and typed stratification; negative cycles rejected. |
| GR-042 | Rule IR compilation | Partial | P | Reusable binary compiled schedules/inspection; no common executable relational IR for every typed feature. |
| GR-043 | Typed term normalization | Partial | T | Constants/variables/strict literals normalized; arbitrary structured terms absent. |
| GR-044 | Stratified negation | Available | R,T | Explicit closed predicates and completed lower-stratum checks. |
| GR-045 | Safe recursive aggregates | Partial | T,C | Safe nonrecursive aggregate stratum delivered; recursive/lattice aggregates deferred. |
| GR-046 | Existential witnesses (bounded) | Experimental | L | Experimental bounded EL completion/witness identity and termination oracle; not production existential Datalog. |
| GR-047 | Goal-directed evaluation | Available | Q | Demand-specialized answers and authenticated positive binary frontiers. |
| GR-048 | Magic set/demand rewriting | Available | Q | Explicit supported-fragment specialization with full-answer parity. |
| GR-049 | Parallel rule execution | Deferred | A,C | Polars native threading is not a parallel rule scheduler or demonstrated scaling contract. |
| GR-050 | Work-queue-driven inference | Available | R,M | Predicate-triggered round dispatch and changed-predicate insertion scheduling; no asynchronous native queue. |
| GR-051 | Multi-head normalization | Available | T | Explicit normalization to single-head rules. |
| GR-052 | Class assertions | Available | O,Y | Explicit class membership vocabulary and graph mapping; identity declarations read class membership under `TYPE_PREDICATE`. |
| GR-053 | Subclass closure | Available | O | Named subclass inheritance compiled to recursive Horn rules. |
| GR-054 | Subproperty closure | Available | O | Named subproperty propagation under selected profile. |
| GR-055 | Domain & range | Available | O | Entail membership from subjects/objects; not shape validation. |
| GR-056 | Inverse & symmetric | Available | O | Directional generated Horn rules with exact axiom origins. |
| GR-057 | Transitive relationships | Partial | O,A | Correct indexed closure and optional Polars prototype; no general native performance certification. |
| GR-058 | Reflexive/irreflexive | Available | O,V | Scoped reflexivity plus explicit irreflexive-conflict reports; no unscoped reflexivity. |
| GR-059 | Equivalent classes/properties | Available | O | Named bidirectional implications, not general anonymous OWL equivalence. |
| GR-060 | Property chains | Partial | O | Ordered chains of two to eight links compile to Horn rules; arbitrary-length chains remain unsupported. |
| GR-061 | Disjoint classes/properties | Partial | V,O,U | Class disjointness and named disjoint-object-property conflicts are reported as validation, not denials; general OWL property expressions remain unsupported. |
| GR-062 | sameAs / differentFrom | Available | E | Scoped links, canonicalization and inequality evidence; no physical merge. |
| GR-063 | Functional/inverse functional | Partial | E,V,Y | Functional conflict reports and scoped entity-only identity resolution with opt-in explicit `SameAs` links; no general OWL identity entailment. |
| GR-064 | Intersection/union class expressions | Partial | O | Horn-safe directional named forms; disjunctive heads/complements not inferred. |
| GR-065 | Complement class expressions | Deferred | C | No general complement semantics; scoped absence is not OWL complement. |
| GR-066 | Existential class restrictions | Experimental | L | Bounded selected EL feasibility only; general ontology compiler restrictions deferred. |
| GR-067 | Universal class restrictions | Partial | O | Named `allValuesFrom` subclass restrictions classify existing fillers. General anonymous expressions and filler generation are unsupported. |
| GR-068 | Value/self restrictions | Partial | O | Named `hasValue`/`hasSelf` subclass restrictions and explicit `ClassifyFromValue`/`ClassifyFromSelf` converses; no general anonymous expressions. |
| GR-069 | Cardinality constraints | Partial | V,Y,C | Closed-class fact-count validation and observed distinct filler counts modulo known equality; not OWL cardinality entailment. |
| GR-070 | HasKey identity | Partial | Y,O | Named, class-scoped entity keys report matches and can emit explicit `SameAs` links. General OWL/datatype keys and physical merges are unsupported. |
| GR-071 | Ontology satisfiability | Partial | V,L | Static subclass/disjoint class conflicts and experimental EL oracle; not complete satisfiability. |
| GR-072 | Complete OWL2 DL reasoning | Deferred | C,L | Explicit research non-goal, no production DL/JVM reasoner. |
| GR-073 | Immutable rule justifications | Available | F,M | Stored rule/premise versions and exact historical explanation evidence. |
| GR-074 | Multiple independent supports | Available | M,S | Bounded all-support maintenance and exact assertion-version multiplicity. |
| GR-075 | Historical explanation graphs | Available | F,X | Historical claim/rule versions and bounded typed witnesses are distinct supported contracts. |
| GR-076 | Premise→conclusion dependencies | Available | M | Persisted reconciliation metadata and reusable standalone reverse dependency index. |
| GR-077 | Rule→conclusion dependencies | Available | M | Rule dependency lookups and explicit revision invalidation; local stratum optimization not implied. |
| GR-078 | Support counts | Available | M,S | Counts derive from deduplicated support/version identities; counts alone never decide recursive deletion. |
| GR-079 | Deletion-and-rederivation | Available | M | DRed-style overdeletion/rederivation with recursive-cycle oracle parity. |
| GR-080 | Backward/forward incremental deletion | Deferred | C | Compared/revisit decision recorded; no second B/F executor delivered. |
| GR-081 | Signed differential updates | Deferred | C | Logical evidence deltas exist; no signed-multiplicity differential runtime. |
| GR-082 | Materialization generations | Available | G | Staged point and bound interval publication with source/target guards. |
| GR-083 | Incremental rule changes | Partial | M,G | Revision-bound invalidation/rebuild correctness; localized affected-stratum rule maintenance absent. |
| GR-084 | Minimal explanations | Partial | X | Deterministic bounded one-step minimum-premise selection; global recursive minimality deferred. |
| GR-085 | Ranked provenance | Partial | X,C | Deterministic top-k one-step supports; no probabilistic semiring propagation. |
| GR-086 | Four-valued claim status | Available | F | Unknown/support/refutation/both remain distinct. |
| GR-087 | Explicit negative rule premises | Partial | U | Bounded `Denied` premises match explicit negative evidence in a separate signed evaluator and point/range adapters. No negation as failure, aggregates, or stored-rule dispatch in that evaluator. |
| GR-088 | Negation as failure | Available | R,T | Absence only under explicit stratified closed predicates. |
| GR-089 | Class disjointness conflicts | Available | V,U | Bounded non-explosive conflict reports; pinned validation retains verified premise supports. |
| GR-090 | Inequality conflicts | Available | E,U | DifferentFrom versus equality-path evidence reported in scope; pinned conflicts retain exact premise provenance. |
| GR-091 | Functional property checks | Available | E,Y,V,U | Functional conflict checking and named identity resolution are distinct. Opt-in equality links do not merge records. |
| GR-092 | Datatype canonicalization | Available | T | Strict finite lexical/value vocabulary including instant microseconds; not full RDF datatype facets. |
| GR-093 | Constraint provenance | Partial | V,U | Logical supporting facts, canonical constraint IDs, and pinned claim-version supports. Caller-supplied `AxiomRef` metadata is not authenticated axiom provenance. |
| GR-094 | Classical/paraconsistent profiles | Partial | C,V | Explicit named non-explosive profiles/gates; no general selectable classical OWL calculus. |
| GR-095 | Predicate-level closed-world scope | Available | T,R | Explicit closed declarations and negative-cycle rejection. |
| GR-096 | SHACL-style validation kernels | Partial | V | Required/cardinality/literal-kind/choice kernels on closed classes; not SHACL shape language. |
| GR-097 | Probabilistic/fuzzy reasoning | Deferred | C | No approved calculus; #124/#128 remain separate proposals. |
| GR-098 | Half-open valid intervals | Available | I,H | Exact half-open overlap/intersection, touching bounds and unbounded ends. |
| GR-099 | System time horizons | Available | F,H | Pinned commit prefixes and historical correction/retraction replay. |
| GR-100 | Consistent read-view provenance | Available | H,G | Explicit authenticated source identity and compatible generation admission; capabilities differ by backend. |
| GR-101 | Temporal premise intersection | Available | I | Per-segment valid-time evidence and gap-preserving support intersections. |
| GR-102 | Bounded modal accessibility | Available | F,H | Separate finite belief/knowledge/modal frames with bounds. |
| GR-103 | Temporal delta relations | Partial | I | Active-set event sweep and unchanged-segment reuse; not general native temporal delta relations. |
| GR-104 | Interval sets preserving gaps | Available | I | Disjoint interval unions retain unsupported gaps. |
| GR-105 | Temporal coalescing | Available | I | Truth unions and equal-support segment coalescing are explicitly distinct. |
| GR-106 | Native interval join | Deferred | I,C | Scalar interval algebra/change segments exist; no native batched interval join executor. |
| GR-107 | Full-range temporal closure | Available | I | Every supported change segment evaluated, including selected absence/aggregates; not single-point sampling. |
| GR-108 | World-qualifier on native joins | Partial | N,B | Native world-prefix extraction/context binding; reasoning joins still scoped Python or explicit Polars, not general native world joins. |
| GR-109 | Cross-world inference policies | Partial | C | Default-deny explicit grant values/gates exist; general inheritance evaluation deferred. |
| GR-110 | Confidence combination policy | Partial | C | Approval gate prevents accidental probability semantics; no approved combination/retraction calculus. |
| GR-111 | Temporal modal closure | Deferred | C,H | Bounded point modal evaluation exists; no general temporal-modal closure executor. |
| GR-112 | Native columnar ingest | Available | K | Optional PyRex native payload writer preserved; ingestion is not native inference. |
| GR-113 | Batched indexed scan | Available | N | Explicit native prefix/range index scans with bounds, snapshot lifetime and full source admission. |
| GR-114 | MultiGet batch | Deferred | N,H | No admitted native multi-key reasoning read API; prefix batches/point materialization are different operations. |
| GR-115 | Arrow C Data/C Stream bridge | Available | B | Explicit capsule exchange and ownership checks; imports validate/copy as documented. |
| GR-116 | Native symbol dictionary | Partial | B | Snapshot-local Python dictionary/compact IDs exist; no bespoke native encoding service. |
| GR-117 | Native compact working relations | Experimental | B,A | Compact buffers and optional Polars native columns; not production general native relation storage. |
| GR-118 | Native joins & delta loops | Partial | A | Native Polars joins with Python round orchestration; million-row native-loop criterion unproven. |
| GR-119 | Multithreaded hash/merge joins | Partial | A,C | Optional native threading measurements exist; no admitted scaling/strategy guarantee. |
| GR-120 | Atomic derived generation swap | Available | G | Guarded visibility-marked old-or-new point/range publication, not arbitrary persistent native stores. |
| GR-121 | Spilling & memory budgets | Deferred | C | Explicit budget policy only; no spill engine or hard RSS bound. |
| GR-122 | GIL-free batch execution | Partial | A,N | Optional native batch calls; Python fixpoint/decoding remains, no whole-run GIL-free guarantee. |
| GR-123 | Native instrumentation | Partial | P,A,N | Wrapper/operator work/time counters; not complete native allocator/copy/backend-I/O instrumentation. |
| GR-124 | Cancellation and time limits | Partial | R,G | Cooperative cancellation/bounded work fails without partial publication; native calls/sorts/blocking iterators not forcibly interrupted. |
| GR-125 | Zero-copy ownership/lifetime tests | Available | B,N | Arrow buffer/snapshot release, ownership, foreign-source and cancellation tests; not universal zero-copy operation. |
| GR-126 | Bounded resource controls | Available | R,G | Input/facts/rules/rounds/candidate/proof/publication limits; resource units remain explicit. |
| GR-127 | Reasoning plan inspection | Available | P | Binary prepared/runtime inspection with heuristic estimates/actual work; telemetry opt-in. |
| GR-128 | Soundness differential tests | Available | R,O,M,I | Independent grounding/ontology/update/point-range comparisons under declared fragments. |
| GR-129 | Completeness profile tests | Available | O,C | Selected named-profile oracle/conformance corpus; no complete RDFS/OWL standards badge. |
| GR-130 | Deterministic repeated-run tests | Available | R,V | Deterministic logical closure/report ordering and retry tests; freshly allocated version IDs need not match. |
| GR-131 | Native/Python property tests | Experimental | A | Randomized Polars/reference closure parity for prototype fragment; no bespoke native engine exists. |
| GR-132 | RDF/OWL import normalization | Partial | O | Bounded offline forms include ordered chains and named restrictions, with separate disjoint-property constraints and identity declarations. No general RDF/OWL, ABox, existential, or complement import semantics. |
| GR-133 | Inference-specific benchmark suite | Available | Z | Separate extraction/evaluation/update/range/publication evidence; measured workloads only. |
| GR-134 | Operator-level timing/memory | Partial | P,Z | Timings/work/whole-worker RSS exist; not complete per-operator CPU/allocation/spill/backend-I/O accounting. |
| GR-135 | Snapshot/plan compatibility checks | Available | P,G,S | Exact program/catalog/source/policy/dictionary identities and stale-generation rejection. |
| GR-136 | Recovery/checkpoint | Partial | S,X,G | Durable session/closure recovery, checks and explicit discard; no arbitrary long-running native computation resume. |

## 8. Synchronization, validation and historical evidence

### Update workflow

1. Update this file's review timestamp/source SHA, relevant current/delivery/pending rows and GR dispositions after checking code/tests and GitHub.
2. Update `planning/reasoning-engine/roadmap.json` delivery metadata and `tracking-status.json` only when their checked fields change. They are supporting machine indexes, not competing narrative roadmaps.
3. Update the Google Sheets tracker linked in section 7 to match the reviewed changes. Preserve original acceptance criteria, priorities and ownership metadata. CI validates the in-repository register and its evidence without contacting Google Sheets; it does not check live spreadsheet contents.
4. Run `uv run python planning/reasoning-engine/check_roadmap.py`, `uv run python planning/reasoning-engine/check_tracking.py`, and `uv run pytest -q tests/test_reasoning_tracker.py tests/test_ci_workflow_policy.py`. Use `check_tracking.py --github` for a read-only comparison with live GitHub.

### Reference material

- Preserve the original GR IDs and acceptance criteria. See the
  [baseline assessment](planning/reasoning-engine/source-assessment.md) and
  [original workbook](https://github.com/mylonasc/gestaltdb/blob/3403530adf186cf79d6426829d3be8bf8898f6f3/gestaltdb_reasoning_feature_tracker.xlsx).
- See [design dispositions](planning/reasoning-engine/design-dispositions.md)
  for the rationale behind experimental and deferred capabilities. Prior review
  and validation logs are available in Git history.
