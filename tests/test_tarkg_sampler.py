from pathlib import Path

import numpy as np
import pytest

from gestaltdb.graphdb import Edge, GraphDB, Node
from gestaltdb.readview import ProvenanceMismatchError
from gestaltdb.sampling import SamplerSnapshot


@pytest.mark.parametrize("relative_paths", [False, True], ids=["absolute", "relative"])
def test_tarkg_sampler_first_build_records_portable_sources(tmp_path, monkeypatch, relative_paths):
    pl = pytest.importorskip("polars")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from example.gnn_kg.config import AppConfig
    from example.gnn_kg.sampler import SamplerEngineKGNeighborhoodSampler

    monkeypatch.chdir(tmp_path)
    root = Path("data") if relative_paths else tmp_path / "data"
    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True)
    (root / "db").mkdir()
    cfg = AppConfig()
    cfg.paths.db_path = root / "db"
    cfg.paths.sampler_snapshot_path = artifacts / "snapshot"
    artifact_names = ["edge_arrays", "node_map", "relation_map", "node_info", "node_mappings", "edge_mappings"]
    for name in artifact_names:
        suffix = ".npz" if name == "edge_arrays" else ".parquet"
        setattr(cfg.paths, f"{name}_path", artifacts / f"{name}{suffix}")
    np.savez(
        cfg.paths.edge_arrays_path,
        edge_id=["ab"], src=[0], dst=[1], rel=[0],
        node1_type=["drug"], node2_type=["protein"],
    )
    pl.DataFrame({"node_int": [1, 0], "node_id": ["b", "a"], "kind": ["protein", "drug"]}).write_parquet(cfg.paths.node_map_path)
    pl.DataFrame({"rel_int": [0], "edge_type": ["R"]}).write_parquet(cfg.paths.relation_map_path)

    sampler = SamplerEngineKGNeighborhoodSampler(cfg)
    snapshot = sampler.snapshot
    assert snapshot.source_graph_exists()
    assert snapshot.metadata["source_db"]["path_type"] == "relative_to_snapshot"
    assert Path(snapshot.metadata["source_db"]["path"]) == Path("../../db")
    assert snapshot.external_node_id(0) == "a"
    assert snapshot.external_edge_id(0) == "ab"
    for name in artifact_names:
        assert (snapshot.path / snapshot.metadata["source_artifacts"][name]).resolve() == getattr(cfg.paths, f"{name}_path").resolve()

    cfg.sampler.batch_size = 1
    cfg.sampler.negatives_per_positive = 0
    batch = sampler.sample_batch()
    assert batch.edge_ids_global.tolist() == [0]
    assert snapshot.external_edge_id(batch.edge_ids_global[0]) == "ab"
    local = (batch.senders[0], batch.edge_rel_ids[0], batch.receivers[0])
    assert snapshot.local_triple_to_external(batch, local) == ("a", "R", "b")

    # Existing snapshots should load without touching the input artifact files.
    cfg.paths.edge_arrays_path.unlink()
    loaded = SamplerEngineKGNeighborhoodSampler(cfg, mode="memmap").snapshot
    assert loaded.metadata == snapshot.metadata
    assert loaded.external_relation_id(0) == "R"


