.. _temporal-version-history:

Temporal history and service reference
=======================================

Start with :doc:`temporal-introduction` for a complete two-horizon example,
:doc:`temporal-updates` for interval corrections/retractions and index freshness,
or :doc:`temporal-reads` for pinned reads and historical Cypher. This reference
retains detailed temporal publication, integrity and shared claim/rule contracts.
Recovery and migration procedures live in :doc:`operations`.

Unless a block creates its own graph, the code below is a **reference fragment**
using an open ``graph`` and the named values from its surrounding explanation.
It is not an independently runnable application. Claims and rules share temporal
commits but remain separate services, not historical graph edges.

For historical-analysis and evidence-audit workflows, the
:doc:`architecture` guide distinguishes this storage layer from temporal
inference, current read views, and reusable sampling snapshots.

GestaltDB can append immutable node and edge versions alongside its existing
mutable graph. Temporal versions use two distinct time dimensions:

* **valid time** is the half-open interval ``[start, end)`` in which a fact is
  applicable in the modeled domain;
* **system time** is the monotonically increasing UTC instant at which GestaltDB
  committed that version.

Together these dimensions are **bitemporal**: one question asks what applied at
a time, another asks what had been recorded about it by a given horizon. A
**correction** records a replacement account; a **retraction** withdraws the
selected claim/version's applicability under the temporal rules. Old records are
retained. See :doc:`glossary` for the shared vocabulary and
:doc:`reasoning-temporal` for computing intervals of inferred conclusions rather
than merely storing history.

The explicit version APIs do not update records returned by ``get_node`` or
``get_edge`` and do not change unqualified current-graph Cypher or ordinary
sampling results. Qualified historical queries use a separate view. Temporal history has
separate indexes for exact versions, logical entities, valid starts, system
times, and typed outgoing/incoming traversal.

Decoded-commit caching is scoped to the exact backend store object and bounded
to 256 entries (oldest-half eviction). Returned node/edge payloads are detached:
mutating a fetched entity does not change history or a later read. Verified
pinned backend read snapshots may reuse validated records directly. Live or
unverifiable stores recheck the visibility marker, descriptor and record bytes
before decode reuse, so missing markers and changed records are not masked by
a warm cache. These live checks still cost a commit-sized record scan; the
cache avoids repeated decoding, not all backend I/O. Separate snapshot/store
objects never share cache admission even when their GraphDB wrappers share the
cache dictionary.

Use ``graph.temporal.get_temporal_commit_metadata(commit_id)`` (or
``view.get_temporal_commit_metadata(commit_id)`` on a pinned ``GraphReadView``)
for audit reads that do not need version payloads. It returns a recursively
immutable mapping, or ``None`` for an invisible commit, with the same integrity
and supersession checks as a full commit read. It does not return or copy
node/edge payloads.

On immutable verifiable read snapshots (``LMDBReadSnapshotStore`` and
transactional ``PyRexReadSnapshotStore``) using the built-in JSON
serializer, targeted reads (``get_version_at``, ``get_versions_at``, indexed
``iter_*_versions`` and ``iter_*_versions_batch``) use a snapshot-local bounded
descriptor cache to decode only the requested ordinal(s) instead of materializing
full commits. Marker, descriptor schema, and SHA-256 existence/integrity of all
sibling envelopes are authenticated once per commit on that snapshot (either during
``open_read_view`` prefix verification or on first targeted access), while only
requested ordinals undergo full semantic version decoding. Metadata-only snapshot
reads and warm ``open_read_view()`` horizon-provenance reads skip full-commit
decoding only when prior full validation of the exact commit marker proved the
commit has no supersession links; commits with supersession links still validate
their targets. Plain non-transactional PyRex and custom or replaced serializers
fall back to full commit validation.

Claim enumeration groups temporal locators by commit, amortizing these full
checks over each group rather than each selected row. It resolves corrections
and retractions against complete logical histories at one captured horizon,
buffers the selected immutable winners, and revalidates all touched commits
before successful iterator exhaustion. Marker removal, historical rewrites and
record corruption during iteration fail the completed read; appends beyond its
horizon do not change its answers. Consumers must exhaust the iterator and
discard partial output on error. Closing an iterator early is not successful
authenticated completion.

