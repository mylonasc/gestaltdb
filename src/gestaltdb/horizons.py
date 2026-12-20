"""Named ordered version horizons (generalized clocks) for temporal history.

Versions carry two structural axes — ``valid`` (1D interval) and ``commit_id``
(MVCC durability order) — plus optional immutable named scalar coordinates
called *horizons* (for example ``knowledge_time``, ``chapter``, ``decision_time``,
or ``session_turn``).

Horizons support two explicit modes through :class:`HorizonPolicy`:

- **Filter-only** (``order_by=()``): candidate versions are filtered by indexed
  kind-strict range scans before winner resolution; ``(commit_id, commit_ordinal)``
  remains the winner order.
- **Ordered clock** (``order_by=("knowledge_time", ...)``): out-of-order
  backfills resolve deterministically by ``(*axis_values, commit_id, commit_ordinal)``.

When empty, horizons are omitted from envelopes, indexes, and provenance tokens
so existing bitemporal storage and authentication remain byte-identical.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Literal, TypeAlias, cast

from .temporal import TemporalInstant
from .versioning import TemporalVersionError

KNOWLEDGE_TIME_AXIS = "knowledge_time"
MAX_HORIZONS_PER_VERSION = 16
MAX_HORIZON_NAME_BYTES = 64
MAX_HORIZON_STRING_BYTES = 256

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1
_INT64_BIAS = 1 << 63

HorizonValue: TypeAlias = TemporalInstant | int | float | str
HorizonInput: TypeAlias = TemporalInstant | datetime | int | float | str
HorizonKind: TypeAlias = Literal["t", "i", "f", "s"]
HorizonMissingPolicy: TypeAlias = Literal["exclude", "include"]


def normalize_horizon_name(name: object) -> str:
    """Validate a horizon axis name."""
    if not isinstance(name, str) or not name:
        raise TemporalVersionError("horizon axis name must be a non-empty string")
    if "\x00" in name:
        raise TemporalVersionError("horizon axis name cannot contain NUL bytes")
    encoded = name.encode("utf-8")
    if len(encoded) > MAX_HORIZON_NAME_BYTES:
        raise TemporalVersionError(
            f"horizon axis name exceeds {MAX_HORIZON_NAME_BYTES} UTF-8 bytes"
        )
    return name


def normalize_horizon_value(value: object) -> HorizonValue:
    """Validate and normalize one ordered scalar horizon coordinate."""
    if isinstance(value, TemporalInstant):
        return value
    if isinstance(value, datetime):
        try:
            return TemporalInstant.from_value(value)
        except (TypeError, ValueError) as exc:
            raise TemporalVersionError("horizon datetime must be timezone-aware") from exc
    if isinstance(value, bool):
        raise TemporalVersionError("horizon value cannot be a bool")
    if isinstance(value, int):
        if value < _INT64_MIN or value > _INT64_MAX:
            raise TemporalVersionError("integer horizon value must fit signed 64-bit range")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TemporalVersionError("float horizon value must be finite")
        return 0.0 if value == 0.0 else value
    if isinstance(value, str):
        encoded = value.encode("utf-8")
        if len(encoded) > MAX_HORIZON_STRING_BYTES:
            raise TemporalVersionError(
                f"string horizon value exceeds {MAX_HORIZON_STRING_BYTES} UTF-8 bytes"
            )
        return value
    raise TemporalVersionError(
        "horizon value must be a TemporalInstant, timezone-aware datetime, int, finite float, or str"
    )


def horizon_value_kind(value: HorizonValue) -> HorizonKind:
    """Return the 1-byte kind tag of a normalized horizon value."""
    if isinstance(value, TemporalInstant):
        return "t"
    if isinstance(value, int):
        return "i"
    if isinstance(value, float):
        return "f"
    return "s"


def _encode_float_sortable(value: float) -> bytes:
    normalized = 0.0 if value == 0.0 else value
    packed = bytearray(struct.pack(">d", normalized))
    if packed[0] & 0x80:
        packed = bytearray(byte ^ 0xFF for byte in packed)
    else:
        packed[0] ^= 0x80
    return bytes(packed)


def encode_horizon_value(value: HorizonValue) -> bytes:
    """Encode a horizon value as NUL-free, kind-tagged sortable ASCII bytes."""
    normalized = normalize_horizon_value(value)
    if isinstance(normalized, TemporalInstant):
        return b"t" + normalized.encode_sortable().hex().encode("ascii")
    if isinstance(normalized, int):
        biased = (normalized + _INT64_BIAS).to_bytes(8, "big", signed=False)
        return b"i" + biased.hex().encode("ascii")
    if isinstance(normalized, float):
        return b"f" + _encode_float_sortable(normalized).hex().encode("ascii")
    return b"s" + normalized.encode("utf-8").hex().encode("ascii")


def horizon_kind_range(kind: HorizonKind) -> tuple[bytes, bytes]:
    """Return inclusive floor and exclusive ceiling bytes for one value kind."""
    tag = kind.encode("ascii")
    return tag, tag + b"g"


def horizon_order_key(value: HorizonValue) -> tuple[HorizonKind, int | float | str]:
    """Return a deterministic Python sort key for a normalized horizon value."""
    if isinstance(value, TemporalInstant):
        return ("t", value.epoch_microseconds)
    if isinstance(value, int):
        return ("i", value)
    if isinstance(value, float):
        return ("f", value)
    return ("s", value)


def _compare_same_kind(left: HorizonValue, right: HorizonValue) -> int:
    lk, lv = horizon_order_key(left)
    rk, rv = horizon_order_key(right)
    if lk != rk:
        raise TemporalVersionError("horizon comparison requires matching value kinds")
    if lv < rv:  # type: ignore[operator]
        return -1
    if lv > rv:  # type: ignore[operator]
        return 1
    return 0


def serialize_horizon_value(value: HorizonValue) -> list[object]:
    """Encode one horizon value as a typed JSON pair ``[kind, raw]``."""
    normalized = normalize_horizon_value(value)
    if isinstance(normalized, TemporalInstant):
        return ["t", normalized.epoch_microseconds]
    if isinstance(normalized, int):
        return ["i", normalized]
    if isinstance(normalized, float):
        return ["f", normalized]
    return ["s", normalized]


def deserialize_horizon_value(raw: object) -> HorizonValue:
    """Decode and strictly validate one typed JSON horizon pair."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise TemporalVersionError("serialized horizon value must be a [kind, value] pair")
    kind, item = raw
    if kind == "t":
        if isinstance(item, bool) or not isinstance(item, int):
            raise TemporalVersionError("serialized instant horizon must carry integer microseconds")
        return TemporalInstant(item)
    if kind == "i":
        if isinstance(item, bool) or not isinstance(item, int):
            raise TemporalVersionError("serialized integer horizon must carry an int")
        return normalize_horizon_value(item)
    if kind == "f":
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise TemporalVersionError("serialized float horizon must carry a number")
        return normalize_horizon_value(float(item))
    if kind == "s":
        if not isinstance(item, str):
            raise TemporalVersionError("serialized string horizon must carry a str")
        return normalize_horizon_value(item)
    raise TemporalVersionError(f"unsupported horizon value kind: {kind!r}")


