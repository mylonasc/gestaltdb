"""Bind external NumPy feature tables to immutable snapshot row order."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal, NamedTuple

import numpy as np

from ._arrays import Array, StringArray
from .snapshot import SamplerSnapshot, _sha256_file

Entity = Literal["node", "edge"]


class FeatureRows(NamedTuple):
    """Read-only views in compact ID order. Version IDs disambiguate history."""

    ids: StringArray
    versions: StringArray | None = None


def _readonly(array: StringArray) -> StringArray:
    view: StringArray = array.view()
    view.flags.writeable = False
    return view


def feature_rows(snapshot: SamplerSnapshot, entity: Entity) -> FeatureRows:
    """Return the keys an external feature producer must preserve in order."""
    if entity == "node":
        return FeatureRows(_readonly(snapshot.external_node_ids))
    if entity == "edge":
        versions = snapshot.edge_version_ids
        return FeatureRows(_readonly(snapshot.external_edge_ids),
                           None if versions is None else _readonly(versions))
    raise ValueError("entity must be node or edge")


def _digest(keys: StringArray) -> str:
    digest = hashlib.sha256()
    digest.update(keys.dtype.str.encode("ascii"))
    # Bound scratch space even for non-contiguous or memory-mapped keys.
    step = max(1, (1 << 20) // keys.itemsize)
    for start in range(0, len(keys), step):
        digest.update(keys[start:start + step].tobytes())
    return digest.hexdigest()


def _binding(snapshot: SamplerSnapshot, entity: Entity) -> dict[str, object]:
    identity = snapshot.metadata.get("snapshot_id")
    if not isinstance(identity, str) or not identity:
        raise ValueError("feature tables require a snapshot_id; rebuild the snapshot")
    rows = feature_rows(snapshot, entity)
    return {
        "schema": 1, "entity": entity, "snapshot_id": identity,
        "format_version": snapshot.metadata["format_version"], "rows": len(rows.ids),
        "ids_sha256": _digest(rows.ids),
        "versions_sha256": None if rows.versions is None else _digest(rows.versions),
    }


def _table(path: Path, count: int) -> Array:
    data = np.load(path, mmap_mode="r", allow_pickle=False)
    if isinstance(data, np.lib.npyio.NpzFile):
        data.close()
        raise ValueError("expected a single .npy feature table")
    if not isinstance(data, np.memmap) or data.ndim == 0 or len(data) != count:
        raise ValueError(f"expected a .npy feature table with {count} rows")
    if data.dtype.kind not in "biufc":
        raise ValueError("feature rows must be numeric or boolean")
    return data


def bind_features(snapshot: SamplerSnapshot, entity: Entity, path: str | Path, *,
                  rows: FeatureRows) -> Path:
    """Check the producer's ordered keys and write a new adjacent JSON manifest."""
    path = Path(path)
    expected = feature_rows(snapshot, entity)
    if not isinstance(rows, FeatureRows):
        raise TypeError("rows must be FeatureRows from the feature producer")
    for actual, required in zip(rows, expected):
        if required is None and actual is None:
            continue
        if required is None or actual is None or actual.shape != required.shape:
            raise ValueError("feature keys do not match snapshot rows")
        for start in range(0, len(required), 8192):
            if not np.array_equal(actual[start:start + 8192], required[start:start + 8192]):
                raise ValueError("feature keys differ from snapshot row order")
    binding = _binding(snapshot, entity)
    _table(path, len(expected.ids))
    binding["table_sha256"] = _sha256_file(path)
    manifest = path.with_name(path.name + ".json")
    with manifest.open("x", encoding="utf-8") as output:
        json.dump(binding, output, sort_keys=True, indent=2)
    return manifest


def open_features(snapshot: SamplerSnapshot, entity: Entity, path: str | Path) -> Array:
    """Verify the snapshot, row order and full file before returning a read-only map."""
    path = Path(path)
    manifest = json.loads(path.with_name(path.name + ".json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("invalid feature manifest")
    checksum = manifest.pop("table_sha256", None)
    if manifest != _binding(snapshot, entity):
        raise ValueError("feature manifest does not match snapshot or row mapping")
    if checksum != _sha256_file(path):
        raise ValueError("feature table checksum mismatch")
    return _table(path, len(feature_rows(snapshot, entity).ids))