This is an operation-local grouped-read protocol, not a backend snapshot or a
change to cache trust. Full descriptor/marker/envelope validation remains in
place on live stores, including unrelated records in touched commits. Validation
I/O is proportional to selected locators plus the sizes of touched commits, with a
constant number of full checks per touched commit. Selected locators/winners
are buffered in Python; no hard RSS bound or per-row I/O guarantee is implied.
LMDB/LevelDB/plain and transactional PyRex retain their existing distinct snapshot
capabilities. Individual version/commit reads keep their existing validation.

Assertions, Corrections, and Retractions
----------------------------------------

.. code-block:: python

   from gestaltdb.graphdb import Edge, Node
   from gestaltdb.temporal import TemporalInterval

   alice = graph.temporal.put_node_version(
       Node(node_id="alice", labels=["Person"], properties={"name": "Alice"}),
       valid=TemporalInterval.parse("2020-01-01T00:00:00Z"),
       metadata={"source": "people-import"},
   )

   corrected = graph.temporal.correct_node_version(
       Node(node_id="alice", labels=["Person"], properties={"name": "Alicia"}),
       supersedes_version_id=alice.version_id,
   )

   graph.temporal.retract_node_version(
       "alice",
       valid_from="2030-01-01T00:00:00Z",
       supersedes_version_id=corrected.version_id,
       reason="source withdrew the assertion",
   )

Corrections and retractions append records. They never modify or physically
delete the superseded payload. Omitting ``valid`` from a correction inherits the
superseded version's interval.

.. _temporal-batch-reference:

Atomic Logical Batches
----------------------

Use write descriptors from :mod:`gestaltdb.versioning` to publish several
versions under one commit ID:

.. code-block:: python

   from gestaltdb.versioning import EdgeVersionWrite, NodeVersionWrite

   commit = graph.temporal.commit_versions([
       NodeVersionWrite.assertion(Node(node_id="acme"), (0, None)),
       EdgeVersionWrite.assertion(
           Edge(
               edge_id="employment-1",
               source="alice",
               target="acme",
               properties={"type": "WORKS_FOR"},
           ),
           (0, None),
       ),
   ], metadata={"source": "hr-import"})

Retractions require an existing assertion/correction for the same entity kind
and logical ID in published temporal history, or an earlier assertion in the
same batch. Unknown identities raise ``TemporalVersionError`` before allocating
a commit ID or writing any part of the batch. Current-state records alone,
unpublished assertions, and retraction-only history do not establish temporal
identity. This validation also works with deferred indexes. Known identities
may be retracted repeatedly or over disjoint valid intervals; validity overlap
is not required. Retractions remain observable through the version-history APIs,
even though as-of entity reads return ``None`` where a retraction wins.

Transactional LMDB and transactional PyRex publish the complete batch in one
backend transaction. All filesystem-backed stores reserve commit IDs through a
durable sidecar sequence while holding a database-wide writer lock. LevelDB and
default PyRex then write the descriptor and records and publish a visibility
marker last. Records without a valid marker remain invisible. Reservations are
never reused, including when an outer backend transaction rolls back, so visible
commit IDs may contain gaps.

``list_temporal_orphans()`` reports empty reservation gaps and validated
incomplete publications. ``reclaim_temporal_orphans(through_commit=...)``
removes only unmarked artifacts through an explicit inclusive horizon, rebuilds
derived indexes, and never reuses reclaimed commit IDs. Use the recovery
procedure in :doc:`operations`; malformed unpublished data fails closed.

As-Of Resolution and Traversal
------------------------------

