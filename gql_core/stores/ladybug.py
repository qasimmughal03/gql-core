"""LadybugDB (the Kùzu fork) as a graph store: ``pip install "gql-core[ladybug]"``."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path as FilePath
from typing import Any

from gql_core.graph import Edge, Node, Path
from gql_core.stores.base import ID, GraphStore, StoreError, UnsupportedByStore, from_store, to_store, value_kind
from gql_core.stores.ladybug_dialect import Facts, Translation, translate

_KINDS = {"INT64": "number", "DOUBLE": "number", "STRING": "string", "BOOL": "boolean", "DATE": "date"}


def _column_type(values: Iterable[Any], where: str) -> str | None:
    """The LadybugDB type that holds every value exactly; None if all are null."""
    found: set[str] = set()
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            found.add("BOOL")
        elif isinstance(v, int):
            if not -(2**63) <= v < 2**63:
                raise StoreError(f"{where}: {v} does not fit in 64 bits")
            found.add("INT64")
        elif isinstance(v, float):
            found.add("DOUBLE")
        elif isinstance(v, str):
            found.add("STRING")
        elif isinstance(v, dt.date):
            found.add("DATE")
        elif isinstance(v, list):
            found.add((_column_type(v, where) or "STRING") + "[]" if v else "[]")
    if len(found) > 1:
        found.discard("[]")
    if found == {"[]"}:
        return "STRING[]"
    if found == {"INT64", "DOUBLE"}:
        return "DOUBLE"
    if found == {"INT64[]", "DOUBLE[]"}:
        return "DOUBLE[]"
    if len(found) > 1:
        raise StoreError(f"{where} holds values of different types ({', '.join(sorted(found))}); "
                         "LadybugDB stores one type per property")
    return found.pop() if found else None


class LadybugStore(GraphStore):
    """A LadybugDB database, in memory (``":memory:"``) or in a file.

    Queries are translated by :mod:`gql_core.stores.ladybug_dialect`; one that cannot be
    translated faithfully raises :class:`UnsupportedByStore`. :meth:`query` is read-only: add data
    with :meth:`load` and :meth:`add`. A node has exactly one label, and a property one type per
    label.
    """

    name = "LadybugDB"

    def __init__(self, path: str | FilePath = ":memory:", *, timeout: float | None = None,
                 buffer_mb: int | None = None) -> None:
        super().__init__()
        try:
            import ladybug
            import pyarrow
        except ImportError as exc:
            raise ImportError('LadybugStore needs LadybugDB: pip install "gql-core[ladybug]"') from exc
        self._pa = pyarrow
        try:
            self._db = ladybug.Database(str(path), **({"buffer_pool_size": buffer_mb * 2**20} if buffer_mb else {}))
        except RuntimeError as exc:
            if "DLL load failed" in str(exc):
                raise ImportError(
                    "LadybugDB's native library did not load. Its Windows wheel needs the OpenSSL 3 DLLs "
                    "(libcrypto-3-x64.dll, libssl-3-x64.dll) and does not include them. Call "
                    "os.add_dll_directory() with a folder that has them before creating the store."
                ) from exc
            raise StoreError(f"LadybugDB: {exc}") from exc
        self._conn = ladybug.Connection(self._db)
        if timeout is not None:
            self._conn.set_query_timeout(int(timeout * 1000))
        # Unbounded paths otherwise stop at 30 hops without an error.
        self._execute("CALL var_length_extend_max_depth=4294967295")

    def _execute(self, source: str, params: dict[str, Any] | None = None) -> Any:
        try:
            result = self._conn.execute(source, params) if params else self._conn.execute(source)
        except RuntimeError as exc:
            hint = " (give the variable-length path an upper bound)" if "TRAIL" in source and "Buffer manager" in str(exc) else ""
            raise StoreError(f"LadybugDB: {exc}{hint}") from exc
        return result[-1] if isinstance(result, list) else result

    def _rows(self, source: str, params: dict[str, Any] | None = None) -> list[list[Any]]:
        return self._execute(source, params).get_all()

    # ── queries ──────────────────────────────────────────────────────────────────────

    def translate(self, source: str, params: dict[str, Any] | None = None) -> Translation:
        """The query LadybugDB is given, the result's column names, and what was changed."""
        kinds = {k: value_kind(v) for k, v in (params or {}).items()}
        facts = Facts(self._property_types, self._relationship_count, self._has_self_loop)
        return translate(source, facts, {k: v for k, v in kinds.items() if v})

    def _run(self, source: str, params: dict[str, Any], writes: bool) -> list[dict[str, Any]]:
        if writes:
            raise UnsupportedByStore("LadybugDB store: queries are read-only; add data with load() or add()")
        t = self.translate(source, params)
        result = self._execute(t.query, {k: to_store(v, f"parameter ${k}") for k, v in params.items()})
        columns = t.columns if t.columns is not None else result.get_column_names()
        return [dict(zip(columns, map(self._value, row))) for row in result.get_all()]

    def _value(self, v: Any) -> Any:
        if isinstance(v, Decimal):  # sums of integers
            return int(v) if v == v.to_integral_value() else float(v)
        if isinstance(v, list):
            return [self._value(x) for x in v]
        if isinstance(v, dict):
            if "_NODES" in v:
                return Path(tuple(map(self._value, v["_NODES"])), tuple(map(self._value, v["_RELS"])))
            if "_LABEL" in v:
                props = {k: self._value(x) for k, x in v.items()
                         if x is not None and k not in ("_ID", "_LABEL", "_SRC", "_DST")}
                key = props.pop(ID, None)
                if "_SRC" in v:
                    return Edge(key, v["_LABEL"], None, None, props)
                return Node(key, v["_LABEL"], props, (v["_LABEL"],))
            return {k: self._value(x) for k, x in v.items()}
        return from_store(v)

    # ── schema, read from the database's catalog ─────────────────────────────────────

    def _tables(self) -> dict[str, dict[str, str]]:
        """{'NODE': …, 'REL': …}, each {table: {column: type}}."""
        def build() -> dict[str, dict[str, dict[str, str]]]:
            out: dict[str, dict[str, dict[str, str]]] = {"NODE": {}, "REL": {}}
            for _id, name, kind, *_ in self._rows("CALL show_tables() RETURN *"):
                if kind in out:
                    info = self._rows(f"CALL table_info('{name}') RETURN *")
                    out[kind][name] = {row[1]: row[2] for row in info}
            return out
        return self.cached("tables", build)

    def _property_types(self, label: str | None, prop: str) -> set[str]:
        tables = {**self._tables()["NODE"], **self._tables()["REL"]}
        columns = [tables.get(label, {})] if label is not None else tables.values()
        types = {c[prop] for c in columns if prop in c}
        return {"list" if t.endswith("]") else _KINDS[t] for t in types if t.endswith("]") or t in _KINDS}

    def _types_or_all(self, types: list[str]) -> list[str]:
        return [t for t in types or self._tables()["REL"] if t in self._tables()["REL"]]

    def _relationship_count(self, types: list[str]) -> int:
        return sum(self.cached(f"count {t}", lambda t=t: self._rows(f"MATCH ()-[r:`{t}`]->() RETURN count(r)")[0][0])
                   for t in self._types_or_all(types))

    def _has_self_loop(self, types: list[str]) -> bool:
        return any(self.cached(f"loop {t}", lambda t=t: bool(self._rows(
            f"MATCH (a)-[r:`{t}`]->(b) WHERE id(a) = id(b) RETURN 1 LIMIT 1"))) for t in self._types_or_all(types))

    def _ends(self, rel: str) -> set[tuple[str, str]]:
        return {(row[0], row[1]) for row in self._rows(f"CALL show_connection('{rel}') RETURN *")}

    def triples(self) -> set[tuple[str, str, str]]:
        return self.cached("triples", lambda: {(r, a, b) for r in self._tables()["REL"] for a, b in self._ends(r)})

    def node_properties(self) -> dict[str, list[str]]:
        return {t: sorted(c for c in cols if c != ID) for t, cols in self._tables()["NODE"].items()}

    def relationship_properties(self) -> dict[str, list[str]]:
        return {t: sorted(c for c in cols if c != ID) for t, cols in self._tables()["REL"].items()}

    def string_values(self, label: str, prop: str, limit: int | None = None) -> list[str]:
        if self._tables()["NODE"].get(label, {}).get(prop) != "STRING":
            return []
        return [r[0] for r in self._rows(
            f"MATCH (n:`{label}`) WHERE n.`{prop}` IS NOT NULL RETURN DISTINCT n.`{prop}`"
            + (f" LIMIT {int(limit)}" if limit else ""))]

    # ── loading ──────────────────────────────────────────────────────────────────────

    def _labels_of(self, ids: Iterable[str]) -> dict[str, str]:
        ids = list(ids)
        if not ids:
            return {}
        return {row[0]: label for label in self._tables()["NODE"] for row in self._rows(
            f"UNWIND $ids AS i MATCH (n:`{label}` {{`{ID}`: i}}) RETURN i", {"ids": ids})}

    def _add(self, nodes: list[Node], edges: list[Edge], labels: dict[str, str]) -> None:
        tables = self._tables()
        by_label: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
        for n in nodes:
            if len(n.labels or (n.label,)) > 1:
                raise UnsupportedByStore(f"LadybugDB store: node {n.id!r} has several labels; it stores one per node")
            by_label[(n.labels or (n.label,))[0]].append(
                ({ID: str(n.id)}, {k: to_store(v, f"{n.label}.{k}") for k, v in n.props.items()}))
        by_type: dict[str, dict[tuple[str, str], list[tuple[dict, dict]]]] = defaultdict(lambda: defaultdict(list))
        for e in edges:
            src, dst = str(e.src), str(e.dst)
            by_type[e.label][(labels[src], labels[dst])].append(
                ({"from": src, "to": dst, ID: str(e.id)}, {k: to_store(v, f"{e.label}.{k}") for k, v in e.props.items()}))
        both = (set(by_label) | set(tables["NODE"])) & (set(by_type) | set(tables["REL"]))
        if both:
            raise UnsupportedByStore(f"LadybugDB store: {sorted(both)[0]!r} is both a node label and a relationship type")

        # Settle every column type before the first write, so a bad value changes nothing.
        node_cols = {x: self._plan(x, tables["NODE"].get(x), rows) for x, rows in by_label.items()}
        rel_cols = {x: self._plan(x, tables["REL"].get(x), [r for rows in ends.values() for r in rows])
                    for x, ends in by_type.items()}
        for label, rows in by_label.items():
            if label not in tables["NODE"]:
                self._execute(f"CREATE NODE TABLE `{label}`(`{ID}` STRING PRIMARY KEY)")
            self._extend(label, tables["NODE"].get(label, {}), node_cols[label])
            self._copy(label, rows, node_cols[label], [ID])
        for typ, ends in by_type.items():
            known = self._ends(typ) if typ in tables["REL"] else set()
            missing = sorted(set(ends) - known)
            if typ not in tables["REL"]:
                pairs = ", ".join(f"FROM `{a}` TO `{b}`" for a, b in missing)
                self._execute(f"CREATE REL TABLE `{typ}`({pairs}, `{ID}` STRING)")
            else:
                for a, b in missing:
                    self._execute(f"ALTER TABLE `{typ}` ADD FROM `{a}` TO `{b}`")
            self._extend(typ, tables["REL"].get(typ, {}), rel_cols[typ])
            for (a, b), rows in ends.items():
                self._copy(typ, rows, rel_cols[typ], ["from", "to", ID], f" (from='{a}', to='{b}')")

    @staticmethod
    def _plan(table: str, stored: dict[str, str] | None, rows: list[tuple[dict, dict]]) -> dict[str, str]:
        names = dict.fromkeys(k for _, props in rows for k in props)
        out = {}
        for name in names:
            new = _column_type((props.get(name) for _, props in rows), f"{table}.{name}")
            old = (stored or {}).get(name)
            if old is not None and new is not None and new != old and not (old == "DOUBLE" and new == "INT64"):
                raise StoreError(f"{table}.{name} is stored as {old}; the new values are {new}")
            if old or new:
                out[name] = old or new
        return out

    def _extend(self, table: str, stored: dict[str, str], columns: dict[str, str]) -> None:
        for name, typ in columns.items():
            if name not in stored:
                self._execute(f"ALTER TABLE `{table}` ADD `{name}` {typ}")

    def _copy(self, table: str, rows: list[tuple[dict, dict]], columns: dict[str, str], keys: list[str],
              options: str = "") -> None:
        pa = self._pa
        arrow = {"INT64": pa.int64(), "DOUBLE": pa.float64(), "STRING": pa.string(), "BOOL": pa.bool_(),
                 "DATE": pa.date32()}
        data = {k: pa.array([key[k] for key, _ in rows], pa.string()) for k in keys}
        for name, typ in columns.items():
            kind = pa.list_(arrow[typ[:-2]]) if typ.endswith("[]") else arrow[typ]
            cast = float if typ == "DOUBLE" else None
            values = [p.get(name) for _, p in rows]
            data[f"p_{name}"] = pa.array([cast(v) if cast and v is not None else v for v in values], kind)
        stored = ", ".join(f"`{c}`" for c in [k for k in keys if k == ID] + list(columns))
        self._execute(f"COPY `{table}`({stored}) FROM $data{options}", {"data": pa.table(data)})

    def close(self) -> None:
        self._conn.close()
        self._db.close()
