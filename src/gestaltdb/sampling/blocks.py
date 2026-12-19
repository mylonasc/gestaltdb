"""Optional named frame counts, masks and temporal companions for to_blocks."""

from __future__ import annotations

import numpy as np

from ._arrays import Array
from .engine import LayeredSampleBatch
from .snapshot import SamplerSnapshot


def message_blocks(
    batch: LayeredSampleBatch, snapshot: SamplerSnapshot, *, masks: bool = False
) -> list[dict[str, Array | int]]:
    """Extend the existing COO blocks in sampling order without reindexing.

    Counts refer to distinct source/destination rows and edge occurrences.
    These frames are unpadded, so requested masks are entirely true. Temporal
    arrays, when present, are borrowed from the corresponding sampled layer.
    """
    result = []
    for layer, block in zip(batch.layers, batch.to_blocks(snapshot)):
        frame: dict[str, Array | int] = dict(block)
        for key, name in (("src_nodes", "src"), ("dst_nodes", "dst"), ("edge_ids", "edge")):
            count = len(block[key])
            frame[f"n_{name}"] = count
            if masks:
                frame[f"{name}_mask"] = np.ones(count, dtype=np.bool_)
        for field in ("edge_version_ids", "valid_from_us", "valid_to_us", "valid_to_open"):
            values = getattr(layer, field)
            if values is not None:
                if values.shape != block["edge_ids"].shape:
                    raise ValueError(f"{field} must align with sampled edge occurrences")
                frame[field] = values
        result.append(frame)
    return result