``get_node_version`` and ``get_edge_version`` retrieve visible versions by UUID.
``iter_node_versions`` and ``iter_edge_versions`` return append order and accept
an optional system-time or commit horizon. ``iter_node_versions_batch``,
``iter_edge_versions_batch``, and ``iter_claim_versions_batch`` (also exposed on
``TemporalHistory`` and ``GraphReadView``) accept an iterable of logical IDs,
share one ``system_horizon`` and ``ensure_indexes`` validation across the batch,
group index hits by commit, and stream ``(logical_id, version)`` pairs in
ascending ``(commit_id, commit_ordinal)`` order without caching horizons across
subsequent writes in the same transaction. ``get_versions_at`` resolves distinct
opaque locators grouped by commit. ``iter_temporal_commits`` accepts a commit
horizon.

``get_node_as_of`` and ``get_edge_as_of`` select a logical entity at one valid
instant and optional inclusive system horizon. Eligible versions are ordered by
commit and in-commit ordinal. The newest assertion or correction supplies the
payload; a newest retraction returns ``None``.

.. code-block:: python

   historical = graph.temporal.get_node_as_of(
       "alice",
       valid_time="2025-01-01T00:00:00Z",
       system_time=corrected.system_time,
   )

   edges = list(graph.temporal.iter_edges_as_of(
       source="alice",
       edge_type="WORKS_FOR",
       valid_time="2025-01-01T00:00:00Z",
   ))

Temporal traversal resolves each logical edge before checking its winning
source, target, and type, so interval-local topology corrections and retractions
do not leak historical adjacency.

.. _temporal-read-view-reference:

Consistent Read Views
---------------------

``graph.temporal.open_read_view`` captures the contiguous prefix of fully visible commits
and a default valid-time instant. It stops before the first incomplete commit,
so a later marker cannot change the view. Every history and as-of call through
the view uses that horizon, even if newer commits are published through the
graph handle.

.. code-block:: python

   with graph.temporal.open_read_view(graph, manifest=graph.manifest, database_id=graph.database_id, valid_time="2025-01-01T00:00:00Z") as view:
       alice = view.get_node_as_of("alice")
       snapshot = view.build_sampler_snapshot("snapshots/2025-01-01")
       token = view.provenance.token

.. _temporal-horizons-reference:

Named Ordered Horizons (Clocks and Knowledge Time)
--------------------------------------------------

In addition to ``valid`` (1D domain validity interval) and ``commit_id`` (MVCC
durability order), versioned node, edge, and claim writes accept optional
immutable scalar coordinates via ``horizons={...}`` or the ``knowledge_time``
shortcut (which maps to ``horizons["knowledge_time"]``). Supported coordinate
kinds are ``TemporalInstant`` (or timezone-aware ``datetime``), exact signed
64-bit ``int``, finite ``float``, and bounded UTF-8 ``str``. Corrections
inherit the superseded version's horizons when omitted; retractions inherit
them when ``supersedes_version_id`` is supplied and ``horizons`` is omitted.

``HorizonPolicy`` (:mod:`gestaltdb.horizons`, also re-exported from
:mod:`gestaltdb`) defines kind-strict range bounds (``HorizonBound``), a
missing-axis policy (``"exclude"`` by default, or ``"include"``), and optional
precedence axes ``order_by``:

* **Filter-only mode** (``order_by=()``): candidate versions are filtered via
  the generic ``temporal_v1_horizon`` range index before payload hydration, and
  ``(commit_id, commit_ordinal)`` remains the winner order.
* **Ordered-clock mode** (e.g., ``HorizonPolicy.knowledge_horizon(h)`` or
  ``order_by=("chapter", "scene")``): winner selection maximizes
  ``(*axis_values, commit_id, commit_ordinal)``, so out-of-order historical
  backfills, errata corrections, and horizon-scoped retractions resolve
  deterministically for any ``(valid_time, horizon_policy, through_commit)``.

``open_read_view(..., horizon_policy=..., knowledge_horizon=...)`` hashes
non-empty policies into ``ReadViewProvenance.token`` and enforces them across
as-of reads, version iteration, range extraction, ``modal-epistemic``
evaluation, and ``PinnedClaimSource`` (whose ``ClaimSelection`` may narrow a
view's horizon but fails closed with ``ProvenanceMismatchError`` on widening or
``order_by`` conflicts). ``graph.rules.run``, ``maintain``, and ``explain``
accept the same optional ``horizon_policy`` / ``knowledge_horizon`` keywords.

