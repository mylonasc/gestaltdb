"""Read-only inspection of the stored current graph, without Cypher."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from html import escape
from itertools import chain, islice
from typing import TYPE_CHECKING

from ._graph.edge_records import get_edge
from ._graph.entities import GraphEntityDictSerializer, Node
from ._graph.index_maintenance import load_stale_indexes
from ._graph.node_records import get_node
from .indexes import STALE_KEY
from .kvstores import _index_prefix

if TYPE_CHECKING:
    from pandas import DataFrame

    from .kvstores import KVStore


TypeCounts = dict[str | None, int]
_TypeTriple = tuple[str | None, str | None, str | None]
_SCHEMA_COLUMNS = ("source_type", "relation_type", "target_type", "count")


def _html_table(columns: Iterable[str], rows: Iterable[Iterable[object]]) -> str:
    def cells(row: Iterable[object], tag: str) -> str:
        return "<tr>" + "".join(
            f"<{tag}>{escape('—' if value is None else str(value))}</{tag}>" for value in row
        ) + "</tr>"

    preview = list(islice(rows, 26))
    body = "".join(cells(row, "td") for row in preview[:25])
    note = "<p>Showing first 25 rows.</p>" if len(preview) > 25 else ""
    return f"<table><thead>{cells(columns, 'th')}</thead><tbody>{body}</tbody></table>{note}"


@dataclass(frozen=True)
class GraphSummary:
    """Exact current-graph totals and optional label/type distributions."""

    node_count: int
    edge_count: int
    density: float
    node_label_counts: dict[str, int] | None = None
    node_type_counts: TypeCounts | None = None
    relation_type_counts: TypeCounts | None = None

    def _repr_html_(self) -> str:
        html = _html_table(("Nodes", "Edges", "Density"), [(self.node_count, self.edge_count, self.density)])
        for title, counts in (
            ("Node labels", self.node_label_counts),
            ("Node types", self.node_type_counts),
            ("Relationship types", self.relation_type_counts),
        ):
            if counts is not None:
                html += _html_table((title, "Count"), counts.items())
        return html


@dataclass(frozen=True)
class SchemaRow:
    """Count of directed edge records sharing the same endpoint and relation types."""

    source_type: str | None
    relation_type: str | None
    target_type: str | None
    count: int


@dataclass(frozen=True)
class GraphSchema:
    """Observed directed type patterns, not declared constraints or an ontology."""

    rows: tuple[SchemaRow, ...]

    def __iter__(self) -> Iterator[SchemaRow]:
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)

    def _values(self) -> Iterator[tuple[str | None, str | None, str | None, int]]:
        for row in self.rows:
            yield row.source_type, row.relation_type, row.target_type, row.count

    def _repr_html_(self) -> str:
        return _html_table(_SCHEMA_COLUMNS, self._values())

    def to_pandas(self) -> DataFrame:
        """Convert the full schema to a DataFrame (requires optional pandas)."""
        try:
            import pandas as pd
        except ImportError as exc:
            raise ImportError("GraphSchema.to_pandas() requires pandas; install it with `pip install pandas`") from exc
        return pd.DataFrame.from_records(self._values(), columns=list(_SCHEMA_COLUMNS))


def _semantic_type(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _type_order(value: str | None) -> tuple[bool, str]:
    return value is None, value or ""


def _sorted_type_counts(counts: Counter[str | None]) -> TypeCounts:
    return {value: counts[value] for value in sorted(counts, key=_type_order)}


def _indexed_ids(store: KVStore, family: str, value: str) -> Iterator[bytes] | None:
    """Return selective candidates only when the built-in index can be used."""
    if family in load_stale_indexes(store, STALE_KEY):
        return None
    part = value.encode("utf-8")
    try:
        _index_prefix(family, [part])  # A filter need not fit in a portable index key.
    except ValueError:
        return None
    try:
        ids = store.iter_index_prefix(family, [part])
        first = next(ids, None)  # Custom stores can signal unsupported on first iteration.
    except NotImplementedError:
        return None
    return iter(()) if first is None else chain((first,), ids)


@dataclass(frozen=True)
class _NodeSelection:
    label: str | None
    kind: str | None
    type_property: str

    def matches(self, node: Node) -> bool:
        return ((self.label is None or self.label in node.labels)
                and (self.kind is None or self.node_type(node) == self.kind))

    def node_type(self, node: Node) -> str | None:
        return _semantic_type(node.properties.get(self.type_property))

    @property
    def filtered(self) -> bool:
        return self.label is not None or self.kind is not None


@dataclass(frozen=True)
class _Inspection:
    store: KVStore
    codec: GraphEntityDictSerializer

    def nodes(self, selection: _NodeSelection) -> Iterator[Node]:
        ids = None if selection.label is None else _indexed_ids(self.store, "node_label", selection.label)
        for key in self.store.get_node_keys_generator() if ids is None else ids:
            node = get_node(self.store, self.codec, key)
            if node is not None and selection.matches(node):
                yield node

    def edges(
        self, selection: _NodeSelection, relation_type: str | None, relation_type_property: str,
        *, endpoints: bool = False,
    ) -> Iterator[_TypeTriple]:
        ids = self.relation_ids(relation_type, relation_type_property)

        @lru_cache(maxsize=8192)
        def endpoint(value: str | Node | None) -> tuple[bool, str | None]:
            if value is None:
                return not selection.filtered, None
            key = value.get_id_bytes if isinstance(value, Node) else value.encode("utf-8")
            node = get_node(self.store, self.codec, key)
            if node is None:
                return not selection.filtered, None
            return selection.matches(node), selection.node_type(node) if endpoints else None

        # Endpoint hydration is needed for schema or node filters, not for plain edge counts.
        for key in self.store.get_edge_keys_generator() if ids is None else ids:
            edge = get_edge(self.store, self.codec, key)
            if edge is None:
                continue
            kind = _semantic_type(edge.properties.get(relation_type_property))
            if relation_type is not None and kind != relation_type:
                continue
            if endpoints or selection.filtered:
                source_ok, source = endpoint(edge.source)
                if not source_ok:
                    continue
                target_ok, target = endpoint(edge.target)
                if not target_ok:
                    continue
                yield source, kind, target
            else:
                yield None, kind, None

    def relation_ids(self, relation_type: str | None, type_property: str) -> Iterator[bytes] | None:
        if relation_type is not None and type_property == "type":
            return _indexed_ids(self.store, "edge_type", relation_type)
        return None


class GraphInspectionMixin:
    """GraphDB's read-only introspection methods."""

    if TYPE_CHECKING:
        @property
        def store(self) -> KVStore: ...

        entity_serializer: GraphEntityDictSerializer

    @contextmanager
    def _inspection(self) -> Iterator[_Inspection]:
        if getattr(self.store, "supports_read_snapshots", False):
            with self.store.read_snapshot() as snapshot:
                yield _Inspection(snapshot, self.entity_serializer)
        else:
            yield _Inspection(self.store, self.entity_serializer)

    def summary(
        self, *, details: bool = True, node_label: str | None = None, node_type: str | None = None,
        relation_type: str | None = None, node_type_property: str = "kind", relation_type_property: str = "type",
    ) -> GraphSummary:
        """Return totals, density, and optional distributions for the current graph."""
        selection = _NodeSelection(node_label, node_type, node_type_property)
        with self._inspection() as graph:
            if not details and not selection.filtered and relation_type is None:
                n = sum(1 for _ in graph.store.get_node_keys_generator())
                m = sum(1 for _ in graph.store.get_edge_keys_generator())
                return GraphSummary(n, m, m / (n * n) if n else 0.0)
            n = m = 0
            labels: Counter[str] = Counter()
            types: Counter[str | None] = Counter()
            relations: Counter[str | None] = Counter()
            for node in graph.nodes(selection):
                n += 1
                if details:
                    labels.update(node.labels)
                    types[selection.node_type(node)] += 1
            for _, kind, _ in graph.edges(selection, relation_type, relation_type_property):
                m += 1
                if details:
                    relations[kind] += 1
        density = m / (n * n) if n else 0.0
        if not details:
            return GraphSummary(n, m, density)
        return GraphSummary(n, m, density, dict(sorted(labels.items())),
                            _sorted_type_counts(types), _sorted_type_counts(relations))

    def node_labels(
        self, *, node_label: str | None = None, node_type: str | None = None, node_type_property: str = "kind",
    ) -> list[str]:
        """List distinct native labels in sorted order."""
        return list(self.node_label_counts(node_label=node_label, node_type=node_type, node_type_property=node_type_property))

    def node_types(
        self, *, node_label: str | None = None, node_type: str | None = None, node_type_property: str = "kind",
    ) -> list[str]:
        """List distinct semantic node types, omitting missing types."""
        counts = self.node_type_counts(node_label=node_label, node_type=node_type, node_type_property=node_type_property)
        return [value for value in counts if value is not None]

    def relation_types(
        self, *, relation_type: str | None = None, relation_type_property: str = "type",
        node_label: str | None = None, node_type: str | None = None, node_type_property: str = "kind",
    ) -> list[str]:
        """List distinct relationship types, omitting missing types."""
        counts = self.relation_type_counts(relation_type=relation_type, relation_type_property=relation_type_property,
                                           node_label=node_label, node_type=node_type, node_type_property=node_type_property)
        return [value for value in counts if value is not None]

    def node_label_counts(
        self, *, node_label: str | None = None, node_type: str | None = None, node_type_property: str = "kind",
    ) -> dict[str, int]:
        """Count each selected node once per native label."""
        selection = _NodeSelection(node_label, node_type, node_type_property)
        with self._inspection() as graph:
            counts = Counter(label for node in graph.nodes(selection) for label in node.labels)
        return dict(sorted(counts.items()))

    def node_type_counts(
        self, *, node_label: str | None = None, node_type: str | None = None, node_type_property: str = "kind",
    ) -> TypeCounts:
        """Count selected nodes by semantic type, using None for missing types."""
        selection = _NodeSelection(node_label, node_type, node_type_property)
        with self._inspection() as graph:
            counts = Counter(selection.node_type(node) for node in graph.nodes(selection))
        return _sorted_type_counts(counts)

    def relation_type_counts(
        self, *, relation_type: str | None = None, relation_type_property: str = "type",
        node_label: str | None = None, node_type: str | None = None, node_type_property: str = "kind",
    ) -> TypeCounts:
        """Count selected edges by relationship type, using None for missing types."""
        selection = _NodeSelection(node_label, node_type, node_type_property)
        with self._inspection() as graph:
            if not selection.filtered and relation_type is not None:
                ids = graph.relation_ids(relation_type, relation_type_property)
                if ids is not None:
                    count = sum(1 for _ in ids)
                    return {relation_type: count} if count else {}
            counts = Counter(kind for _, kind, _ in graph.edges(selection, relation_type, relation_type_property))
        return _sorted_type_counts(counts)

    def schema(
        self, *, node_label: str | None = None, node_type: str | None = None, relation_type: str | None = None,
        node_type_property: str = "kind", relation_type_property: str = "type",
    ) -> GraphSchema:
        """Count observed directed (source type, relationship type, target type) patterns."""
        selection = _NodeSelection(node_label, node_type, node_type_property)
        with self._inspection() as graph:
            counts = Counter(graph.edges(selection, relation_type, relation_type_property, endpoints=True))
        ordered = sorted(counts, key=lambda row: tuple(map(_type_order, row)))
        return GraphSchema(tuple(SchemaRow(*triple, counts[triple]) for triple in ordered))
