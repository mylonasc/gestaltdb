"""GestaltDB graph storage, query, ingestion, and sampling toolkit.

GestaltDB stores attributed nodes, directed edges, native labels, typed
adjacency records, and secondary indexes on embedded key-value backends. The
library combines indexed property-graph filtering with live typed traversal and
high-performance array-native sampling for repeated ML batches. Reusable CSR
snapshots support weighted neighbors, layers, walks, and hard negatives in RAM
or memmap mode; build-time node/edge filters define the eligible graph. The main
graph API lives in submodules rather than entirely at the package root:

.. code-block:: python

   from gestaltdb.graphdb import Edge, GraphDB, Node
   from gestaltdb.kvstores import LevelDBStore
   from gestaltdb.serializers import PickleSerializer

   graph = GraphDB(LevelDBStore(path="graph_leveldb"), PickleSerializer())
   try:
       graph.put_node(Node(node_id="alice", labels=["Person"], properties={"name": "Alice"}))
       graph.put_node(Node(node_id="bob", labels=["Person"], properties={"name": "Bob"}))
       graph.put_edge(Edge(
           edge_id="alice-knows-bob",
           source="alice",
           target="bob",
           properties={"type": "knows"},
       ))
       result = graph.query(
           'MATCH (a:Person {name: "Alice"}) '
           'MATCH (a)-[:knows]->(b) '
           'RETURN a.id, b.id'
       )
   finally:
       graph.close()

Standalone ontology compilation lives in ``gestaltdb.ontology`` and bounded
Datalog/witness values in ``gestaltdb.reasoning``. Database adapters are explicit
imports from ``gestaltdb.reasoning.adapters``; inference does not mutate graphs.
``gestaltdb.reasoning.adapters.queries`` adds explicit generation-pinned,
read-only Cypher over selected logical facts; ordinary Cypher stays unchanged.

Import core graph classes from ``gestaltdb.graphdb``, storage backends from
``gestaltdb.kvstores``, serializers from ``gestaltdb.serializers``, canonical
temporal values from ``gestaltdb.temporal``, epistemic claim values from
``gestaltdb.epistemic``, positive Horn-rule values from ``gestaltdb.rules``, and advanced sampling primitives from
``gestaltdb.sampling``. Immutable temporal version models and write
descriptors live in ``gestaltdb.versioning``. This package root re-exports
selected ingestion enums/containers, temporal, epistemic, and rule values,
``QueryResult``, and sampling helpers for convenience.

Embedded backends and binary serializers are optional, independent extras. For
example, install ``gestaltdb[leveldb,msgpack]`` to combine LevelDB with
MessagePack or ``gestaltdb[lmdb,protobuf]`` to combine LMDB with Protobuf.
Pickle and JSON are built in; a base installation does not install a KV backend.
Optional NetworkX import/export and static GEXF loading live in
``gestaltdb.integrations.networkx``; install ``gestaltdb[networkx]`` to use them.

Important usage notes for agents and developers:

* Relationship traversal types come from ``Edge.properties["type"]``.
* ``GraphDB.query`` implements a broad Cypher read/write subset.
* Property indexes are explicit; create them before relying on property lookups.
* Explicit temporal entity and epistemic claim writes append indexed history
  without changing current graph, Cypher, or sampler views. Bounded truth
  maintenance and historical claim explanations operate on that history.
* Use ``GraphDB.ingest_arrow`` and ``GraphDB.ingest_polars`` for tabular bulk
   ingestion, and use ``SamplerSnapshot``/``SamplerEngine`` for ML-oriented
   array-native seed, weighted-neighbor, layered, and random-walk sampling.
* Selecting filtered seeds is not filtering every sampled hop. Build a filtered
  snapshot with ``node_filter``/``edge_filter``; callbacks run during source scans,
   not as automatic index pushdown or per-draw property callbacks.
* ``gestaltdb.sampling`` also exposes streaming walk corpora, restart-aware
  context pairs, embedding-context negatives and opt-in typed/chronological
  ``WalkPolicy`` composition. Embedding training remains external.

GestaltDB also ships offline interactive visualization. Import ``VizOptions``
and ``visualize_*`` from ``gestaltdb.viz.api`` for property labels, attribute
styling, directed exploration, and local saved views. The React + D3 front end
is prebuilt and packaged: ``VizFigure.save()`` writes self-contained HTML and
figures display in Jupyter with no JavaScript toolchain or network requirement.
``as_svg()`` / ``save_svg()`` generate dependency-free static SVG using
circle, grid, or tree layouts or supplied coordinates; reasoning figures
can suggest a tree layout. Static SVG does not capture iframe state. PNG
export is available through the browser controls. See
``GraphDB.visualize``, ``gestaltdb.viz.ir`` (deterministic payload builders), or
``python -m gestaltdb.agent_docs get visualization --examples``.

GestaltDB also ships a packaged opencode skill and queryable user examples. In
an application project that uses GestaltDB, run ``python -m gestaltdb.agent_docs
install-opencode-skill`` to copy the packaged skill into
``.opencode/skills/gestaltdb-user-guide/SKILL.md``. Agents can also run
``python -m gestaltdb.agent_docs list`` or ``python -m gestaltdb.agent_docs get
cypher --examples`` to retrieve focused guidance from an installed package.
Packaged topics cover graph lifecycle, persistence, query, index, ingest,
sampling, visualization, ontology, standalone Datalog, claims, history, and
temporal reasoning; e.g. ``get datalog --examples`` and
``get temporal_reasoning --examples`` run without a database.
See repository ``AGENTS.md`` for contributor guidance, ``EXAMPLES.md`` for
runnable usage patterns, and ``docs/`` for the Sphinx user guide.
"""