When horizons are omitted, envelopes, index writes, ``ReadViewProvenance``
tokens, and ``ClaimSelection.policy_id`` remain byte-identical to pre-horizon
releases. Legacy ``format_version: 5`` temporal indexes stay readable for
ordinary bitemporal queries and fail closed for horizon queries until rebuilt
to ``format_version: 6``.

.. code-block:: python

   from tempfile import TemporaryDirectory
   from gestaltdb import HorizonBound, HorizonPolicy
   from gestaltdb.graphdb import GraphDB, Node

   with TemporaryDirectory() as directory:
       graph = GraphDB.create(f"{directory}/db", backend="lmdb", serializer="json")
       try:
           # Out-of-order backfill: chapter 15 committed before chapter 12.
           ch15 = graph.temporal.put_node_version(
               Node("suspect", properties={"role": "culprit"}),
               valid=(0, 100),
               knowledge_time=15,
           )
           ch12 = graph.temporal.put_node_version(
               Node("suspect", properties={"role": "naturalist"}),
               valid=(0, 100),
               knowledge_time=12,
           )
           assert graph.temporal.get_node_as_of("suspect", valid_time=50, knowledge_horizon=12).version_id == ch12.version_id
           assert graph.temporal.get_node_as_of("suspect", valid_time=50, knowledge_horizon=15).version_id == ch15.version_id

           with graph.temporal.open_read_view(
               graph, manifest=graph.manifest, database_id=graph.database_id,
               valid_time=50,
               horizon_policy=HorizonPolicy(
                   bounds=(("knowledge_time", HorizonBound.at_most(12)),),
                   order_by=("knowledge_time",),
               ),
           ) as view:
               assert view.get_node_as_of("suspect").node.properties["role"] == "naturalist"
       finally:
           graph.close()

Pass ``system_time=...`` to capture the visible prefix at a historical system
instant, or ``through_commit=...`` to select a commit directly; these options
are mutually exclusive.

The immutable ``ReadViewProvenance`` records the stable database UUID, visible
commit marker and full visibility-prefix digest, valid instant, backend layout,
serializer format, and snapshot mechanism. Its token is SHA-256 over canonical
JSON. Snapshot builds materialize nodes and edges from immutable temporal
history at that exact point,
publish through a staging directory, and store the authenticated provenance.
``SamplerSnapshot.verify_source`` and provenance-aware node/edge hydration fail
if the source identity, serializer, backend, commit marker, or token differs.
Legacy snapshots without source provenance retain their existing unverified
behavior.

``through_commit`` may recreate an older visible view. Database paths are not
part of provenance, so moving a managed database does not change its identity.

.. _end-to-end-temporal-knowledge-workflow:

Choose graph history or sourced claims
---------------------------------------

Historical node/edge reads and qualified Cypher select graph structure
(:doc:`temporal-reads`). Temporal sampler snapshots contain graph history, not
claims (:doc:`sampling-temporal`). Claims retain source, polarity and world
identity on ``graph.epistemic``; ``graph.rules`` derives and explains selected
claim conclusions. Their shared commit history does not implicitly convert
claims to edges or make unqualified Cypher reason over them. See the claim/rule
reference below, :doc:`modal-epistemic` and :doc:`inference-audit` for those tasks.

Index Maintenance
-----------------

Temporal writes maintain indexes by default. Pass
``index_mode=IndexMaintenanceMode.DEFER`` for bulk append workflows; indexed
reads then fail closed until ``rebuild_temporal_indexes`` or
``rebuild_deferred_indexes`` succeeds. ``DEFER_REBUILD`` rebuilds before the
write returns. Rebuilds are additive and idempotent because canonical history is
append-only. Temporal node scans and untyped endpoint traversal use derived
catalog indexes in addition to logical, system, and typed-adjacency indexes. A
database predating any current temporal index format is automatically reported
with the ``temporal`` stale family and can be migrated with
``rebuild_deferred_indexes``.