def normalize_horizons(
    value: Mapping[str, HorizonInput] | None,
) -> Mapping[str, HorizonValue]:
    """Validate and freeze an immutable horizon coordinate mapping."""
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, Mapping):
        raise TemporalVersionError("horizons must be a mapping or None")
    if len(value) > MAX_HORIZONS_PER_VERSION:
        raise TemporalVersionError(
            f"version cannot carry more than {MAX_HORIZONS_PER_VERSION} horizons"
        )
    normalized: dict[str, HorizonValue] = {}
    for axis in sorted(value, key=str):
        key = normalize_horizon_name(axis)
        normalized[key] = normalize_horizon_value(value[axis])
    return MappingProxyType(normalized)


def resolve_horizons_input(
    *,
    horizons: Mapping[str, HorizonInput] | None = None,
    knowledge_time: HorizonInput | None = None,
) -> Mapping[str, HorizonValue]:
    """Merge optional ``horizons`` and ``knowledge_time`` write arguments."""
    if horizons is None and knowledge_time is None:
        return MappingProxyType({})
    merged: dict[str, HorizonInput] = {}
    if horizons is not None:
        if not isinstance(horizons, Mapping):
            raise TemporalVersionError("horizons must be a mapping or None")
        merged.update(horizons)
    if knowledge_time is not None:
        if KNOWLEDGE_TIME_AXIS in merged:
            raise TemporalVersionError(
                "provide either knowledge_time or horizons['knowledge_time'], not both"
            )
        merged[KNOWLEDGE_TIME_AXIS] = knowledge_time
    return normalize_horizons(merged)


