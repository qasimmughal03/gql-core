"""The interface GQL-Core needs from a graph store that keeps its data outside Python."""

from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from typing import Any

from gql_core.graph import Edge, Node, PropertyGraph

ID = "_gql_id"  # the stored property that holds Node.id and Edge.id


class StoreError(RuntimeError):
    """A graph store could not load the data or run the query."""


class UnsupportedByStore(StoreError):
    """The query is valid, but this store cannot be trusted to answer it correctly."""


def value_kind(value: Any) -> str | None:
    """'string', 'number', 'boolean', 'date' or 'list'; None for null or anything else."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, dt.datetime):
        return None
    if isinstance(value, dt.date) or getattr(value, "_kind", None) == "date":
        return "date"
    if isinstance(value, str) and not hasattr(value, "_kind"):
        return "string"
    if isinstance(value, (list, tuple)):
        return "list"
    return None


def to_store(value: Any, where: str) -> Any:
    """A property value in the form the stores accept; dates become ``datetime.date``."""
    kind = value_kind(value)
    if value is None or kind in ("boolean", "number", "string"):
        return value
    if kind == "date":
        if isinstance(value, dt.date):
            return value
        try:
            return dt.date.fromisoformat(str(value))
        except ValueError as exc:
            raise StoreError(f"{where}: the date {str(value)!r} is outside years 1-9999") from exc
    if kind == "list":
        return [to_store(v, where) for v in value]
    raise StoreError(f"{where}: values of type {type(value).__name__} cannot be stored")


def from_store(value: Any) -> Any:
    """Dates come back as GQL-Core's own date value (an ISO string with .year, .month, .day)."""
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        from gql_core.query.cypher_temporal import CypherTemporalValue, _date_to_props, _format_date
        y, m, d = value.year, value.month, value.day
        return CypherTemporalValue(_format_date(y, m, d), _date_to_props(y, m, d), kind="date")
    return value


class GraphStore(ABC):
    """A graph that lives in another engine, on disk or in memory.

    ``gql_core.run(query, store)`` and ``gql_core.ask(store, question)`` work as they do for a
    :class:`~gql_core.graph.PropertyGraph`. Typed plans and :class:`InferenceEngine` still need a
    ``PropertyGraph``.
    """

    name: str = "store"

    def __init__(self) -> None:
        self.version = 0  # raised on every write, so cached schema facts can be dropped
        self._cache: dict[str, tuple[int, Any]] = {}

    # ── queries ──────────────────────────────────────────────────────────────────────

    def query(self, source: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Parse and check an openCypher query, then run it on the store."""
        from gql_core.query.parser import parse
        from gql_core.query.semantic import validate_query

        ast = parse(source)
        validate_query(ast)
        writes = _writes(ast)
        try:
            return self._run(source, dict(params or {}), writes)
        finally:
            if writes:
                self.version += 1

    @abstractmethod
    def _run(self, source: str, params: dict[str, Any], writes: bool) -> list[dict[str, Any]]: ...

    # ── loading ──────────────────────────────────────────────────────────────────────

    def load(self, graph: PropertyGraph) -> None:
        """Copy every node and relationship of an in-memory graph into the store."""
        self.add(graph._nodes.values(), graph._edges.values())

    def add(self, nodes: Iterable[Node] = (), edges: Iterable[Edge] = ()) -> None:
        """Add nodes and relationships. Ids are stored as strings and must be new; both ends of a
        relationship must be in this call or already stored. Checked before anything is written."""
        nodes, edges = list(nodes), list(edges)
        labels: dict[str, str] = {}
        for n in nodes:
            nid = str(n.id)
            if nid in labels:
                raise StoreError(f"node id {nid!r} appears twice")
            if ID in n.props:
                raise StoreError(f"node {nid!r}: the property name {ID!r} is reserved")
            labels[nid] = (n.labels or (n.label,))[0]
        seen: set[str] = set()
        for e in edges:
            if str(e.id) in seen:
                raise StoreError(f"relationship id {e.id!r} appears twice")
            if ID in e.props:
                raise StoreError(f"relationship {e.id!r}: the property name {ID!r} is reserved")
            seen.add(str(e.id))
        for name in {x for n in nodes for x in (*(n.labels or (n.label,)), *n.props)} | {
                x for e in edges for x in (e.label, *e.props)}:
            if not name or "`" in name:
                raise StoreError(f"{name!r} cannot be used as a label, type or property name")
        clash = self._labels_of(labels)
        if clash:
            raise StoreError(f"node id {next(iter(clash))!r} is already stored")
        ends = {str(x) for e in edges for x in (e.src, e.dst)} - labels.keys()
        labels.update(self._labels_of(ends))
        for e in edges:
            for end in (e.src, e.dst):
                if str(end) not in labels:
                    raise StoreError(f"relationship {e.id!r}: node {end!r} does not exist")
        try:
            self._add(nodes, edges, labels)
        finally:
            self.version += 1

    @abstractmethod
    def _add(self, nodes: list[Node], edges: list[Edge], labels: dict[str, str]) -> None: ...

    @abstractmethod
    def _labels_of(self, ids: Iterable[str]) -> dict[str, str]:
        """The label of each id that is stored."""

    # ── schema, as the natural-language layer uses it ────────────────────────────────

    def cached(self, key: str, build: Any) -> Any:
        hit = self._cache.get(key)
        if hit is None or hit[0] != self.version:
            hit = (self.version, build())
            self._cache[key] = hit
        return hit[1]

    @abstractmethod
    def triples(self) -> set[tuple[str, str, str]]:
        """Every (relationship type, source label, target label) that occurs."""

    @abstractmethod
    def node_properties(self) -> dict[str, list[str]]: ...

    @abstractmethod
    def relationship_properties(self) -> dict[str, list[str]]: ...

    @abstractmethod
    def string_values(self, label: str, prop: str, limit: int | None = None) -> list[str]:
        """Distinct string values of a node property, at most ``limit``; [] if it holds none."""

    # ── lifecycle ────────────────────────────────────────────────────────────────────

    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self):
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        if name in ("_nodes", "_edges", "_by_label", "_edge_by_label", "get_node", "nodes_by_label"):
            raise AttributeError(f"this operation reads nodes in Python and needs a PropertyGraph; a "
                                 f"{type(self).__name__} supports run() and ask()")
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")


def _writes(query: Any) -> bool:
    from gql_core.query.ast import (CallClause, CallSubquery, CreateClause, DeleteClause, MergeClause,
                                    RemoveClause, SetClause)
    for c in query.clauses:
        if isinstance(c, (CreateClause, DeleteClause, MergeClause, RemoveClause, SetClause, CallClause)):
            return True
        if isinstance(c, CallSubquery) and _writes(c.query):
            return True
    return any(_writes(q) for _, q in query.unions)
