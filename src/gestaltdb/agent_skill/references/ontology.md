# Ontology reasoning

Import from `gestaltdb.ontology` and `gestaltdb.reasoning`, not the package root.
The default is a bounded, read-only, positive-Datalog closure over named entities.
It needs no embedded backend or solver extra. The existing package initializer
still loads other GestaltDB subsystems; separate installation is not promised.

See the [ontology guide](https://mylonasc.github.io/gestaltdb/ontology.html) for
the complete supported fragment and offline RDF import rules. Use the packaged
`datalog` and `temporal_reasoning` topics for standalone rules and interval
closure. [Database integration workflows](https://mylonasc.github.io/gestaltdb/reasoning-workflows.html)
cover explicit source selection, saved state, and guarded publication. Ordinary
extraction and indexed Python remain the defaults.

```python
from gestaltdb.ontology import Domain, Ontology, SubClassOf, TYPE_PREDICATE, compile_ontology
from gestaltdb.reasoning import DatalogEngine, Fact, ReasoningLimits

plan = compile_ontology(Ontology("people", [
    Domain("worksFor", "Researcher"),
    SubClassOf("Researcher", "Person"),
]))
result = DatalogEngine().evaluate(
    plan.program, [Fact("alice", "worksFor", "acme")],
    limits=ReasoningLimits(), collect_proofs=True,
)
person = Fact("alice", TYPE_PREDICATE, "Person")
assert person in result
assert not result.explain(person).truncated
```

The named fragment includes subclass/subproperty, equivalence, domain/range,
inverse, symmetric and transitive properties, left-side class
conjunction/disjunction, and scoped reflexivity. `PropertyChain` represents
two links; `PropertyChainN` compiles ordered chains of two to eight links.
Named `allValuesFrom`, `hasValue`, and `hasSelf` subclass restrictions are also
supported. Converse classification for value/self requires the explicit
`ClassifyFromValue` or `ClassifyFromSelf` axiom.

This is not full RDFS or OWL. The compiler does not generate existential
fillers or accept general anonymous class expressions. Domain/range infer
types, not required-field constraints; missing input is not false. Offline RDF
import admits only documented forms and keeps validation constraints and
identity declarations separate from the compiled rules. Identity resolution is
report-only by default; opt-in inference creates explicit `SameAs` links rather
than merging records.

```python
from gestaltdb.ontology import Ontology, PropertyChainN, compile_ontology
from gestaltdb.reasoning import DatalogEngine, Fact, ReasoningLimits

schema = Ontology("routes", [PropertyChainN(("step", "step", "step"), "threeHops")])
facts = [Fact("a", "step", "b"), Fact("b", "step", "c"), Fact("c", "step", "d")]
result = DatalogEngine().evaluate(compile_ontology(schema).program, facts, limits=ReasoningLimits())
assert Fact("a", "threeHops", "d") in result
```

`Variable("x")` is a rule variable; string `"?x"` remains a constant. Logical
facts are deduplicated. Resource exhaustion raises `ReasoningLimitError`, never
returns successful partial closure. Proof limits truncate explanations only;
one witness is not an all-supports or deletion-maintenance index.

For temporal claims use `gestaltdb.reasoning.adapters.claims.PinnedClaimSource`
with an existing `graph.temporal.open_read_view(graph, manifest=graph.manifest, database_id=graph.database_id, ...)`, explicit world, `ClaimSelection`,
`ClaimMapping` and the compiled ontology revision. It returns a context-bound,
point-scoped result, excludes recognized derived inputs by default and never
publishes claims. Do not concatenate evidence from incompatible contexts.
Close sources and graph handles explicitly. Stale indexes require a separate
caller-managed rebuild. Claim extraction can dominate kernel time; do not infer
bulk-read performance from standalone reasoning benchmarks.

## Explicit optional boundaries

The experimental `gestaltdb.reasoning.adapters.polars.PolarsDatalogPrototype`
(`gestaltdb[polars]`) returns a closure-only `PolarsRun` for explicit in-memory
contexts. It is not the default evaluator: no witnesses, source authentication,
publication or maintenance; its row-work budgets differ from indexed Python.
`gestaltdb.reasoning.plans` provides opt-in `PreparedProgram`/`PlannedDatalogEngine`
with exact compilation identities, positive SCC scheduling and bounded native
witnesses. Detailed index telemetry is optional; iteration limits count component
rounds rather than the default global rounds. It performs no source authentication
or publication and does not change the default evaluator.
`gestaltdb.reasoning.adapters.batched.PinnedBatchedClaimSource` yields bounded
`ExtractionRequest` batches with exact version-ID evidence under the same pinned
view, recording pushdown mode and verification counts; LevelDB snapshot requests
fail closed. `gestaltdb.reasoning.adapters.native.NativeKeyScan` consumes audited
`scan_arrow` streams on capable plain PyRex handles as copied raw batches;
decoding and visibility mapping stay caller-owned. Install
`gestaltdb[rocksdb,arrow]` for a supported setup (`pyrex-rocksdb>=0.7.1`). Raw
scan support is not authenticated claim admission.

- `gestaltdb.ontology.adapters.rdf`: install `gestaltdb[rdf]`; pass an in-memory
  `RDFDocument` and absolute `ontology_id` to `import_rdf`. Imports resolve only
  through an explicit document map. Unsupported logic fails strictly; permissive
  reports are marked incomplete and require explicit opt-in to compile. No URL
  loading, JSON-LD contexts, XML DTD/entities or automatic `owl:imports` fetches.
- `gestaltdb.reasoning.adapters.temporal_typed`: `PinnedTemporalTypedSource` and
  `project_temporal_range` project attributed temporal `NodeVersion`,
  `EdgeVersion`, and optional `ClaimVersion` records (`TypedGraphMapping` +
  `ClaimProjectionMapping`) from a pinned `GraphReadView` into deterministic
  `TypedFact` / `TemporalFact` inputs carrying exact source `version_id`
  provenance for `GenericEngine` and `temporal_closure`.
- `gestaltdb.reasoning.adapters.graph`: borrow an open verifiable
  `graph.current_read_view(require_verifiable=True)` with `PinnedGraphSource` and
  explicit `GraphMapping` allowlists for labels, edge types and entity-valued node
  properties. This never reads temporal claims. The scoped result filters logical
  triples via `match` and samples distinct inferred endpoints via
  `sample_neighbors(node, predicate=..., direction="out", fanout=..., seed=...)`.
  Expansion precedes fanout; parallel edges/proofs do not multiply weights. This
  is not a Cypher rewrite or an array-sampler mutation.
- `gestaltdb.reasoning.adapters.composed.ComposedReasoningContext`: compose a
  pinned `EqualityScope` (via `from_identity_history` or `from_equality_scope`
  with explicit links / `sameAs` claims), positive/signed `temporal_closure`
  (`evaluate_temporal_closure`, `evaluate_signed_closure`), and `modal-epistemic`
  evaluation (`evaluate_modal`) over one shared `GraphReadView` and provenance
  digest without mutating stored claims. Proof traces (`explain_segment`) keep
  observed `ClaimSupport`s, `EqualityStep` alias justifications, and derived
  `SignedExplanation` nodes strictly separated. `PinnedClaimSource`,
  `temporal_closure.evaluate_range`, `evaluate_signed_range`, and
  `evaluate_modal` also accept an optional `canonical_mapping` directly.
- `gestaltdb.reasoning.adapters.publication.reconcile_point`: explicitly
  recompute latest positive base evidence under the temporal writer lock and
  reconcile a managed namespace in a **separate target world**. Validity is just
  `[t, t+1 microsecond)`. No stale result or arbitrary output interval is accepted.
  Whole closure recomputation handles cyclic self-support, independent support
  removal and revision changes. Nontransactional interrupted publications can
  require explicit quiesced orphan reclamation/index rebuilding before retry;
  no silent repair occurs. Use the publication Sphinx guide for that workflow.

Interval closure (`docs/reasoning-temporal.rst`) and support maintenance
(`docs/reasoning-maintenance.rst`) have explicit standalone contracts. They are
not automatically enabled by this ontology adapter, nor do they imply automatic
query rewriting or weighted sampler integration.

`docs/reasoning-range-tutorial.rst` has complete standalone range absence,
aggregation, update and segment-scoped equality examples. Logical conclusions
remain complete when proof storage truncates; inspect `proofs_truncated` and
`missing_evidence()`. `verify_closure` checks the supplied program/base result,
not the authenticity of a database source. Finite-range source admission and
bound interval publication remain explicit separate adapters.
