from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

import numpy as np
import pytest

from gestaltdb.sampling import SamplerSnapshot
from gestaltdb.sampling.sidecars import FeatureRows, bind_features, feature_rows, open_features


def build(path):
    return SamplerSnapshot.from_edge_arrays(
        path, external_node_ids=['a', 'b', 'c'], external_edge_ids=['ab', 'bc'],
        external_relation_ids=['r'], src_int=[0, 1], dst_int=[1, 2], rel_int=[0, 0],
    )


def read_worker(root, mode):
    snapshot = SamplerSnapshot.load(root / 'snapshot', mmap=mode == 'memmap')
    x = open_features(snapshot, 'node', root / 'node.npy')
    e = open_features(snapshot, 'edge', root / 'edge.npy')
    assert not x.flags.writeable and not e.flags.writeable
    assert isinstance(x, np.memmap) and isinstance(e, np.memmap)
    return x[[2, 0, 2]].tolist(), e[[1, 0]].tolist()


def test_reopen_in_spawned_workers(tmp_path):
    snapshot = build(tmp_path / 'snapshot')
    for entity, values in [('node', [10, 11, 12]), ('edge', [23, 24])]:
        path = tmp_path / f'{entity}.npy'
        np.save(path, values)
        keys = feature_rows(snapshot, entity)
        assert not keys.ids.flags.writeable
        bind_features(snapshot, entity, path, rows=keys)
    with ProcessPoolExecutor(2, mp_context=get_context('spawn')) as pool:
        futures = [pool.submit(read_worker, tmp_path, mode) for mode in ('ram', 'memmap')]
        for future in futures:
            assert future.result(timeout=30) == ([12, 10, 12], [24, 23])


def test_reject_stale_or_reordered_features(tmp_path):
    snapshot = build(tmp_path / 'snapshot')
    path = tmp_path / 'x.npy'
    rows = feature_rows(snapshot, 'node')
    np.save(path, [10, 11])
    with pytest.raises(ValueError, match='3 rows'):
        bind_features(snapshot, 'node', path, rows=rows)
    np.save(path, [10, 11, 12])
    with pytest.raises(ValueError, match='row order'):
        bind_features(snapshot, 'node', path, rows=FeatureRows(rows.ids[::-1]))
    bind_features(snapshot, 'node', path, rows=rows)
    with pytest.raises(FileExistsError):
        bind_features(snapshot, 'node', path, rows=rows)
    with pytest.raises(ValueError, match='manifest'):
        open_features(build(tmp_path / 'other'), 'node', path)
    with pytest.raises(ValueError, match='manifest'):
        open_features(snapshot, 'edge', path)
    np.save(path, [11, 10, 12])
    with pytest.raises(ValueError, match='checksum'):
        open_features(snapshot, 'node', path)


def test_versions_disambiguate_repeated_edge_ids(tmp_path):
    snapshot = build(tmp_path / 'snapshot')
    snapshot.external_edge_ids = np.array(['link', 'link'])
    snapshot.edge_version_ids = np.array(['v1', 'v2'])
    path = tmp_path / 'e.npy'
    np.save(path, [5, 9])
    rows = feature_rows(snapshot, 'edge')
    with pytest.raises(ValueError, match='keys'):
        bind_features(snapshot, 'edge', path, rows=FeatureRows(rows.ids))
    bind_features(snapshot, 'edge', path, rows=rows)
    assert open_features(snapshot, 'edge', path)[1] == 9
    snapshot.edge_version_ids = snapshot.edge_version_ids[::-1]
    with pytest.raises(ValueError, match='mapping'):
        open_features(snapshot, 'edge', path)
