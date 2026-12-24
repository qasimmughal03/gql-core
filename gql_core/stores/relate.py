"""Neo4j's Relate as a graph store: ``pip install "gql-core[relate]"``."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path as FilePath
from typing import Any

from gql_core.graph import Edge, Node, Path
from gql_core.stores.base import ID, GraphStore, StoreError, from_store, to_store

_BATCH = 5000
_COMMIT = 50_000  # rows per transaction: Relate refuses to commit more than 256 MB at once


class RelateStore(GraphStore):
    """A Relate database, in memory (``":memory:"``) or in a directory.

    Relate speaks openCypher, so queries run unchanged, writes included.
    """

    name = "Relate"

    def __init__(self, path: str | FilePath = ":memory:", *, timeout: float | None = None) -> None:
        super().__init__()
        try:
            import relate
        except ImportError as exc:
            raise ImportError('RelateStore needs Relate: pip install "gql-core[relate]"') from exc
        self._relate = relate
        self._db = relate.Database(str(path))
        if timeout is not None:
            self._db.set_statement_timeout(timeout)

    def _execute(self, source: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        try:
            result = self._db.execute(source, params) if params else self._db.execute(source)
        except self._relate.RelateError as exc:
            raise StoreError(f"Relate: {exc}") from exc
        return result.data

    def _run(self, source: str, params: dict[str, Any], writes: bool) -> list[dict[str, Any]]:
        params = {k: to_store(v, f"parameter ${k}") for k, v in params.items()}
        return [{k: self._value(v) for k, v in row.items()} for row in self._execute(source, params)]

    def _value(self, v: Any) -> Any:
        r = self._relate
        if isinstance(v, r.Node):
            props = {k: self._value(x) for k, x in dict(v.properties).items()}
            labels = tuple(v.labels)
            return Node(props.pop(ID, v.element_id), labels[0] if labels else "", props, labels)
        if isinstance(v, r.Relationship):
            props = {k: self._value(x) for k, x in dict(v.properties).items()}
            return Edge(props.pop(ID, v.element_id), v.type, None, None, props)
        if isinstance(v, r.Path):
            return Path(tuple(map(self._value, v.nodes)), tuple(map(self._value, v.relationships)))
        if isinstance(v, (list, tuple)):
            return [self._value(x) for x in v]
        if isinstance(v, dict):
            return {k: self._value(x) for k, x in v.items()}
        return from_store(v)

    def _add(self, nodes: list[Node], edges: list[Edge], labels: dict[str, str]) -> None:
        by_labels: dict[tuple[str, ...], list[dict]] = defaultdict(list)
        for n in nodes:
            by_labels[tuple(n.labels or (n.label,))].append(
                {ID: str(n.id), **{k: to_store(v, f"node {n.id!r}.{k}") for k, v in n.props.items() if v is not None}})
        by_type: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        for e in edges:
            src, dst = str(e.src), str(e.dst)
            props = {k: to_store(v, f"relationship {e.id!r}.{k}") for k, v in e.props.items() if v is not None}
            by_type[(e.label, labels[src], labels[dst])].append({"s": src, "d": dst, "p": {ID: str(e.id), **props}})
        for first in {ls[0] for ls in by_labels}:
            self._execute(f"CREATE CONSTRAINT IF NOT EXISTS FOR (n:`{first}`) REQUIRE n.`{ID}` IS UNIQUE")
        writes = [(f"UNWIND $rows AS r CREATE (n{''.join(f':`{x}`' for x in ls)}) SET n = r", rows)
                  for ls, rows in by_labels.items()]
        writes += [(f"UNWIND $rows AS r MATCH (x:`{a}` {{`{ID}`: r.s}}) MATCH (y:`{b}` {{`{ID}`: r.d}}) "
                    f"CREATE (x)-[e:`{typ}`]->(y) SET e = r.p", rows) for (typ, a, b), rows in by_type.items()]
        total, pending, stored = len(nodes) + len(edges), 0, 0
        self._db.begin_transaction()
        try:
            for source, rows in writes:
                for i in range(0, len(rows), _BATCH):
                    batch = rows[i:i + _BATCH]
                    self._execute(source, {"rows": batch})
                    pending += len(batch)
                    if pending >= _COMMIT and stored + pending < total:
                        self._commit()
                        stored, pending = stored + pending, 0
                        self._db.begin_transaction()
            self._commit()
        except BaseException as exc:
            if self._db.transaction_active:
                self._db.rollback_transaction()
            if stored and isinstance(exc, Exception):
                raise StoreError(f"{exc} ({stored:,} of {total:,} nodes and relationships were already stored)") from exc
            raise

    def _commit(self) -> None:
        try:
            self._db.commit_transaction()
        except self._relate.RelateError as exc:
            raise StoreError(f"Relate: {exc}") from exc

    def _labels(self) -> list[str]:
        return [r["l"] for r in self._execute("MATCH (n) UNWIND labels(n) AS l RETURN DISTINCT l ORDER BY l")]

    def _labels_of(self, ids: Iterable[str]) -> dict[str, str]:
        ids = list(ids)
        if not ids or not self._db.node_count():
            return {}
        out: dict[str, str] = {}
        for label in self.cached("labels", self._labels):
            for i in range(0, len(ids), _BATCH):
                for r in self._execute(f"UNWIND $ids AS i MATCH (n:`{label}` {{`{ID}`: i}}) RETURN i, labels(n)[0] AS l",
                                       {"ids": ids[i:i + _BATCH]}):
                    out[r["i"]] = r["l"]
        return out

    def triples(self) -> set[tuple[str, str, str]]:
        return self.cached("triples", lambda: {(r["t"], r["a"], r["b"]) for r in self._execute(
            "MATCH (x)-[r]->(y) UNWIND labels(x) AS a UNWIND labels(y) AS b RETURN DISTINCT type(r) AS t, a, b")})

    def node_properties(self) -> dict[str, list[str]]:
        def build() -> dict[str, list[str]]:
            out: dict[str, list[str]] = {x: [] for x in self._labels()}
            for r in self._execute("MATCH (n) UNWIND labels(n) AS l UNWIND keys(n) AS k RETURN DISTINCT l, k ORDER BY k"):
                if r["k"] != ID:
                    out[r["l"]].append(r["k"])
            return out
        return self.cached("node_properties", build)

    def relationship_properties(self) -> dict[str, list[str]]:
        def build() -> dict[str, list[str]]:
            out: dict[str, list[str]] = {t: [] for t, _, _ in self.triples()}
            for r in self._execute("MATCH ()-[e]->() UNWIND keys(e) AS k RETURN DISTINCT type(e) AS t, k ORDER BY k"):
                if r["k"] != ID:
                    out[r["t"]].append(r["k"])
            return out
        return self.cached("relationship_properties", build)

    def string_values(self, label: str, prop: str, limit: int | None = None) -> list[str]:
        rows = self._execute(f"MATCH (n:`{label}`) WHERE n.`{prop}` IS NOT NULL RETURN DISTINCT n.`{prop}` AS v"
                             + (f" LIMIT {int(limit)}" if limit else ""))
        return [r["v"] for r in rows if isinstance(r["v"], str)]

    def close(self) -> None:
        self._db.close()