Point-in-time candidates are intersected through valid-start and valid-end
indexes before entity payloads are decoded. This preserves half-open interval
semantics while avoiding hydration of expired historical versions.

Index rebuilds use copy-on-build generations. The active generation records its
visible-marker checksum and commit horizon; activation is one metadata update,
and prior-generation entries are reclaimed only after activation succeeds.

Migrating ``TimeIndexedEdge``
-----------------------------

The deprecated ``TimeIndexedEdge`` class encoded a datetime in a mutable edge
key; it is not an immutable temporal version. Use
``migrate_time_indexed_edges`` once, with concurrent writers stopped. The method
maps successive timestamps for each logical edge ID to half-open intervals,
publishes all new versions in one temporal commit, and can optionally delete the
legacy records after publication. Validate first with ``delete_legacy=False``;
cleanup is independently retryable.

Migration fails closed for undecodable payloads, payload/key mismatches,
duplicate timestamps, or changed legacy input after a previous migration. It
does not rewrite existing temporal history or snapshots. See :doc:`operations`
for the backup, retry, serializer, snapshot, and recovery contract.

.. _temporal-claims-reference:

Epistemic Claims and Provenance
-------------------------------

For an independent claims/status/derivation example, use
:doc:`claims-introduction`; for support maintenance, use :doc:`stored-rules`.

Epistemic claims are immutable, sourced subject-predicate-object assertions or
denials. They use the same valid/system-time commits and read views as node and
edge versions, but remain separate from graph edges and current-state Cypher.
Entity objects are stable graph IDs; pass ``object_kind="literal"`` for a
JSON-compatible literal value.

.. code-block:: python

   from gestaltdb import ClaimStatus

   reported = graph.epistemic.assert_claim(
       subject="alice", predicate="WORKS_FOR", object="acme",
       polarity="positive", agent="source:hr-feed", source="hr-2024.csv",
       confidence=0.97, world="reported", provenance={"row": 42},
       valid_from="2024-01-01T00:00:00Z",
   )
   graph.epistemic.assert_claim(
       subject="alice", predicate="WORKS_FOR", object="acme",
       polarity="negative", agent="source:investigator", source="interview-7",
       confidence=0.6, world="reported",
       valid_from="2024-01-01T00:00:00Z",
   )
   assert graph.epistemic.claim_status(
       "alice", "WORKS_FOR", "acme",
       valid_time="2024-06-01T00:00:00Z", world="reported",
   ) is ClaimStatus.BOTH

``Claim.statement_id`` is a deterministic SHA-256 identity for the proposition
only. ``Claim.claim_id`` additionally includes polarity, agent, source, and
world. Confidence and provenance are not identity fields, so
``correct_claim`` can revise them while preserving the sourced claim identity.
It accepts either a ``Claim`` object or its logical ID. Explicit ``confidence``
and ``provenance`` keywords override values on the supplied object (or the
superseded version for an ID); omitted keywords preserve those values.
``confidence=None`` clears confidence and ``provenance={}`` clears provenance.
Confidence is optional or a finite number from 0 through 1; it never determines
polarity. Claim payloads and provenance are canonical JSON and therefore do not
depend on the graph's configured entity serializer.

``iter_claims_as_of`` filters by statement, subject, predicate, object kind,
agent, source, world, and polarity. ``get_claim_as_of`` resolves one claim ID.
Both accept ``system_time`` or ``through_commit`` and use half-open valid-time
intervals. Corrections and retractions append history:

.. code-block:: python

   reviewed = graph.epistemic.correct_claim(
       reported.logical_id,
       supersedes_version_id=reported.version_id,
       confidence=0.99,
       provenance={"row": 42, "reviewed": True},
   )
   graph.epistemic.retract_claim(
       reported.logical_id,
       supersedes_version_id=reviewed.version_id,
       valid_from="2025-01-01T00:00:00Z",
       reason="source withdrew the assertion",
   )