from .sampling import AsyncBatchFeeder, ExternalNeighborSamplingSpec, HardNegativeConfig, LayeredSampleBatch, NeighborSamplingSpec, RandomWalkBatch, SampledSubgraphBatch, SamplerEngine, SamplerSnapshot, SamplingHop, SamplingPattern
from .epistemic import Claim, ClaimObjectKind, ClaimPolarity, ClaimStatus, claim_statement_id
from .horizons import HorizonBound, HorizonPolicy
from .modal import (
    AccessibilityKind,
    ModalEntailmentResult,
    ModalError,
    ModalEvaluationLimitError,
    ModalExpression,
    ModalOperator,
)
from .hierarchy import LabelHierarchy
from .ingestion import ColumnarIngestionMode, EdgeList, IndexMaintenanceMode, NodeList
from .query_engine.cypher import QueryResult
from .readview import (
    CurrentGraphReadView,
    CurrentReadProvenance,
    GraphReadView,
    ProvenanceMismatchError,
    ReadViewProvenance,
)
from .rules import (
    ClaimExplanation,
    ExplanationEdge,
    ExplanationNode,
    RuleAbsence,
    RuleAtom,
    RuleComparison,
    RuleError,
    RuleEvaluationLimitError,
    RuleJustification,
    RuleRunResult,
    RuleVersion,
    TruthMaintenanceResult,
)
from .temporal import (
    TemporalContext,
    TemporalDate,
    TemporalDuration,
    TemporalInstant,
    TemporalInterval,
    TemporalLocalDateTime,
    TemporalLocalTime,
    TemporalTime,
)

__all__ = [
    "ColumnarIngestionMode",
    "Claim",
    "ClaimObjectKind",
    "ClaimPolarity",
    "ClaimStatus",
    "AccessibilityKind",
    "ClaimExplanation",
    "EdgeList",
    "ExplanationEdge",
    "ExplanationNode",
    "HorizonBound",
    "HorizonPolicy",
    "IndexMaintenanceMode",
    "LabelHierarchy",
    "ModalEntailmentResult",
    "ModalError",
    "ModalEvaluationLimitError",
    "ModalExpression",
    "ModalOperator",
    "NodeList",
    "QueryResult",
    "GraphReadView",
    "CurrentGraphReadView",
    "CurrentReadProvenance",
    "ProvenanceMismatchError",
    "ReadViewProvenance",
    "RuleAbsence",
    "RuleAtom",
    "RuleComparison",
    "RuleError",
    "RuleEvaluationLimitError",
    "RuleJustification",
    "RuleRunResult",
    "RuleVersion",
    "TruthMaintenanceResult",
    "AsyncBatchFeeder",
    "ExternalNeighborSamplingSpec",
    "HardNegativeConfig",
    "LayeredSampleBatch",
    "NeighborSamplingSpec",
    "RandomWalkBatch",
    "SampledSubgraphBatch",
    "SamplerEngine",
    "SamplerSnapshot",
    "SamplingHop",
    "SamplingPattern",
    "TemporalContext",
    "TemporalDate",
    "TemporalDuration",
    "TemporalInstant",
    "TemporalInterval",
    "TemporalLocalDateTime",
    "TemporalLocalTime",
    "TemporalTime",
    "claim_statement_id",
]