def serialize_horizons_header(horizons: Mapping[str, HorizonValue]) -> dict[str, list[object]]:
    """Serialize non-empty version horizons for a ``GTV1`` envelope header."""
    return {
        axis: serialize_horizon_value(horizons[axis])
        for axis in sorted(horizons)
    }


def deserialize_horizons_header(raw: object) -> Mapping[str, HorizonValue]:
    """Deserialize and validate ``horizons`` from a ``GTV1`` envelope header."""
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise TemporalVersionError("envelope horizons header must be an object")
    if len(raw) > MAX_HORIZONS_PER_VERSION:
        raise TemporalVersionError("envelope horizons header exceeds maximum axis count")
    decoded: dict[str, HorizonValue] = {}
    for axis, entry in raw.items():
        key = normalize_horizon_name(axis)
        decoded[key] = deserialize_horizon_value(entry)
    return MappingProxyType(dict(sorted(decoded.items())))


@dataclass(frozen=True)
class HorizonBound:
    """Kind-strict scalar bound or window on one named horizon axis."""

    min_value: HorizonValue | None = None
    max_value: HorizonValue | None = None
    include_min: bool = True
    include_max: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.include_min, bool) or not isinstance(self.include_max, bool):
            raise TemporalVersionError("horizon bound inclusivity flags must be bool")
        if self.min_value is None and self.max_value is None:
            raise TemporalVersionError("horizon bound requires min_value, max_value, or both")
        min_val = None if self.min_value is None else normalize_horizon_value(self.min_value)
        max_val = None if self.max_value is None else normalize_horizon_value(self.max_value)
        if min_val is not None and max_val is not None:
            cmp = _compare_same_kind(min_val, max_val)
            if cmp > 0 or (cmp == 0 and not (self.include_min and self.include_max)):
                raise TemporalVersionError("horizon bound range is empty or inverted")
        object.__setattr__(self, "min_value", min_val)
        object.__setattr__(self, "max_value", max_val)

    @classmethod
    def at_most(cls, value: HorizonInput, *, inclusive: bool = True) -> HorizonBound:
        """Return a bound requiring ``axis <= value`` (or ``<`` when non-inclusive)."""
        return cls(max_value=normalize_horizon_value(value), include_max=inclusive)

    @classmethod
    def at_least(cls, value: HorizonInput, *, inclusive: bool = True) -> HorizonBound:
        """Return a bound requiring ``axis >= value`` (or ``>`` when non-inclusive)."""
        return cls(min_value=normalize_horizon_value(value), include_min=inclusive)

    @classmethod
    def between(
        cls,
        min_value: HorizonInput,
        max_value: HorizonInput,
        *,
        include_min: bool = True,
        include_max: bool = True,
    ) -> HorizonBound:
        """Return a bounded window on one horizon axis."""
        return cls(
            min_value=normalize_horizon_value(min_value),
            max_value=normalize_horizon_value(max_value),
            include_min=include_min,
            include_max=include_max,
        )

    @property
    def kind(self) -> HorizonKind:
        sample = self.min_value if self.min_value is not None else self.max_value
        assert sample is not None
        return horizon_value_kind(sample)

    def matches(self, value: HorizonValue) -> bool:
        """Return whether ``value`` satisfies this bound under strict kind equality."""
        if horizon_value_kind(value) != self.kind:
            return False
        if self.min_value is not None:
            cmp = _compare_same_kind(value, self.min_value)
            if cmp < 0 or (cmp == 0 and not self.include_min):
                return False
        if self.max_value is not None:
            cmp = _compare_same_kind(value, self.max_value)
            if cmp > 0 or (cmp == 0 and not self.include_max):
                return False
        return True

    def scan_range(self) -> tuple[bytes, bytes, bool, bool]:
        """Return kind-scoped KV range scan parameters ``(start, end, inc_start, inc_end)``."""
        floor, ceil = horizon_kind_range(self.kind)
        if self.min_value is None:
            start_bytes, inc_start = floor, True
        else:
            start_bytes, inc_start = encode_horizon_value(self.min_value), self.include_min
        if self.max_value is None:
            end_bytes, inc_end = ceil, False
        else:
            end_bytes, inc_end = encode_horizon_value(self.max_value), self.include_max
        return start_bytes, end_bytes, inc_start, inc_end

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {}
        if self.min_value is not None:
            payload["min"] = serialize_horizon_value(self.min_value)
            payload["include_min"] = self.include_min
        if self.max_value is not None:
            payload["max"] = serialize_horizon_value(self.max_value)
            payload["include_max"] = self.include_max
        return payload

    @classmethod
    def from_dict(cls, value: object) -> HorizonBound:
        if not isinstance(value, Mapping):
            raise TemporalVersionError("horizon bound must be an object")
        allowed = {"min", "max", "include_min", "include_max"}
        if set(value) - allowed:
            raise TemporalVersionError("horizon bound contains unsupported fields")
        min_val = None if "min" not in value else deserialize_horizon_value(value["min"])
        max_val = None if "max" not in value else deserialize_horizon_value(value["max"])
        include_min = value.get("include_min", True)
        include_max = value.get("include_max", True)
        if not isinstance(include_min, bool) or not isinstance(include_max, bool):
            raise TemporalVersionError("horizon bound inclusivity flags must be bool")
        return cls(
            min_value=min_val,
            max_value=max_val,
            include_min=include_min,
            include_max=include_max,
        )