``claim_status`` uses open-world four-valued semantics: ``SUPPORTED`` when at
least one matching positive claim is visible, ``REFUTED`` for negative only,
``BOTH`` when both polarities coexist, and ``UNKNOWN`` when neither is visible.
A ``GraphReadView`` exposes the same claim lookup, iteration, and status methods
at its pinned system horizon and default valid time.

.. _temporal-stored-rules-reference:

Positive Horn Rules
-------------------

``create_rule`` validates and appends immutable system-time versions of named
positive Horn rules. Predicates are constants, and every variable in the head
must occur in the body. Invalid or unsafe definitions are rejected before the
catalog changes. Reusing a rule name creates a new version; ``get_rule`` and
``iter_rule_versions`` accept a system-time horizon.

.. code-block:: python

   rule = graph.rules.create_rule(
       "employment-implies-affiliation",
       when=[("?p", "WORKS_FOR", "?c"), ("?c", "MEMBER_OF", "?g")],
       then=("?p", "AFFILIATED_WITH", "?g"),
   )
   result = graph.rules.run(
       as_of="2024-06-01T00:00:00Z",
       max_iterations=100,
       max_derivations=10_000,
       max_justifications=100_000,
   )

``graph.rules.run`` evaluates the latest version of each rule with semi-naive deltas.
Only positive entity-object claims participate. All premises in a match must
share a world, and each justification contributes the intersection of its
premises' half-open valid-time intervals. Overlapping supports for an equivalent
conclusion are consolidated into one validity interval. Derived conclusions use the
reserved ``gestaltdb:rules`` agent identity and retain canonical justification
records containing the rule version ID and ordered premise version IDs.
Recursive finite rule sets stop at a fixpoint, and repeating an unchanged run
is idempotent.

The three positive resource limits are mandatory safeguards. Exceeding one
raises ``RuleEvaluationLimitError`` before any staged conclusion is persisted.
Successful conclusions are published together in one temporal commit and
remain separate from mutable graph edges and unqualified Cypher. Rule
evaluation does not consume negative claims, literal-object claims, or claims
from different worlds in one match.

.. _temporal-stored-negation-reference:

Closed-world negation and stratification
----------------------------------------

``create_rule(..., not_when=[...], closed_world=[...])`` adds negated body
atoms. A negated atom is an absence check, not a negative claim or a stored
denial. Every negated predicate must appear in the active program's
closed-world declarations; the effective scope is the union of declarations on
the latest version of each rule. Undeclared predicates, unbound negated
variables and negative dependency cycles are rejected before the catalog
changes.

``graph.rules.run`` and ``graph.rules.maintain`` order positive predicate components so
every negative edge points strictly downward. A negated atom anti-joins only
against completed lower strata; a negative edge inside one component is
unstratifiable and never falls back to unstratified evaluation. Components
without rules keep zero-round positions. Programs containing negation exclude
prior rule-engine conclusions from their authoritative input, so a stale
derived claim cannot block an absence check after its base support disappears.

For a candidate conclusion interval, a negated atom is satisfied only when no
matching positive claim overlaps any part of that interval. Partial overlap
blocks the derivation instead of producing an interval fragment that the claim
model cannot represent. Rules whose interval spans periods with and without
the negated fact must therefore be evaluated over narrower intervals or model
the distinction with explicit claims. This is conservative absence evidence,
not a closed-world default for undocumented predicates.

