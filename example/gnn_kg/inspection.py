"""Embedding exchange and source opening for the TarKG notebooks."""

from pathlib import Path

import numpy as np

from gestaltdb.graphdb import MANIFEST_FILENAME, GraphDB
from gestaltdb.sampling import SamplerSnapshot


def _check_embedding_rows(name: str, matrix: np.ndarray, count: int) -> None:
    if matrix.ndim != 2 or matrix.shape[0] != count:
        raise ValueError(f"{name} must be a matrix with {count} rows; got shape {matrix.shape}")


def save_embedding_archive(
    path: Path,
    snapshot: SamplerSnapshot,
    *,
    node_id_embeddings: np.ndarray,
    node_type_embeddings: np.ndarray,
    relation_message_embeddings: np.ndarray,
    relation_score_embeddings: np.ndarray,
    loss_history,
) -> None:
    """Save lookup matrices with the external IDs in exact compact row order."""
    _check_embedding_rows("node_id_embeddings", node_id_embeddings, snapshot.num_nodes)
    _check_embedding_rows("relation_message_embeddings", relation_message_embeddings, snapshot.num_relations)
    _check_embedding_rows("relation_score_embeddings", relation_score_embeddings, snapshot.num_relations)
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        path,
        node_id_embeddings=node_id_embeddings,
        node_type_embeddings=node_type_embeddings,
        relation_message_embeddings=relation_message_embeddings,
        relation_score_embeddings=relation_score_embeddings,
        loss_history=np.asarray(loss_history, dtype=np.float32),
        external_node_ids=np.asarray(snapshot.external_node_ids, dtype=str),
        external_relation_ids=np.asarray(snapshot.external_relation_ids, dtype=str),
    )


def load_inspection_embeddings(path: Path, snapshot: SamplerSnapshot) -> tuple[np.ndarray, np.ndarray]:
    """Load the two inspection matrices only if their row maps match the snapshot."""
    with np.load(path, allow_pickle=False) as archive:
        for key, expected in (
            ("external_node_ids", snapshot.external_node_ids),
            ("external_relation_ids", snapshot.external_relation_ids),
        ):
            if key not in archive:
                raise ValueError(f"Embedding archive has no {key}; re-export it from the original training snapshot")
            if not np.array_equal(archive[key], expected):
                raise ValueError(f"Embedding archive {key} do not match the snapshot in compact row order")
        nodes = archive["node_id_embeddings"].astype(np.float32, copy=False)
        relations = archive["relation_score_embeddings"].astype(np.float32, copy=False)
    _check_embedding_rows("node_id_embeddings", nodes, snapshot.num_nodes)
    _check_embedding_rows("relation_score_embeddings", relations, snapshot.num_relations)
    return nodes, relations


def open_inspection_graph(
    snapshot: SamplerSnapshot,
    configured_path: Path,
    *,
    base_path: Path | None = None,
    legacy_pyrex: bool = False,
) -> GraphDB:
    """Open the snapshot source, or explicitly select a manifestless legacy DB."""
    if legacy_pyrex:
        if snapshot.metadata.get("source_provenance") is not None:
            raise ValueError("Legacy opening cannot verify snapshot source provenance")
        path = configured_path.resolve()
        manifest = path / MANIFEST_FILENAME
        if manifest.exists() or manifest.is_symlink() or not (path / "CURRENT").is_file():
            raise ValueError("Legacy opening requires an existing manifestless PyRex database")
        from gestaltdb.kvstores import PyRexStore
        from gestaltdb.serializers import JSONSerializer

        return GraphDB(PyRexStore(path=str(path)), JSONSerializer())

    if snapshot.metadata.get("source_db") is not None:
        return snapshot.open_source_graph(base_path=base_path)

    graph = GraphDB.open(configured_path)
    try:
        snapshot.verify_source(graph)
    except BaseException:
        graph.close()
        raise
    return graph