def _normalize_bounds_input(
    bounds: Mapping[str, HorizonBound | HorizonInput] | Iterable[tuple[str, HorizonBound | HorizonInput]],
) -> tuple[tuple[str, HorizonBound], ...]:
    items = bounds.items() if isinstance(bounds, Mapping) else bounds
    table: dict[str, HorizonBound] = {}
    for entry in items:
        if not isinstance(entry, tuple) or len(entry) != 2:
            raise TemporalVersionError("horizon bounds must be (axis, bound) pairs")
        axis_raw, bound_raw = entry
        axis = normalize_horizon_name(axis_raw)
        if axis in table:
            raise TemporalVersionError(f"duplicate horizon bound for axis {axis!r}")
        bound = bound_raw if isinstance(bound_raw, HorizonBound) else HorizonBound.at_most(bound_raw)
        table[axis] = bound
    return tuple(sorted(table.items()))


@dataclass(frozen=True)
class HorizonPolicy:
    """Pinned horizon bounds and optional winner-precedence axes."""

    bounds: tuple[tuple[str, HorizonBound], ...] = ()
    order_by: tuple[str, ...] = ()
    missing: HorizonMissingPolicy = "exclude"

    def __post_init__(self) -> None:
        normalized_bounds = _normalize_bounds_input(self.bounds)
        if isinstance(self.order_by, (str, bytes)) or not isinstance(self.order_by, Iterable):
            raise TemporalVersionError("order_by must be an iterable of horizon axis names")
        order_list: list[str] = []
        seen: set[str] = set()
        for raw_axis in self.order_by:
            axis = normalize_horizon_name(raw_axis)
            if axis in seen:
                raise TemporalVersionError(f"duplicate axis in order_by: {axis!r}")
            seen.add(axis)
            order_list.append(axis)
        if self.missing not in ("exclude", "include"):
            raise TemporalVersionError("horizon missing policy must be 'exclude' or 'include'")
        object.__setattr__(self, "bounds", normalized_bounds)
        object.__setattr__(self, "order_by", tuple(order_list))

    @classmethod
    def knowledge_horizon(
        cls,
        value: HorizonInput,
        *,
        inclusive: bool = True,
        missing: HorizonMissingPolicy = "exclude",
    ) -> HorizonPolicy:
        """Return the standard policy for an ordered ``knowledge_time`` horizon."""
        return cls(
            bounds=((KNOWLEDGE_TIME_AXIS, HorizonBound.at_most(value, inclusive=inclusive)),),
            order_by=(KNOWLEDGE_TIME_AXIS,),
            missing=missing,
        )

    @property
    def is_empty(self) -> bool:
        return not self.bounds and not self.order_by and self.missing == "exclude"

    @property
    def bounds_map(self) -> Mapping[str, HorizonBound]:
        return MappingProxyType(dict(self.bounds))

    def matches(self, horizons: Mapping[str, HorizonValue]) -> bool:
        """Return whether one version's horizon coordinates satisfy all bounds."""
        for axis, bound in self.bounds:
            if axis not in horizons:
                if self.missing == "exclude":
                    return False
                continue
            if not bound.matches(horizons[axis]):
                return False
        return True

    def winner_key(
        self,
        horizons: Mapping[str, HorizonValue],
        commit_id: int,
        commit_ordinal: int,
    ) -> tuple[object, ...]:
        """Return the deterministic winner-selection tuple for one version."""
        if not self.order_by:
            return (commit_id, commit_ordinal)
        axis_keys = tuple(
            (1, horizon_order_key(horizons[axis]))
            if axis in horizons
            else (0, ("", 0))
            for axis in self.order_by
        )
        return (*axis_keys, commit_id, commit_ordinal)

    def to_dict(self) -> dict[str, object]:
        return {
            "bounds": {axis: bound.to_dict() for axis, bound in self.bounds},
            "order_by": list(self.order_by),
            "missing": self.missing,
        }

    @classmethod
    def from_dict(cls, value: object) -> HorizonPolicy:
        if not isinstance(value, Mapping):
            raise TemporalVersionError("horizon policy must be an object")
        allowed = {"bounds", "order_by", "missing"}
        if set(value) - allowed:
            raise TemporalVersionError("horizon policy contains unsupported fields")
        raw_bounds = value.get("bounds", {})
        if not isinstance(raw_bounds, Mapping):
            raise TemporalVersionError("horizon policy bounds must be an object")
        bounds = tuple(
            (normalize_horizon_name(axis), HorizonBound.from_dict(bound))
            for axis, bound in sorted(raw_bounds.items(), key=lambda item: str(item[0]))
        )
        raw_order = value.get("order_by", [])
        if not isinstance(raw_order, (list, tuple)):
            raise TemporalVersionError("horizon policy order_by must be a list")
        missing = value.get("missing", "exclude")
        if missing not in ("exclude", "include"):
            raise TemporalVersionError("horizon missing policy must be 'exclude' or 'include'")
        return cls(
            bounds=bounds,
            order_by=tuple(raw_order),
            missing=cast(HorizonMissingPolicy, missing),
        )


