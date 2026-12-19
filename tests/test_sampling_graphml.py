"""Exercise feature-row alignment across the GraphML training handoff."""

import numpy as np
import pytest

from gestaltdb.sampling import AsyncBatchFeeder, NeighborSamplingSpec, SamplerEngine, SamplerSnapshot
from gestaltdb.sampling.blocks import message_blocks
from gestaltdb.sampling.layout import topology_arrays
from gestaltdb.sampling.sidecars import bind_features, feature_rows, open_features


def test_prefetched_snapshot_alignment(tmp_path):
    path = tmp_path / 'snapshot'
    snapshot = SamplerSnapshot.from_edge_arrays(
        path, external_node_ids=['b', 'c', 'a', 'd'], external_edge_ids=['bc', 'ca', 'ad', 'bd'],
        external_relation_ids=['r'], src_int=[0, 1, 2, 0], dst_int=[1, 2, 3, 3], rel_int=[0] * 4,
    )
    for entity in ('node', 'edge'):
        keys = feature_rows(snapshot, entity)
        # Encode external endpoint labels, independently of the compact ordering.
        values = np.array([[ord(c) for c in label] for label in keys.ids], dtype=np.int32)
        file = tmp_path / f'{entity}.npy'
        np.save(file, values)
        bind_features(snapshot, entity, file, rows=keys)

    loaded = SamplerSnapshot.load(path, mmap=True)
    nodes = open_features(loaded, 'node', tmp_path / 'node.npy')
    edges = open_features(loaded, 'edge', tmp_path / 'edge.npy')
    engine = SamplerEngine(loaded, seed=42)
    epoch = (engine.sample_subgraph([seed], fanouts=[1]) for seed in [3, 0, 2, 1])
    with AsyncBatchFeeder(epoch.__next__, max_prefetch=1) as feeder:
        batches = list(feeder)
    assert len(batches) == 4
    for batch in batches:
        frame = batch.to_padded(buckets=[(3, 2), (5, 6)])
        x, e = frame.gather_nodes(nodes), frame.gather_edges(edges)
        # Both endpoints and features must vanish at dummy edges, even unmasked.
        np.testing.assert_array_equal(x[frame.senders, 0], e[:, 0])
        np.testing.assert_array_equal(x[frame.receivers, 0], e[:, 1])
        csr = topology_arrays(batch, layout='csr', dtype='int32')
        ordered = edges[csr['edge_ids_global']]
        np.testing.assert_array_equal(ordered, e[csr['edge_order']])
        np.testing.assert_array_equal(np.repeat(x[:frame.n_node, 0], np.diff(csr['indptr'])), ordered[:, 0])
        np.testing.assert_array_equal(x[csr['indices'], 0], ordered[:, 1])


def test_temporal_block_sidecar_reload(tmp_path):
    pytest.importorskip('lmdb')
    from gestaltdb import TemporalContext
    from gestaltdb.graphdb import Edge, GraphDB, Node
    from gestaltdb.kvstores import LMDBStore
    from gestaltdb.serializers import PickleSerializer

    graph = GraphDB(LMDBStore(path=str(tmp_path / 'db')), PickleSerializer())
    try:
        for name in ('a', 'b'):
            graph.temporal.put_node_version(Node(name), valid=(0, None))
        for interval in [(0, 10), (10, None)]:
            graph.temporal.put_edge_version(Edge('ab', 'a', 'b', properties={'type': 'r'}), valid=interval)
        snapshot = graph.build_sampler_snapshot(tmp_path / 'snapshot', temporal=True, time_bucket='none')
    finally:
        graph.close()
    keys = feature_rows(snapshot, 'edge')
    assert len(set(keys.versions)) == 2 and len(set(keys.ids)) == 1
    table = tmp_path / 'versions.npy'
    np.save(table, snapshot.valid_from_us)
    bind_features(snapshot, 'edge', table, rows=keys)
    loaded = SamplerSnapshot.load(tmp_path / 'snapshot', mmap=True)
    features = open_features(loaded, 'edge', table)
    engine = SamplerEngine(loaded, seed=0)
    for point, start in [(9, 0), (10, 10)]:
        batch = engine.sample_layers(
            [loaded.node_int('a')], [NeighborSamplingSpec(fanout=3, replace=True, direction='out')],
            temporal=TemporalContext.as_of(point),
        )
        block = message_blocks(batch, loaded, masks=True)[0]
        assert block['n_edge'] == 3
        np.testing.assert_array_equal(features[block['edge_ids']], [start] * 3)
        np.testing.assert_array_equal(block['valid_from_us'], features[block['edge_ids']])
        np.testing.assert_array_equal(block['edge_version_ids'], keys.versions[block['edge_ids']])
