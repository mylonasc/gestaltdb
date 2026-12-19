import gc

import numpy as np
import pytest

from gestaltdb.sampling import SampledSubgraphBatch
from gestaltdb.sampling.layout import topology_arrays


def sample():
    return SampledSubgraphBatch(
        node_ids_global=np.arange(4), node_type_ids=np.zeros(4, dtype=np.int64),
        senders=np.array([2, 0, 2]), receivers=np.array([3, 2, 1]),
        edge_ids_global=np.array([9, 3, 7]), edge_relation_ids=np.arange(3),
        positives=np.empty((0, 3), dtype=np.int64), negatives=np.empty((0, 0, 3), dtype=np.int64),
    )


@pytest.mark.parametrize('dtype', ['int32', 'int64'])
def test_csr_reorders_occurrences_and_keeps_isolated_nodes(dtype):
    batch = sample()
    csr = topology_arrays(batch, layout='csr', dtype=dtype)
    assert all(a.dtype == dtype and a.flags.c_contiguous for a in csr.values())
    np.testing.assert_array_equal(csr['indptr'], [0, 1, 1, 3, 3])
    np.testing.assert_array_equal(csr['indices'], [2, 3, 1])
    np.testing.assert_array_equal(csr['edge_ids_global'], [3, 9, 7])
    np.testing.assert_array_equal(batch.edge_ids_global[csr['edge_order']], csr['edge_ids_global'])


def test_borrow_and_detach_readonly_or_strided_inputs(tmp_path):
    batch = sample()
    np.save(tmp_path / 'rows.npy', batch.edge_ids_global)
    batch.edge_ids_global = np.load(tmp_path / 'rows.npy', mmap_mode='r')
    batch.receivers = batch.receivers[::-1]
    arrays = topology_arrays(batch)
    assert np.shares_memory(arrays['senders'], batch.senders)
    for key in ('receivers', 'edge_ids_global'):
        assert not np.shares_memory(arrays[key], getattr(batch, key))
        assert arrays[key].flags.writeable and arrays[key].flags.c_contiguous
    batch.node_ids_global[1] = 2**32
    with pytest.raises(OverflowError):
        topology_arrays(batch, dtype='int32')


@pytest.mark.parametrize('runtime', ['torch', 'jax', 'tensorflow'])
def test_dlpack_owner_survives_repeated_draws(runtime):
    lib = pytest.importorskip(runtime)
    retained = []
    for i in range(5):
        batch = sample()
        batch.edge_ids_global += i
        values = topology_arrays(batch, dtype='int32')['edge_ids_global']
        if runtime == 'torch':
            tensor = lib.from_dlpack(values)
            assert tensor.data_ptr() == values.ctypes.data
        elif runtime == 'jax':
            tensor = lib.dlpack.from_dlpack(values)
        else:
            tensor = lib.experimental.dlpack.from_dlpack(values.__dlpack__())
        retained.append(tensor)
    del values, batch
    gc.collect()
    for i, tensor in enumerate(retained):
        np.testing.assert_array_equal(np.asarray(tensor), np.array([9, 3, 7]) + i)