EMPTY_HORIZON_POLICY = HorizonPolicy()


def resolve_horizon_policy(
    *,
    horizon_policy: HorizonPolicy | None = None,
    knowledge_horizon: HorizonInput | None = None,
) -> HorizonPolicy:
    """Resolve optional ``horizon_policy`` and ``knowledge_horizon`` query arguments."""
    if horizon_policy is None and knowledge_horizon is None:
        return EMPTY_HORIZON_POLICY
    if horizon_policy is not None and not isinstance(horizon_policy, HorizonPolicy):
        raise TemporalVersionError("horizon_policy must be a HorizonPolicy or None")
    if knowledge_horizon is None:
        assert horizon_policy is not None
        return horizon_policy
    kh_policy = HorizonPolicy.knowledge_horizon(knowledge_horizon)
    if horizon_policy is None or horizon_policy.is_empty:
        return kh_policy
    existing_axes = {axis for axis, _ in horizon_policy.bounds}
    if KNOWLEDGE_TIME_AXIS in existing_axes:
        raise TemporalVersionError(
            "provide either knowledge_horizon or horizon_policy bound for 'knowledge_time', not both"
        )
    merged_bounds = (*horizon_policy.bounds, *kh_policy.bounds)
    merged_order = (
        horizon_policy.order_by
        if KNOWLEDGE_TIME_AXIS in horizon_policy.order_by
        else (*horizon_policy.order_by, KNOWLEDGE_TIME_AXIS)
    )
    return HorizonPolicy(
        bounds=merged_bounds,
        order_by=merged_order,
        missing=horizon_policy.missing,
    )


