"""Static-shape subgraph handoff and compiled reduction parity."""

import numpy as np
import pytest

from gestaltdb.sampling import SampledSubgraphBatch


def batch(size):
    rows = np.arange(size, dtype=np.int64)
    return SampledSubgraphBatch(
        node_ids_global=rows[::-1], node_type_ids=rows + 1,
        senders=rows, receivers=np.zeros_like(rows),
        edge_ids_global=2 * rows, edge_relation_ids=rows + 3,
        positives=np.empty((0, 3), dtype=np.int64),
        negatives=np.empty((0, 0, 3), dtype=np.int64),
    )


@pytest.mark.parametrize('size', [0, 1, 3])
def test_sink_isolates_padded_messages(size):
    original = batch(size)
    frame = original.to_padded(max_nodes=4, max_edges=5)
    assert (frame.n_node, frame.n_edge) == (size, size)
    assert frame.node_mask.dtype == frame.edge_mask.dtype == np.bool_
    np.testing.assert_array_equal(frame.node_mask, np.arange(4) < size)
    np.testing.assert_array_equal(frame.edge_mask, np.arange(5) < size)
    for key in ('senders', 'receivers', 'node_ids_global', 'edge_ids_global',
                'node_type_ids', 'edge_relation_ids'):
        values = getattr(frame, key)
        assert values.flags.c_contiguous and values.dtype == np.int64
        np.testing.assert_array_equal(values[:size], getattr(original, key))
        assert not np.shares_memory(values, getattr(original, key))
    for endpoint in (frame.senders, frame.receivers):
        assert np.all(endpoint[size:] == 3)
        assert np.all((endpoint >= 0) & (endpoint < 4))
    counts = np.bincount(frame.receivers, minlength=4)
    np.testing.assert_array_equal(counts, [size, 0, 0, 5 - size])


def test_gather_skips_padding_and_preserves_feature_dimensions():
    frame = batch(2).to_padded(buckets=[(2, 2), (3, 4)])
    features = np.arange(1, 7, dtype=np.float32).reshape(3, 2)
    x = frame.gather_nodes(features)
    assert x.dtype == features.dtype
    np.testing.assert_array_equal(x, [[3, 4], [1, 2], [0, 0]])
    np.testing.assert_array_equal(frame.gather_edges(features[:, 0]), [1, 5, 0, 0])
    with pytest.raises(ValueError, match='cover'):
        frame.gather_edges(features[:2])
    empty = batch(0).to_padded(max_nodes=1, max_edges=2)
    np.testing.assert_array_equal(empty.gather_edges(features[:0]), np.zeros((2, 2)))


def test_bucket_selection_and_exact_fit():
    buckets = [(1, 0), (3, 2), (5, 2), (5, 4)]
    for size, expected in [(0, (1, 0)), (2, (3, 2)), (3, (5, 4))]:
        frame = batch(size).to_padded(buckets=buckets)
        assert (frame.node_mask.size, frame.edge_mask.size) == expected


@pytest.mark.parametrize('kwargs', [
    {}, {'max_nodes': 3}, {'max_nodes': 2, 'max_edges': 2},
    {'max_nodes': 3, 'max_edges': 1}, {'buckets': []},
    {'buckets': [(3, 2), (4, 1)]}, {'buckets': [(2, 2)]},
    {'buckets': [(3, 2)], 'max_edges': 2}, {'buckets': [(3.5, 2)]},
])
def test_invalid_or_insufficient_capacity(kwargs):
    with pytest.raises(ValueError):
        batch(2).to_padded(**kwargs)


def test_invalid_real_endpoint_cannot_use_sink():
    original = batch(2)
    original.receivers[0] = 2
    with pytest.raises(ValueError, match='endpoint'):
        original.to_padded(max_nodes=3, max_edges=2)


def test_jit_one_trace_per_bucket():
    jax = pytest.importorskip('jax')
    traces = []

    @jax.jit
    def step(frame):
        traces.append(frame.node_mask.shape)
        messages = frame.senders + 1
        totals = jax.ops.segment_sum(messages, frame.receivers, frame.node_mask.size)
        return jax.numpy.where(frame.node_mask, totals, 0).sum()

    for size in [2, 0, 3, 1, 4, 5, 2]:
        frame = batch(size).to_padded(buckets=[(4, 4), (6, 8)])
        assert int(step(frame)) == size * (size + 1) // 2
    assert traces == [(4,), (6,)]
