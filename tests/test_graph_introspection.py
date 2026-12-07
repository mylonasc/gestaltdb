import pytest

from gestaltdb import introspection
from gestaltdb.graphdb import Edge, GraphDB, Node
from gestaltdb.ingestion import IndexMaintenanceMode
from gestaltdb.introspection import GraphSchema, GraphSummary, SchemaRow

from .conftest import blocked_import


def test_summary_and_discovery(graph_db):
    db = graph_db
    assert db.summary() == GraphSummary(0, 0, 0., {}, {}, {})
    assert db.schema().rows == ()
    db.put_nodes([
        Node("a", {"kind": "drug"}, ["Entity", "Drug", "Drug"]),
        Node("b", {"kind": "protein"}, ["Entity"]),
        Node("c", {"kind": ["not", "a", "type"]}),
    ])
    db.put_edges_bulk([
        Edge("1", "a", "b", {"type": "binds"}),
        Edge("2", "a", "b", {"type": "binds"}),
        Edge("3", "b", "a", {"type": "binds"}),
        Edge("4", "a", "a", {"type": "loop"}),
        Edge("5", "c", "missing", {"type": 2}),
    ])
    assert db.summary() == GraphSummary(3, 5, 5 / 9, {"Drug": 1, "Entity": 2},
                                        {"drug": 1, "protein": 1, None: 1}, {"binds": 3, "loop": 1, None: 1})
    assert db.node_labels() == ["Drug", "Entity"]
    assert db.node_types() == ["drug", "protein"]
    assert db.relation_types() == ["binds", "loop"]
    assert db.node_label_counts() == {"Drug": 1, "Entity": 2}
    assert db.node_type_counts() == {"drug": 1, "protein": 1, None: 1}
    assert db.relation_type_counts() == {"binds": 3, "loop": 1, None: 1}
    assert tuple(db.schema()) == (
        SchemaRow("drug", "binds", "protein", 2), SchemaRow("drug", "loop", "drug", 1),
        SchemaRow("protein", "binds", "drug", 1), SchemaRow(None, None, None, 1),
    )
    assert db.node_labels(node_label="Drug") == ["Drug", "Entity"]
    assert db.node_types(node_label="Entity", node_type="drug") == ["drug"]
    assert db.relation_types(node_label="Drug") == ["loop"]
    assert db.schema(node_label="Entity", relation_type="binds").rows == (
        SchemaRow("drug", "binds", "protein", 2), SchemaRow("protein", "binds", "drug", 1),
    )
    assert db.schema(node_type="drug", relation_type="binds").rows == ()
    assert db.summary(node_type="drug", details=False) == GraphSummary(1, 1, 1.)
    assert db.summary(relation_type="binds", details=False) == GraphSummary(3, 3, 3 / 9)
    assert db.summary(node_label="absent", details=False) == GraphSummary(0, 0, 0.)


def test_configurable_types_and_fresh_results(graph_db):
    db = graph_db
    db.put_nodes([Node("a", {"group": "A"}, ["Label"]), Node("b", {"group": "B"})])
    db.put_edge(Edge("e", "a", "b", {"type": "R", "predicate": "P"}))
    assert db.node_types(node_type_property="group") == ["A", "B"]
    assert db.relation_type_counts(relation_type="P", relation_type_property="predicate") == {"P": 1}
    assert db.schema(node_type_property="group", relation_type_property="predicate").rows == (
        SchemaRow("A", "P", "B", 1),
    )
    db.put_node(Node("a", {"group": "B"}, ["NewLabel"]))
    db.put_edge(Edge("e", "a", "b", {"type": "S"}))
    assert db.node_labels(node_label="Label") == []
    assert db.node_type_counts(node_type_property="group") == {"B": 2}
    assert db.relation_type_counts(relation_type="R") == {}
    assert db.relation_type_counts(relation_type="S") == {"S": 1}
    db.delete_edge(b"e")
    assert db.summary(details=False) == GraphSummary(2, 0, 0.)