def _bound_is_narrower_or_equal(outer: HorizonBound, inner: HorizonBound) -> bool:
    if outer.kind != inner.kind:
        return False
    if outer.min_value is not None:
        if inner.min_value is None:
            return False
        cmp_min = _compare_same_kind(inner.min_value, outer.min_value)
        if cmp_min < 0 or (cmp_min == 0 and inner.include_min and not outer.include_min):
            return False
    if outer.max_value is not None:
        if inner.max_value is None:
            return False
        cmp_max = _compare_same_kind(inner.max_value, outer.max_value)
        if cmp_max > 0 or (cmp_max == 0 and inner.include_max and not outer.include_max):
            return False
    return True


def _intersect_bounds(
    outer: HorizonBound,
    inner: HorizonBound,
    error_cls: type[Exception],
) -> HorizonBound:
    if outer.kind != inner.kind:
        raise error_cls("selection horizon bound kind conflicts with pinned view")
    if not _bound_is_narrower_or_equal(outer, inner):
        raise error_cls("selection horizon bound cannot widen pinned view horizon")
    return inner


def intersect_horizon_policies(
    outer: HorizonPolicy,
    inner: HorizonPolicy,
    *,
    error_cls: type[Exception] = ValueError,
) -> HorizonPolicy:
    """Intersect a nested horizon policy against an outer pinned view policy.

    Fails closed with ``error_cls`` if ``inner`` widens any bound, relaxes
    ``missing='exclude'`` to ``'include'``, or specifies a conflicting
    ``order_by`` precedence order.
    """
    if not isinstance(outer, HorizonPolicy) or not isinstance(inner, HorizonPolicy):
        raise TemporalVersionError("horizon policies must be HorizonPolicy values")
    if inner.is_empty:
        return outer
    if outer.is_empty:
        return inner
    if outer.missing == "exclude" and inner.missing == "include":
        raise error_cls("selection horizon missing='include' cannot widen view missing='exclude'")
    if outer.order_by and inner.order_by and outer.order_by != inner.order_by:
        raise error_cls("selection horizon order_by conflicts with pinned view order_by")
    outer_map = dict(outer.bounds)
    inner_map = dict(inner.bounds)
    merged: dict[str, HorizonBound] = {}
    for axis, outer_bound in outer_map.items():
        if axis in inner_map:
            merged[axis] = _intersect_bounds(outer_bound, inner_map[axis], error_cls)
        else:
            merged[axis] = outer_bound
    for axis, inner_bound in inner_map.items():
        if axis not in merged:
            merged[axis] = inner_bound
    effective_missing: HorizonMissingPolicy = (
        "exclude" if (outer.missing == "exclude" or inner.missing == "exclude") else "include"
    )
    effective_order = outer.order_by or inner.order_by
    return HorizonPolicy(
        bounds=tuple(sorted(merged.items())),
        order_by=effective_order,
        missing=effective_missing,
    )


__all__ = [
    "EMPTY_HORIZON_POLICY",
    "HorizonBound",
    "HorizonInput",
    "HorizonKind",
    "HorizonMissingPolicy",
    "HorizonPolicy",
    "HorizonValue",
    "KNOWLEDGE_TIME_AXIS",
    "MAX_HORIZONS_PER_VERSION",
    "MAX_HORIZON_NAME_BYTES",
    "MAX_HORIZON_STRING_BYTES",
    "deserialize_horizon_value",
    "deserialize_horizons_header",
    "encode_horizon_value",
    "horizon_kind_range",
    "horizon_order_key",
    "horizon_value_kind",
    "intersect_horizon_policies",
    "normalize_horizon_name",
    "normalize_horizon_value",
    "normalize_horizons",
    "resolve_horizon_policy",
    "resolve_horizons_input",
    "serialize_horizon_value",
    "serialize_horizons_header",
]
