"""Framework-neutral sampled batch containers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple, Sequence, TypedDict

import numpy as np
from ._arrays import BoolArray, FloatArray, IntArray, ScalarT, StringArray, TypedArray


def _gather(table: TypedArray[ScalarT], ids: IntArray, count: int) -> TypedArray[ScalarT]:
    rows = ids[:count]
    if table.ndim == 0 or (rows.size and (rows.min() < 0 or rows.max() >= len(table))):
        raise ValueError("feature table does not cover the requested snapshot IDs")
    result = np.zeros((len(ids), *table.shape[1:]), dtype=table.dtype)
    result[:count] = table[rows]
    return result


class PaddedTopology(NamedTuple):
    """Static COO frame. Only the first n_node and n_edge rows carry data."""

    node_ids_global: IntArray
    node_type_ids: IntArray
    senders: IntArray
    receivers: IntArray
    edge_ids_global: IntArray
    edge_relation_ids: IntArray
    node_mask: BoolArray
    edge_mask: BoolArray
    n_node: int
    n_edge: int

    def gather_nodes(self, table: TypedArray[ScalarT]) -> TypedArray[ScalarT]:
        """Gather real snapshot node rows on the host and zero-fill padding."""
        return _gather(table, self.node_ids_global, self.n_node)

    def gather_edges(self, table: TypedArray[ScalarT]) -> TypedArray[ScalarT]:
        """Gather real snapshot edge rows on the host and zero-fill padding."""
        return _gather(table, self.edge_ids_global, self.n_edge)


def _capacity(nodes: int, edges: int, buckets: Sequence[tuple[int, int]]) -> tuple[int, int]:
    previous = (0, 0)
    selected = None
    for n, e in buckets:
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (n, e)):
            raise ValueError("bucket capacities must be integers")
        if n < 1 or n < previous[0] or e < previous[1] or (n, e) == previous:
            raise ValueError("buckets must grow monotonically from at least (1, 0)")
        previous = (n, e)
        if selected is None and n > nodes and e >= edges:
            selected = previous
    if selected is None:
        raise ValueError(f"no bucket fits {nodes} nodes plus one sink and {edges} edges")
    return selected


class _RequiredNumpyBatch(TypedDict):
    node_ids_global: IntArray
    node_type_ids: IntArray
    senders: IntArray
    receivers: IntArray
    edge_ids_global: IntArray
    edge_relation_ids: IntArray
    positives: IntArray
    negatives: IntArray


class NumpyBatch(_RequiredNumpyBatch, total=False):
    """Array export; temporal companions may be absent or explicitly None."""

    graph_node_offsets: IntArray
    graph_edge_offsets: IntArray
    edge_version_ids: StringArray
    valid_from_us: IntArray | None
    valid_to_us: IntArray | None
    valid_to_open: BoolArray | None
    positive_time_us: IntArray
    negative_time_us: IntArray | None
    node_weights: FloatArray
    edge_weights: FloatArray


@dataclass(slots=True)
class SampledSubgraphBatch:
    """Framework-neutral sampled subgraph batch.

    Node IDs inside ``senders``, ``receivers``, ``positives``, and ``negatives``
    are local to this batch. ``node_ids_global`` maps each local node row back to
    the compact global node ID in the ``SamplerSnapshot``.

    Attributes:
        node_ids_global: Compact global node IDs included in this batch.
        node_type_ids: Node type IDs aligned with ``node_ids_global``.
        senders: Local source node IDs for sampled edges.
        receivers: Local target node IDs for sampled edges.
        edge_ids_global: Compact global edge IDs included in this batch.
        edge_relation_ids: Relation IDs aligned with ``edge_ids_global``.
        positives: Local positive triples shaped ``(num_positives, 3)``.
        negatives: Local negative triples, usually shaped ``(num_positives,
            negatives_per_positive, 3)``.
        graph_node_offsets: Optional graph component offsets for packed batches.
        graph_edge_offsets: Optional edge component offsets for packed batches.
        edge_version_ids: Edge-version IDs aligned with ``edge_ids_global`` for
            temporal snapshots, otherwise ``None``.
        valid_from_us: Inclusive valid starts aligned with sampled edges.
        valid_to_us: Exclusive valid ends, with zero for open intervals.
        valid_to_open: Open-end masks aligned with sampled edges.
        positive_time_us: Example times aligned with positive triples.
        negative_time_us: Example times aligned with grouped negatives.
        negative_diagnostics: Deterministic rejection and exhaustion counters.
        node_weights: Optional per-node training weights aligned with
            ``node_ids_global``, e.g. GraphSAINT inclusion-probability
            normalization.
        edge_weights: Optional per-edge training weights aligned with
            ``edge_ids_global``.

    Examples:
        Convert to plain NumPy arrays::

            arrays = batch.to_numpy()
            edge_index = np.stack([arrays["senders"], arrays["receivers"]])
    """

    node_ids_global: IntArray
    node_type_ids: IntArray
    senders: IntArray
    receivers: IntArray
    edge_ids_global: IntArray
    edge_relation_ids: IntArray
    positives: IntArray
    negatives: IntArray
    graph_node_offsets: IntArray | None = None
    graph_edge_offsets: IntArray | None = None
    edge_version_ids: StringArray | None = None
    valid_from_us: IntArray | None = None
    valid_to_us: IntArray | None = None
    valid_to_open: BoolArray | None = None
    positive_time_us: IntArray | None = None
    negative_time_us: IntArray | None = None
    negative_diagnostics: dict[str, int] | None = None
    node_weights: FloatArray | None = None
    edge_weights: FloatArray | None = None

    @property
    def n_nodes(self) -> int:
        """Number of node rows in this batch (local ID space size)."""
        return int(self.node_ids_global.size)

    @property
    def n_edges(self) -> int:
        """Number of edge rows in this batch (global edge ID space size)."""
        return int(self.edge_ids_global.size)

    def to_padded(
        self,
        *,
        max_nodes: int | None = None,
        max_edges: int | None = None,
        buckets: Sequence[tuple[int, int]] | None = None,
    ) -> PaddedTopology:
        """Copy topology to fixed capacities or the first fitting (node, edge) bucket.

        Node capacity includes one reserved sink. Overflow raises ValueError.
        Labels, weights, component offsets and temporal data stay on this batch.
        """
        if buckets is None:
            if max_nodes is None or max_edges is None:
                raise ValueError("supply both max_nodes and max_edges or buckets")
            buckets = [(max_nodes, max_edges)]
        elif max_nodes is not None or max_edges is not None:
            raise ValueError("choose fixed capacities or buckets, not both")
        n, e = self.n_nodes, self.n_edges
        nodes, edges = _capacity(n, e, buckets)
        for indices in (self.senders, self.receivers):
            if indices.size and (indices.min() < 0 or indices.max() >= n):
                raise ValueError("edge endpoint outside the real node frame")

        def pad(values: IntArray, count: int, capacity: int, fill: int = 0) -> IntArray:
            if values.shape != (count,) or values.dtype.kind not in "iu":
                raise ValueError("expected aligned one-dimensional integer topology arrays")
            result = np.full(capacity, fill, dtype=np.int64)
            result[:count] = values
            return result

        return PaddedTopology(
            node_ids_global=pad(self.node_ids_global, n, nodes, -1),
            node_type_ids=pad(self.node_type_ids, n, nodes),
            senders=pad(self.senders, e, edges, nodes - 1),
            receivers=pad(self.receivers, e, edges, nodes - 1),
            edge_ids_global=pad(self.edge_ids_global, e, edges, -1),
            edge_relation_ids=pad(self.edge_relation_ids, e, edges),
            node_mask=np.arange(nodes) < n,
            edge_mask=np.arange(edges) < e,
            n_node=n,
            n_edge=e,
        )

    def to_numpy(self) -> NumpyBatch:
        """Return arrays without framework-specific conversion.

        Returns:
            Dictionary containing NumPy arrays for nodes, edges, positives, and
            negatives. Partially populated temporal companions can be ``None``.
        """
        result: NumpyBatch = {
            "node_ids_global": self.node_ids_global,
            "node_type_ids": self.node_type_ids,
            "senders": self.senders,
            "receivers": self.receivers,
            "edge_ids_global": self.edge_ids_global,
            "edge_relation_ids": self.edge_relation_ids,
            "positives": self.positives,
            "negatives": self.negatives,
        }
        if self.edge_version_ids is not None:
            result.update({
                "edge_version_ids": self.edge_version_ids,
                "valid_from_us": self.valid_from_us,
                "valid_to_us": self.valid_to_us,
                "valid_to_open": self.valid_to_open,
            })
        if self.positive_time_us is not None:
            result["positive_time_us"] = self.positive_time_us
            result["negative_time_us"] = self.negative_time_us
        if self.graph_node_offsets is not None:
            result["graph_node_offsets"] = self.graph_node_offsets
        if self.graph_edge_offsets is not None:
            result["graph_edge_offsets"] = self.graph_edge_offsets
        if self.node_weights is not None:
            result["node_weights"] = self.node_weights
        if self.edge_weights is not None:
            result["edge_weights"] = self.edge_weights
        return result

    def to_arrow(self):
        """Return a PyArrow table for nodes and edges plus triple arrays.

        Returns:
            Dictionary with Arrow tables for ``nodes``, ``edges``, ``positives``,
            and ``negatives``. If negatives are grouped, a
            ``negative_group_offsets`` Arrow array is included.

        Raises:
            ImportError: If ``pyarrow`` is not installed.

        Examples:
            Export node and edge tables::

                arrow_batch = batch.to_arrow()
                node_table = arrow_batch["nodes"]
        """
        try:
            import pyarrow as pa
        except ImportError as exc:
            raise ImportError("Missing optional dependency 'pyarrow' required for SampledSubgraphBatch.to_arrow") from exc
        positives = self.positives.reshape(-1, 3) if self.positives.size else np.empty((0, 3), dtype=np.int64)
        negatives = self.negatives.reshape(-1, 3) if self.negatives.size else np.empty((0, 3), dtype=np.int64)
        edge_columns = {
            "edge_id_global": self.edge_ids_global,
            "sender": self.senders,
            "receiver": self.receivers,
            "relation_id": self.edge_relation_ids,
        }
        node_columns = {"node_id_global": self.node_ids_global, "node_type_id": self.node_type_ids}
        if self.node_weights is not None:
            node_columns["weight"] = self.node_weights
        if self.edge_weights is not None:
            edge_columns["weight"] = self.edge_weights
        if self.edge_version_ids is not None:
            edge_columns.update({
                "edge_version_id": self.edge_version_ids,
                "valid_from_us": self.valid_from_us,
                "valid_to_us": self.valid_to_us,
                "valid_to_open": self.valid_to_open,
            })
        result = {
            "nodes": pa.table(node_columns),
            "edges": pa.table(edge_columns),
            "positives": pa.table({"src": positives[:, 0], "rel": positives[:, 1], "dst": positives[:, 2]}),
            "negatives": pa.table({"src": negatives[:, 0], "rel": negatives[:, 1], "dst": negatives[:, 2]}),
        }
        if self.positive_time_us is not None:
            result["positive_time_us"] = pa.array(self.positive_time_us)
            result["negative_time_us"] = pa.array(self.negative_time_us.reshape(-1))
        if self.negatives.ndim == 3:
            result["negative_group_offsets"] = pa.array(np.arange(self.negatives.shape[0] + 1) * self.negatives.shape[1])
        return result

    def to_pyg(self):
        """Return a PyTorch Geometric-style dictionary of tensors.

        Returns:
            Dictionary with ``edge_index``, node/edge type tensors, global ID
            tensors, positive/negative label tensors, and temporal edge-version
            IDs as string-array metadata when present.

        Raises:
            ImportError: If ``torch`` is not installed.
        """
        try:
            import torch
        except ImportError as exc:
            raise ImportError("Missing optional dependency 'torch' required for SampledSubgraphBatch.to_pyg") from exc
        result = {
            "num_nodes": self.n_nodes,
            "edge_index": torch.as_tensor(np.stack([self.senders, self.receivers]), dtype=torch.long),
            "node_type": torch.as_tensor(self.node_type_ids, dtype=torch.long),
            "edge_type": torch.as_tensor(self.edge_relation_ids, dtype=torch.long),
            "node_id_global": torch.as_tensor(self.node_ids_global, dtype=torch.long),
            "edge_id_global": torch.as_tensor(self.edge_ids_global, dtype=torch.long),
            "positives": torch.as_tensor(self.positives, dtype=torch.long),
            "negatives": torch.as_tensor(self.negatives, dtype=torch.long),
        }
        if self.edge_version_ids is not None:
            result.update({
                "edge_version_ids": self.edge_version_ids.copy(),
                "valid_from_us": torch.as_tensor(self.valid_from_us, dtype=torch.long),
                "valid_to_us": torch.as_tensor(self.valid_to_us, dtype=torch.long),
                "valid_to_open": torch.as_tensor(self.valid_to_open, dtype=torch.bool),
            })
        if self.positive_time_us is not None:
            result["positive_time_us"] = torch.as_tensor(self.positive_time_us, dtype=torch.long)
            result["negative_time_us"] = torch.as_tensor(self.negative_time_us, dtype=torch.long)
        if self.node_weights is not None:
            result["node_weight"] = torch.as_tensor(self.node_weights, dtype=torch.float64)
        if self.edge_weights is not None:
            result["edge_weight"] = torch.as_tensor(self.edge_weights, dtype=torch.float64)
        return result

    def to_tf_gnns(self):
        """Return a TensorFlow-friendly graph dictionary and labels.

        Returns:
            Tuple ``(graph, labels)`` where both entries contain TensorFlow
            tensors. The graph dictionary follows the lightweight tensor-dict
            format used by the TarKG example.

        Raises:
            ImportError: If ``tensorflow`` is not installed.
        """
        try:
            import tensorflow as tf
        except ImportError as exc:
            raise ImportError("Missing optional dependency 'tensorflow' required for SampledSubgraphBatch.to_tf_gnns") from exc
        graph = {
            "nodes": tf.convert_to_tensor(self.node_ids_global, dtype=tf.int64),
            "node_type_ids": tf.convert_to_tensor(self.node_type_ids, dtype=tf.int64),
            "edges": tf.convert_to_tensor(self.edge_ids_global, dtype=tf.int64),
            "edge_relation_ids": tf.convert_to_tensor(self.edge_relation_ids, dtype=tf.int64),
            "senders": tf.convert_to_tensor(self.senders, dtype=tf.int64),
            "receivers": tf.convert_to_tensor(self.receivers, dtype=tf.int64),
            "n_nodes": tf.convert_to_tensor([self.n_nodes], dtype=tf.int64),
            "n_edges": tf.convert_to_tensor([self.n_edges], dtype=tf.int64),
            "n_graphs": tf.convert_to_tensor([1], dtype=tf.int64),
        }
        if self.edge_version_ids is not None:
            graph.update({
                "edge_version_ids": tf.convert_to_tensor(self.edge_version_ids, dtype=tf.string),
                "valid_from_us": tf.convert_to_tensor(self.valid_from_us, dtype=tf.int64),
                "valid_to_us": tf.convert_to_tensor(self.valid_to_us, dtype=tf.int64),
                "valid_to_open": tf.convert_to_tensor(self.valid_to_open, dtype=tf.bool),
            })
        if self.node_weights is not None:
            graph["node_weights"] = tf.convert_to_tensor(self.node_weights, dtype=tf.float64)
        if self.edge_weights is not None:
            graph["edge_weights"] = tf.convert_to_tensor(self.edge_weights, dtype=tf.float64)
        labels = {
            "positives": tf.convert_to_tensor(self.positives, dtype=tf.int64),
            "negatives": tf.convert_to_tensor(self.negatives, dtype=tf.int64),
        }
        if self.positive_time_us is not None:
            labels["positive_time_us"] = tf.convert_to_tensor(self.positive_time_us, dtype=tf.int64)
            labels["negative_time_us"] = tf.convert_to_tensor(self.negative_time_us, dtype=tf.int64)
        return graph, labels

    def to_dgl(self):
        """Return a DGL graph with node/edge features and label tensors.

        Returns:
            Tuple ``(graph, labels)`` where ``graph`` is a DGL graph and labels
            contains positive and negative PyTorch tensors. Temporal graphs keep
            string edge-version IDs on ``graph.edge_version_ids``.

        Raises:
            ImportError: If ``dgl`` or ``torch`` is not installed.
        """
        try:
            import dgl
            import torch
        except ImportError as exc:
            raise ImportError("Missing optional dependencies 'dgl' and 'torch' required for SampledSubgraphBatch.to_dgl") from exc
        graph = dgl.graph((torch.as_tensor(self.senders, dtype=torch.long), torch.as_tensor(self.receivers, dtype=torch.long)), num_nodes=self.n_nodes)
        graph.ndata["type_id"] = torch.as_tensor(self.node_type_ids, dtype=torch.long)
        graph.ndata["global_id"] = torch.as_tensor(self.node_ids_global, dtype=torch.long)
        graph.edata["relation_id"] = torch.as_tensor(self.edge_relation_ids, dtype=torch.long)
        graph.edata["global_id"] = torch.as_tensor(self.edge_ids_global, dtype=torch.long)
        if self.node_weights is not None:
            graph.ndata["weight"] = torch.as_tensor(self.node_weights, dtype=torch.float64)
        if self.edge_weights is not None:
            graph.edata["weight"] = torch.as_tensor(self.edge_weights, dtype=torch.float64)
        if self.edge_version_ids is not None:
            graph.edge_version_ids = self.edge_version_ids.copy()
            graph.edata["valid_from_us"] = torch.as_tensor(self.valid_from_us, dtype=torch.long)
            graph.edata["valid_to_us"] = torch.as_tensor(self.valid_to_us, dtype=torch.long)
            graph.edata["valid_to_open"] = torch.as_tensor(self.valid_to_open, dtype=torch.bool)
        labels = {
            "positives": torch.as_tensor(self.positives, dtype=torch.long),
            "negatives": torch.as_tensor(self.negatives, dtype=torch.long),
        }
        if self.positive_time_us is not None:
            labels["positive_time_us"] = torch.as_tensor(self.positive_time_us, dtype=torch.long)
            labels["negative_time_us"] = torch.as_tensor(self.negative_time_us, dtype=torch.long)
        return graph, labels
