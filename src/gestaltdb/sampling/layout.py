"""Contiguous local COO or sender-major CSR for array and DLPack consumers."""

from __future__ import annotations

from typing import Literal

import numpy as np

from ._arrays import Array
from .batch import SampledSubgraphBatch


def topology_arrays(
    batch: SampledSubgraphBatch, *, layout: Literal['coo', 'csr'] = 'coo',
    dtype: Literal['int32', 'int64'] = 'int64',
) -> dict[str, Array]:
    """Return writable CPU arrays; borrow compatible buffers, copy otherwise.

    CSR includes ``edge_order`` mapping each column to its original COO
    occurrence. Apply it to any companion arrays not returned here.
    """
    if layout not in ('coo', 'csr') or dtype not in ('int32', 'int64'):
        raise ValueError('expected coo or csr and int32 or int64')
    limit = np.iinfo(np.dtype(dtype)).max
    n, e = batch.n_nodes, batch.n_edges
    if max(n, e) > limit:
        raise OverflowError('frame exceeds requested index width')

    def prepare(values: Array, size: int, *, endpoint: bool = False) -> Array:
        if values.shape != (size,) or values.dtype.kind not in 'iu':
            raise ValueError('expected aligned integer vectors')
        if size:
            low, high = int(values.min()), int(values.max())
            if low < 0 or (endpoint and high >= n):
                raise ValueError('invalid compact ID or local endpoint')
            if high > limit:
                raise OverflowError('ID exceeds requested index width')
        return np.require(values, dtype=np.dtype(dtype), requirements=['C', 'A', 'W'])

    src = prepare(batch.senders, e, endpoint=True)
    dst = prepare(batch.receivers, e, endpoint=True)
    nodes = prepare(batch.node_ids_global, n)
    edges = prepare(batch.edge_ids_global, e)
    if layout == 'coo':
        return dict(senders=src, receivers=dst, node_ids_global=nodes, edge_ids_global=edges)
    order = np.argsort(src, kind='stable').astype(dtype, copy=False)
    ptr = np.empty(n + 1, dtype=dtype)
    ptr[0] = 0
    np.cumsum(np.bincount(src, minlength=n), out=ptr[1:])
    return dict(indptr=ptr, indices=dst[order], edge_order=order,
                node_ids_global=nodes, edge_ids_global=edges[order])