.. code-block:: python

   from pathlib import Path
   from tempfile import TemporaryDirectory
   from gestaltdb.graphdb import GraphDB

   with TemporaryDirectory() as directory:
       graph = GraphDB.create(Path(directory) / "db", backend="lmdb", serializer="json")
       try:
           graph.epistemic.assert_claim(
               subject="supplier-1", predicate="SHIPS", object="widgets",
               polarity="positive", agent="erp", valid=(0, 100),
           )
           graph.rules.create_rule(
               "review-uncertified",
               when=[("?s", "SHIPS", "?goods")],
               then=("?s", "REQUIRES_SAFETY_REVIEW", "yes"),
               not_when=[("?s", "CERTIFIED", "iso9001")],
               closed_world=["CERTIFIED"],
           )
           graph.rules.run(as_of=10)
           flagged = next(graph.epistemic.iter_claims_as_of(
               valid_time=10, predicate="REQUIRES_SAFETY_REVIEW"))
           assert flagged.claim.subject == "supplier-1"

           graph.epistemic.assert_claim(
               subject="supplier-1", predicate="CERTIFIED", object="iso9001",
               polarity="positive", agent="audit", valid=(0, 100),
           )
           assert graph.rules.maintain(as_of=10).retracted_count == 1
           assert list(graph.epistemic.iter_claims_as_of(
               valid_time=10, predicate="REQUIRES_SAFETY_REVIEW")) == []
       finally:
           graph.close()

Incremental Truth Maintenance and Explanations
-----------------------------------------------

``graph.rules.maintain`` reconciles rule-derived claims after claims or rule versions
change. It recomputes a bounded fixpoint from non-derived positive entity
claims, indexes premise/rule dependents and independent supports, and appends
only changed derivations. Removing one support corrects the conclusion's
justifications; the conclusion is retracted only after its final support
disappears. Derived claims are never authoritative seeds, so unsupported rule
cycles terminate instead of sustaining themselves.

.. code-block:: python

   graph.epistemic.retract_claim(
       reported.logical_id,
       supersedes_version_id=reviewed.version_id,
       reason="source correction",
   )
   maintained = graph.rules.maintain(
       as_of="2024-06-01T00:00:00Z",
       max_iterations=100,
       max_derivations=10_000,
       max_justifications=100_000,
   )

The first pass requires ``as_of``. Later calls may omit it to resume the valid
time recorded by the latest completed rule run or maintenance pass. Conclusions
are published in one temporal commit before the rebuildable dependency index;
retrying after interruption is therefore idempotent. A bound failure publishes
no maintenance commit.

``graph.rules.explain`` resolves the claim at both valid and system time and returns a
``ClaimExplanation`` graph. Claim nodes contain exact immutable
``ClaimVersion`` values, rule nodes contain exact ``RuleVersion`` values,
absence nodes contain ``RuleAbsence`` evidence, and
``derived_by``/``premise``/``absent_premise`` edges retain positive and
negated body positions. Absence nodes are closed-world checks at the
evaluation horizon, not claim versions or negative facts. Historical horizons
keep earlier explanations reproducible after later corrections or retractions.
Traversal tracks visited version IDs and accepts ``max_depth`` and ``max_nodes``
bounds; ``truncated`` reports a reached bound. The unified audit export in
``gestaltdb.inference`` preserves absence nodes and their justification groups.

.. code-block:: python

   explanation = graph.rules.explain(
       derived.logical_id,
       valid_time="2024-06-01T00:00:00Z",
       system_time=derived.system_time,
   )
   assert explanation.root_version_id == derived.version_id

Current Limits
--------------

Read views cover immutable temporal history on every backend. Bitemporal Cypher
``MATCH`` reads use these views. Unqualified Cypher automatically uses a unified
mutable-state read snapshot on capable backends, while explicit snapshot requests
fail closed elsewhere. Mutable and temporal provenance remain distinct. Temporal
properties persist through Cypher and configured exact/range indexes. Temporal
sampler snapshots support point/window traversal, causal paths, node
availability, and time-aware hard-negative rejection. Claim, rule, and
explanation Cypher syntax is not implemented. Marker-backed data that fails hash or
envelope validation raises
``TemporalCorruptionError`` rather than returning partial history.

Version dataclasses contain immutable metadata and detached entity payloads.
``Node`` and ``Edge`` payload objects remain mutable for compatibility; mutating
a returned payload never changes persisted history, and a later read returns a
fresh decoded payload whose hash still matches storage. Temporal history must be
reopened with the same configured serializer used to write it.
There is no temporal-history pruning or TTL API; canonical commits are retained
indefinitely. Derived temporal indexes and sampler snapshots are rebuildable,
but corrupted canonical history requires restoring a complete backup.