@pytest.fixture
def inspection(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from example.gnn_kg import inspection

    return inspection


def test_embedding_archive_checks_compact_row_order(inspection, tmp_path):
    def make_snapshot(name, nodes, relations):
        return SamplerSnapshot.from_edge_arrays(
            tmp_path / name,
            external_node_ids=nodes,
            external_relation_ids=relations,
            external_edge_ids=["ab", "ba"],
            src_int=[0, 1], dst_int=[1, 0], rel_int=[0, 1],
        )

    snapshot = make_snapshot("snapshot", ["β", "a"], ["z", "r"])
    path = tmp_path / "export" / "embeddings.npz"
    nodes = np.array([[1.0], [2.0]], dtype=np.float32)
    relations = np.array([[3.0], [4.0]], dtype=np.float32)
    inspection.save_embedding_archive(
        path, snapshot,
        node_id_embeddings=nodes,
        node_type_embeddings=np.zeros((1, 1)),
        relation_message_embeddings=relations,
        relation_score_embeddings=relations,
        loss_history=[0.5],
    )
    with np.load(path, allow_pickle=False) as archive:
        assert archive["external_node_ids"].tolist() == ["β", "a"]
        assert archive["external_relation_ids"].tolist() == ["z", "r"]
    loaded_nodes, loaded_relations = inspection.load_inspection_embeddings(path, snapshot)
    np.testing.assert_array_equal(loaded_nodes, nodes)
    np.testing.assert_array_equal(loaded_relations, relations)

    reordered_nodes = make_snapshot("reordered_nodes", ["a", "β"], ["z", "r"])
    reordered_relations = make_snapshot("reordered_relations", ["β", "a"], ["r", "z"])
    with pytest.raises(ValueError, match="external_node_ids.*compact row order"):
        inspection.load_inspection_embeddings(path, reordered_nodes)
    with pytest.raises(ValueError, match="external_relation_ids.*compact row order"):
        inspection.load_inspection_embeddings(path, reordered_relations)
    np.savez(path, node_id_embeddings=nodes, relation_score_embeddings=relations)
    with pytest.raises(ValueError, match="re-export"):
        inspection.load_inspection_embeddings(path, snapshot)


def test_inspection_graph_verifies_source_and_does_not_fall_back(inspection, tmp_path):
    pytest.importorskip("lmdb")
    db_path = tmp_path / "db"
    with GraphDB.create(db_path, backend="lmdb", serializer="json") as graph:
        graph.put_node(Node("a", properties={"value": "original"}))
        graph.put_node(Node("b"))
        graph.put_edge(Edge("ab", "a", "b", {"type": "R"}))
        snapshot = graph.build_sampler_snapshot(tmp_path / "snapshot", read_snapshot=True)

    # Source references take precedence over the configured default.
    with inspection.open_inspection_graph(snapshot, tmp_path / "missing") as source:
        assert snapshot.get_node(source, snapshot.node_int("a")).properties["value"] == "original"
        assert snapshot.get_edge(source, snapshot.edge_int("ab")).properties["type"] == "R"

    # A mutable source that has advanced must not hydrate as if it were pinned.
    with GraphDB.open(db_path) as graph:
        graph.put_node(Node("a", properties={"value": "changed"}))
    with pytest.raises(ProvenanceMismatchError):
        inspection.open_inspection_graph(snapshot, db_path)
    with pytest.raises(ValueError, match="cannot verify"):
        inspection.open_inspection_graph(snapshot, db_path, legacy_pyrex=True)
    snapshot.metadata.pop("source_db")
    with pytest.raises(ProvenanceMismatchError):
        inspection.open_inspection_graph(snapshot, db_path)


def test_manifestless_pyrex_requires_explicit_opt_in(inspection, tmp_path):
    pytest.importorskip("pyrex")
    from gestaltdb.kvstores import PyRexStore
    from gestaltdb.serializers import JSONSerializer

    db_path = tmp_path / "legacy"
    with GraphDB(PyRexStore(path=str(db_path)), JSONSerializer()) as source:
        source.put_node(Node("a"))
    snapshot = SamplerSnapshot.from_edge_arrays(
        tmp_path / "snapshot",
        external_node_ids=["a"], external_relation_ids=[], external_edge_ids=[],
        src_int=[], dst_int=[], rel_int=[],
        source_db={"path": db_path, "path_type": "relative_to_snapshot"},
    )
    with pytest.raises(ValueError, match="missing GestaltDB manifest"):
        inspection.open_inspection_graph(snapshot, db_path)
    with inspection.open_inspection_graph(snapshot, db_path, legacy_pyrex=True) as source:
        assert snapshot.get_node(source, 0).get_id == "a"
