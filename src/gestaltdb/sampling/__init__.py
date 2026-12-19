"""Sampling APIs for GestaltDB.

This package preserves the original typed traversal configuration objects while
adding array-native sampler snapshot and engine primitives.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Iterator, Literal, Mapping, Sequence, Union, cast

HopDirection = Literal["out", "in", "any"]
"""One directed sampling orientation."""


@dataclass(frozen=True)
class SamplingHop:
    """Configuration for one typed sampling hop."""

    edge_type: str
    direction: HopDirection = "out"
    sample_size: int = 10

    def __post_init__(self) -> None:
        if self.direction not in {"out", "in", "any"}:
            raise ValueError("direction must be 'out', 'in', or 'any'")
        if self.sample_size < 1:
            raise ValueError("sample_size must be at least 1")

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "SamplingHop":
        direction = str(data.get("direction", "out"))
        if direction not in {"out", "in", "any"}:
            raise ValueError("direction must be 'out', 'in', or 'any'")
        sample_size = data.get("sample_size", 10)
        if isinstance(sample_size, bool) or not isinstance(sample_size, int):
            raise ValueError("sample_size must be an integer")
        return cls(
            edge_type=str(data["edge_type"]),
            direction=cast(HopDirection, direction),
            sample_size=sample_size,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "edge_type": self.edge_type,
            "direction": self.direction,
            "sample_size": self.sample_size,
        }


@dataclass(frozen=True)
class SamplingPattern:
    """Ordered typed sampling pattern."""

    hops: Sequence[Union[SamplingHop, Mapping[str, object]]]

    def __post_init__(self) -> None:
        object.__setattr__(self, "hops", tuple(as_sampling_hop(hop) for hop in self.hops))

    def __iter__(self) -> Iterator[SamplingHop]:
        return (as_sampling_hop(hop) for hop in self.hops)

    def __len__(self) -> int:
        return len(self.hops)

    @classmethod
    def from_dicts(cls, hops: Iterable[Mapping[str, object]]) -> "SamplingPattern":
        return cls(list(hops))

    def to_dicts(self) -> list[dict[str, object]]:
        return [as_sampling_hop(hop).to_dict() for hop in self.hops]


def as_sampling_hop(hop: Union[SamplingHop, Mapping[str, object]]) -> SamplingHop:
    """Normalize a hop configuration to ``SamplingHop``."""
    if isinstance(hop, SamplingHop):
        return hop
    return SamplingHop.from_dict(hop)


def as_sampling_pattern(
    pattern: Union[SamplingPattern, Iterable[Union[SamplingHop, Mapping[str, object]]]],
) -> SamplingPattern:
    """Normalize a sampling pattern to ``SamplingPattern``."""
    if isinstance(pattern, SamplingPattern):
        return pattern
    return SamplingPattern(list(pattern))


from .batch import PaddedTopology, SampledSubgraphBatch  # noqa: E402
from .engine import ExternalNeighborSamplingSpec, LayeredSampleBatch, NeighborSamplingSpec, RandomWalkBatch, SampledNeighbors, SamplerEngine, split_seed  # noqa: E402
from .hierarchy import RelationHierarchy  # noqa: E402
from .importance import IMPORTANCE_POLICIES, derive_edge_weights  # noqa: E402
from .feeder import AsyncBatchFeeder  # noqa: E402
from .negatives import HardNegativeConfig  # noqa: E402
from .snapshot import SamplerSnapshot  # noqa: E402
from .contexts import ContextPairBatch, iter_context_pairs  # noqa: E402
from .context_negatives import ContextNegativeSampler  # noqa: E402
from .walk_policy import WalkPolicy  # noqa: E402
from .walk_schema import WalkSchema, WalkTransition  # noqa: E402
from .walk_time import TemporalWalkBatch, TemporalWalkPolicy  # noqa: E402


__all__ = [
    "TemporalWalkBatch",
    "TemporalWalkPolicy",
    "WalkSchema",
    "WalkTransition",
    "WalkPolicy",
    "ContextNegativeSampler",
    "ContextPairBatch",
    "iter_context_pairs",
    "HardNegativeConfig",
    "IMPORTANCE_POLICIES",
    "AsyncBatchFeeder",
    "ExternalNeighborSamplingSpec",
    "LayeredSampleBatch",
    "NeighborSamplingSpec",
    "RandomWalkBatch",
    "RelationHierarchy",
    "SampledNeighbors",
    "SampledSubgraphBatch",
    "PaddedTopology",
    "SamplerEngine",
    "SamplerSnapshot",
    "SamplingHop",
    "SamplingPattern",
    "as_sampling_hop",
    "as_sampling_pattern",
    "derive_edge_weights",
    "split_seed",
]
