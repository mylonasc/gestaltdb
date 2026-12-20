# Cypher For Library Users

Use `graph.query(cypher, parameters=None)` for Cypher reads and writes. It returns `QueryResult(columns, records)` and iteration yields record dictionaries.

## Supported

- Every ordinary query starts with `MATCH`, `OPTIONAL MATCH`, `UNWIND`, `CALL`, `CREATE`, `MERGE`, `FOREACH`, `SET`, `DELETE`, or `SHOW`. Bare `RETURN 1 AS n` is not supported; use a `MATCH`-rooted query.
- Node labels and multi-entry inline property maps: `MATCH (p:Person {name: $name, active: true})`.
- Inspect the graph with `MATCH (n) RETURN count(n) AS nodes`, `MATCH ()-[r]->() RETURN count(r) AS edges`, `MATCH (n) UNWIND labels(n) AS label RETURN DISTINCT label`, `MATCH (n) UNWIND keys(n) AS key RETURN DISTINCT key`, `MATCH ()-[r]->() RETURN DISTINCT type(r) AS type`, and `MATCH (n) RETURN id(n) AS id, labels(n) AS labels, properties(n) AS properties LIMIT 2`. There is no `SHOW LABELS` / `CALL db.labels()`; bare `RETURN n` yields opaque `Node` objects, so prefer scalar projections.
- Typed and untyped fixed traversal: `MATCH (a)-[:KNOWS]->(b)` and `MATCH (a)-->(b)`.
- Anonymous pattern elements, endpoint labels/properties, unanchored multi-hop paths, and comma-separated pattern parts.
- `WHERE` arithmetic and comparisons, `NOT`/`AND`/`XOR`/`OR`, `IN`, null predicates, string predicates, and `=~`.
- Cypher three-valued null logic; use `IS NULL` rather than `= null`.
- Predicate contexts are strictly Boolean/null. `ORDER BY` is stable, with null last ascending and first descending.
- `RETURN`, aliases, `RETURN *`, general projection expressions, `DISTINCT`, alias-aware `ORDER BY`, and literal or parameterized `SKIP`/`LIMIT`.
- Chained `MATCH` clauses with clause-local `WHERE`.
- `WITH` with scope replacement: only projected variables and aliases survive, and `WITH` may carry its own `WHERE`, `DISTINCT`, `ORDER BY`, `SKIP`, and `LIMIT`.
- Core aggregates `count`, `collect`, `sum`, `avg`, `min`, and `max` in `WITH` and `RETURN`, including `count(*)` and aggregate `DISTINCT`. Non-aggregate projections are implicit grouping keys; `ORDER BY` in aggregate queries must reference projected outputs. Scalar expressions such as `count(*) + 1` are supported; nested aggregates are not.
- `{id: $id}` on node patterns addresses the stable entity ID as a GestaltDB extension.
- `OPTIONAL MATCH`, `UNWIND`, `UNION [ALL]`, correlated `CALL { ... }`, relationship property maps, variable-length and shortest paths, path bindings, and label expressions.
- `CREATE`, `SET`, `REMOVE`, `DELETE`/`DETACH DELETE`, `MERGE`, and write-only `FOREACH` loops.
- Persisted single-property node `UNIQUE` and `IS NOT NULL` constraints through `CREATE CONSTRAINT`, `DROP CONSTRAINT`, and `SHOW CONSTRAINTS`; enforcement applies to Cypher writes.
- `SHOW INDEX`/`SHOW INDEXES` returns configured node and relationship property indexes as `entityType`/`properties` records.
- The registered procedures are `pg.sample_typed_paths` and bounded `kg.entails`; both accept parameters. Use `CALL name(...) YIELD field [AS alias] RETURN alias`. See the [modal reasoning guide](https://mylonasc.github.io/gestaltdb/modal-epistemic.html) for required `kg.entails` arguments, options, and result fields.
- Configured exact/range node and typed relationship indexes are reused where predicates permit.
- `date`, `time`, `localtime`, `datetime`, `localdatetime`, and `duration` values persist recursively in node and relationship properties across every serializer and work with configured exact/range indexes.
- Bitemporal reads use `FOR VALID_TIME AS OF <datetime expression>` and optional `FOR SYSTEM_TIME AS OF <datetime expression>` immediately after a `MATCH` or `OPTIONAL MATCH` pattern. Qualifiers apply query-wide through chained clauses, paths, unions, and subqueries; system time requires valid time, repeated values must agree, and qualified queries cannot write.
- `versionId(entity)`, `validFrom(entity)`, `validTo(entity)`, and `systemFrom(entity)` expose matched temporal version metadata. They return null for null or unqualified current entities, and `validTo` returns null for open intervals.
- Temporal matches use one stable read view and require current temporal indexes; rebuild deferred indexes first.

## Explicit inferred queries

`gestaltdb.reasoning.adapters.queries.ReasoningQueryView` prepares a closure
from a live graph and its authenticated current read view. Supply input
`GraphMapping`, output `QuerySelection`, and `ReasoningLimits`; keep both handles
open. Its `query` requires an exact `expected_generation` and explicit mode
(`asserted-only` or `asserted-plus-inferred`). Read rows from `answer.result`;
generation and selection accompany them. Only one node/one-hop `MATCH`, optional
`WHERE`, and `RETURN` with modifiers are supported. Logical edges have set
semantics, synthetic IDs and `reasoning_origin`; arbitrary physical properties
are not copied. Source movement rejects reuse. Ordinary `graph.query` is unchanged.

## Unsupported ordinary Cypher

Do not use pattern comprehensions, pattern arguments to `exists()`, GQL quantified path patterns, relationship or multi-property constraints, or unregistered procedures. GQL quantifier errors suggest the supported legacy `*min..max` form.

## Example

```python
from tempfile import TemporaryDirectory

from gestaltdb.graphdb import Edge, GraphDB, Node
from gestaltdb.kvstores import LevelDBStore
from gestaltdb.serializers import PickleSerializer

with TemporaryDirectory() as tmpdir:
    graph = GraphDB(LevelDBStore(path=f"{tmpdir}/graph"), PickleSerializer())
    try:
        graph.put_nodes([
            Node("alice", labels=["Person"], properties={"name": "Alice", "age": 34}),
            Node("bob", labels=["Person"], properties={"name": "Bob", "age": 36}),
            Node("carol", labels=["Person"], properties={"name": "Carol", "age": 29}),
        ])
        graph.put_edges_bulk([
            Edge("e1", "alice", "bob", properties={"type": "KNOWS", "since": 2020}),
            Edge("e2", "alice", "carol", properties={"type": "KNOWS", "since": 2022}),
        ])
        result = graph.query(
            'MATCH (a:Person {name: $name}) '
            'MATCH (a)-[:KNOWS]->(b) '
            'WHERE b.age >= $min_age '
            'RETURN b.name AS friend, b.age AS age '
            'ORDER BY b.age ASC '
            'LIMIT 1',
            parameters={"name": "Alice", "min_age": 30},
        )
        assert result.records == [{"friend": "Bob", "age": 36}]
        rows = graph.query("UNWIND [1, 2] AS x WITH x RETURN x ORDER BY x")
        assert rows.records == [{"x": 1}, {"x": 2}]
        total = graph.query("MATCH (n:Person) RETURN count(*) + 1 AS total")
        assert total.records == [{"total": 4}]
    finally:
        graph.close()
```