@pytest.mark.parametrize("backend,module", [("lmdb", "lmdb"), ("leveldb", "plyvel"), ("pyrex", "pyrex")])
def test_reopened_graph_with_deferred_indexes(tmp_path, backend, module):
    pytest.importorskip(module)
    path = tmp_path / "graph"
    db = GraphDB.create(path, backend=backend)
    try:
        db.put_node(Node("a", {"kind": "A"}, ["Entity"]))
        db.put_edge(Edge("old", "a", "a", {"type": "R"}))
        db.ingest_arrow(
            ["b"], ["new"], ["a"], ["b"], ["R"], labels=[["Entity"]],
            node_properties={"kind": ["B"]}, index_mode=IndexMaintenanceMode.DEFER, native=False,
        )
    finally:
        db.close()
    db = GraphDB.open(path)
    try:
        assert {"node_label", "edge_type"}.issubset(db.stale_indexes())
        assert db.node_label_counts(node_label="Entity") == {"Entity": 2}
        assert db.relation_type_counts(relation_type="R") == {"R": 2}
        assert db.schema(node_label="Entity", relation_type="R").rows == (
            SchemaRow("A", "R", "A", 1), SchemaRow("A", "R", "B", 1),
        )
        assert {"node_label", "edge_type"}.issubset(db.stale_indexes())  # Read-only; no implicit repair.
    finally:
        db.close()


def test_selective_and_keys_only_paths(lmdb_graph_db, monkeypatch):
    db = lmdb_graph_db
    db.put_nodes([Node("a", {"kind": "A"}, ["Selected"]), Node("b")])
    db.put_edges_bulk([Edge("match", "a", "a", {"type": "R"}), Edge("other", "b", "b")])
    seen_nodes, seen_edges = [], []
    original_node, original_edge = introspection.get_node, introspection.get_edge

    def spy_node(store, codec, key):
        seen_nodes.append(key)
        return original_node(store, codec, key)

    def spy_edge(store, codec, key):
        seen_edges.append(key)
        return original_edge(store, codec, key)

    monkeypatch.setattr(introspection, "get_node", spy_node)
    monkeypatch.setattr(introspection, "get_edge", spy_edge)
    assert db.summary(details=False) == GraphSummary(2, 2, .5)
    assert db.relation_type_counts(relation_type="R") == {"R": 1}
    assert seen_nodes == seen_edges == []
    assert db.node_types(node_label="Selected") == ["A"]
    assert seen_nodes == [b"a"]
    assert db.schema(relation_type="R").rows == (SchemaRow("A", "R", "A", 1),)
    assert seen_edges == [b"match"]
    assert seen_nodes == [b"a", b"a"]  # Each unique endpoint is only fetched once per schema call.


def test_transactional_pyrex_and_pinned_view(tmp_path):
    pytest.importorskip("pyrex")
    db = GraphDB.create(tmp_path / "graph", backend="pyrex", backend_options={"transactional": True})
    try:
        db.put_node(Node("a", {"kind": "A"}, ["Entity"]))
        with db.current_read_view(capture_provenance=False) as view:
            db.put_edge(Edge("new", "a", "a", {"type": "R"}))
            assert view.relation_type_counts(relation_type="R") == {}
            assert view.summary() == GraphSummary(1, 0, 0., {"Entity": 1}, {"A": 1}, {})
        assert db.schema(relation_type="R").rows == (SchemaRow("A", "R", "A", 1),)
    finally:
        db.close()


def test_notebook_results_escape_and_limit_html():
    schema = GraphSchema(tuple(SchemaRow("<script>", "R", str(n), n) for n in range(30)))
    html = schema._repr_html_()
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert "Showing first 25 rows" in html and "<td>29</td>" not in html
    assert len(schema) == 30
    assert "&lt;script&gt;" in GraphSummary(1, 0, 0., {"<script>": 1})._repr_html_()
    with blocked_import("pandas"), pytest.raises(ImportError, match="requires pandas"):
        schema.to_pandas()


def test_optional_pandas_export():
    pytest.importorskip("pandas")
    frame = GraphSchema((SchemaRow("A", "R", None, 2),)).to_pandas()
    assert frame.to_dict("records") == [{"source_type": "A", "relation_type": "R", "target_type": None, "count": 2}]
    assert list(GraphSchema(()).to_pandas().columns) == list(frame.columns)
