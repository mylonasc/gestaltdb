Inspect an existing graph
=========================

Use the Python introspection methods after opening or ingesting a graph. They
read current nodes and edges without Cypher, do not include temporal history,
and do not modify the database or require re-ingestion.

.. code-block:: python

   from gestaltdb.graphdb import GraphDB

   db = GraphDB.open("path/to/graph")
   try:
       totals = db.summary(details=False)
       print(totals.node_count, totals.edge_count)
       print(db.node_label_counts())
       print(db.node_type_counts(node_label="Protein"))
       print(db.relation_type_counts())
       observed = db.schema(relation_type="INTERACTS_WITH")
       for row in observed:
           print(row.source_type, row.relation_type, row.target_type, row.count)
       # Optional: observed.to_pandas(), if pandas is installed.
   finally:
       db.close()

What the results mean
---------------------

- ``summary()`` returns a ``GraphSummary`` with totals, density, and the same
  distributions as ``node_label_counts()``, ``node_type_counts()`` and
  ``relation_type_counts()``. Density divides the number of stored edge
  records by the number of ordered node pairs including self-pairs (``n²``).
  Loops, parallel edges and any stored dangling edges count, so density can
  exceed 1. With no selected nodes, density is 0.
- ``node_labels()``, ``node_types()`` and ``relation_types()`` return sorted
  lists of distinct names. Native labels are independent of semantic types.
  A multi-label node counts once under each of its labels. Unlabeled nodes
  count toward the total but do not appear in the label distribution.
- Semantic types are strings from ``kind`` on nodes and ``type`` on edges by
  default. Override these with ``node_type_property=`` and
  ``relation_type_property=`` on methods that use those types. Missing,
  null and non-string types appear under ``None`` in counts and schema rows,
  but are omitted from discovery lists. ``None`` as a filter means no filter.
- ``schema()`` returns an iterable ``GraphSchema`` with a row per observed
  directed source type / relationship type / target type combination.
  Parallel edges count individually. Missing endpoints are grouped under
  ``None``. It describes stored data, not declared constraints or an ontology.
  Summary and schema results display as tables in notebooks. The optional
  ``GraphSchema.to_pandas()`` export includes all rows, not just the preview.

Filters and cost
----------------

Filters combine with AND. A node label or type filter selects nodes and, for
edge-based results, requires **both** endpoints to belong to the selection.
A relationship type filter only narrows edges; it does not change the node
totals or distributions in a summary. A label distribution still reports
all labels carried by the selected nodes, not just the filter label.

Results are exact, not estimates or cached statistics. Each call pins a
single backend read snapshot when supported (LMDB and transactional PyRex).
On other backends, avoid concurrent writes if you need consistent totals.

- Start with unfiltered ``summary(details=False)`` on large graphs. It counts
  canonical keys without deserializing records, skips all distributions, and
  still returns density. It is a key scan, not an O(1) metadata lookup.
- A selective node label filter can reuse the built-in label index for the
  node scan; a filter on the default relationship type can reuse the type
  index for the edge scan. A relationship count filtered only by the default
  type needs no entity decoding when the index is fresh. Deferred or
  unsupported indexes fall back to canonical scans, not partial answers.
- Unfiltered distributions and custom type properties can require full
  scans. If you already have a detailed summary, reuse its distributions
  rather than scanning again. Schema scans edges and reads endpoint nodes
  with a bounded per-call cache; it stores aggregates, not a copy of the graph.
  Memory for aggregates still scales with distinct groups. Prefer a relation
  filter for a focused metagraph on a large store.
