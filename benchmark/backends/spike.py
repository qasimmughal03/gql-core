"""Spike: can GQL-Core's front end sit on an embedded graph store with real storage?

Loads each CypherBench test graph into LadybugDB (the Kùzu fork) or Neo4j's Relate, from the
official schema, then runs on it, unchanged:

* every CypherBench gold query (2,348), scored with the official execution-accuracy comparison
  against Neo4j's gold answers, exactly as GQL-Core's own engine is scored;
* the final queries of the three cached Gemini NL configurations (3 x 210), so the backend's
  accuracy can be compared question by question with GQL-Core's recorded results.

Every failure is kept with its error text, for classifying the dialect gaps a translation layer
would have to close. Nothing here changes a query; that is the point of the measurement.

Run one graph per process (memory), with the spike environment's Python:

    python benchmark/run_published.py benchmark.backends.spike --backend ladybug --graph nba
    python benchmark/run_published.py benchmark.backends.spike --merge
"""

from __future__ import annotations

import argparse
import datetime
import gc
import json
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from benchmark.cypherbench.common import load_test
from benchmark.cypherbench.download import TEST_GRAPHS, graph_path
from benchmark.cypherbench.metrics import execution_accuracy

OUT_DIR = Path("benchmark/results/backends")
NL_RUNS = {
    "model-only": "benchmark/results/cypherbench_nl2cypher__gemini_gemini-2.5-flash.json",
    "direction-corrected": "benchmark/results/cypherbench_nl2cypher__gemini_gemini-2.5-flash__corrected.json",
    "pipeline": "benchmark/results/cypherbench_nl2cypher__gemini_gemini-2.5-flash__pipeline.json",
}
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
TIMEOUT_S = 120


def to_date(v: Any) -> datetime.date | None:
    """A Python date for an ISO date in years 1-9999, else None (BCE dates cannot be represented)."""
    if isinstance(v, str) and (m := _DATE.match(v)):
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def plain(v: Any) -> Any:
    """Backend values -> what the official comparison hashes (dates as ISO strings, like Neo4j's)."""
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def label_of(eid: str) -> str:
    return eid.split("#", 1)[0]


# ── LadybugDB ───────────────────────────────────────────────────────────────────────────


class Ladybug:
    name = "ladybug"
    TYPES = {"int": "INT64", "float": "DOUBLE", "str": "STRING", "date": "DATE", "list[str]": "STRING[]"}

    def __init__(self, path: Path):
        if sys.platform == "win32" and os.environ.get("LBUG_OPENSSL_DIR"):
            # The ladybug 0.24.1 Windows wheel needs OpenSSL 3 DLLs it does not bundle.
            os.add_dll_directory(os.environ["LBUG_OPENSSL_DIR"])
        import ladybug

        self.version = ladybug.__version__ if hasattr(ladybug, "__version__") else None
        self.db = ladybug.Database(str(path), buffer_pool_size=int(os.environ.get("LBUG_BUFFER_MB", "768")) * 2**20)
        self.conn = ladybug.Connection(self.db)
        self.conn.set_query_timeout(TIMEOUT_S * 1000)

    def load(self, data: dict, tmp: Path) -> dict:
        import pyarrow as pa
        import pyarrow.parquet as pq

        pa_type = {"int": pa.int64(), "float": pa.float64(), "str": pa.string(), "date": pa.date32(),
                   "list[str]": pa.list_(pa.string())}
        stats: Counter = Counter()
        schema = data["schema"]
        ents = defaultdict(list)
        for e in data["entities"]:
            ents[e["label"]].append(e)
        for ent in schema["entities"]:
            lbl, props = ent["label"], ent["properties"]
            cols = ", ".join(f"`{k}` {self.TYPES[t]}" for k, t in props.items())
            self.conn.execute(f"CREATE NODE TABLE `{lbl}`(eid STRING PRIMARY KEY, name STRING{', ' + cols if cols else ''})")
            rows = ents.get(lbl, [])
            table = {"eid": [e["eid"] for e in rows], "name": [e["name"] for e in rows]}
            for k, t in props.items():
                table[k] = [self._coerce(e["properties"].get(k), t, stats) for e in rows]
            for e in rows:
                stats["properties_not_in_schema"] += len(set(e["properties"]) - set(props))
            if rows:
                f = tmp / f"n_{lbl}.parquet"
                pq.write_table(pa.table({k: pa.array(v, type=pa_type[props[k]] if k in props else pa.string())
                                         for k, v in table.items()}), f)
                self.conn.execute(f"COPY `{lbl}` FROM '{f.as_posix()}'")
        pairs = defaultdict(list)
        for r in schema["relations"]:
            pairs[r["label"]].append((r["subj_label"], r["obj_label"], r["properties"]))
        rels = defaultdict(list)
        for r in data["relations"]:
            rels[(r["label"], label_of(r["subj_id"]), label_of(r["obj_id"]))].append(r)
        for lbl, ends in pairs.items():
            props = ends[0][2]
            frm = ", ".join(f"FROM `{a}` TO `{b}`" for a, b, _ in ends)
            cols = ", ".join(f"`{k}` {self.TYPES[t]}" for k, t in props.items())
            self.conn.execute(f"CREATE REL TABLE `{lbl}`({frm}{', ' + cols if cols else ''})")
            for a, b, _ in ends:
                rows = rels.pop((lbl, a, b), [])
                if not rows:
                    continue
                table = {"from": [r["subj_id"] for r in rows], "to": [r["obj_id"] for r in rows]}
                for k, t in props.items():
                    table[k] = [self._coerce(r["properties"].get(k), t, stats) for r in rows]
                f = tmp / f"r_{lbl}_{a}_{b}.parquet"
                pq.write_table(pa.table({k: pa.array(v, type=pa_type[props[k]] if k in props else pa.string())
                                         for k, v in table.items()}), f)
                self.conn.execute(f"COPY `{lbl}` FROM '{f.as_posix()}' (from='{a}', to='{b}')")
        stats["relations_with_undeclared_endpoints"] = sum(len(v) for v in rels.values())
        return dict(stats)

    @staticmethod
    def _coerce(v: Any, t: str, stats: Counter) -> Any:
        if v is None:
            return None
        try:
            if t == "date":
                d = to_date(v)
                if d is None:
                    stats["dates_not_representable"] += 1
                return d
            if t == "int":
                return int(v)
            if t == "float":
                return float(v)
            if t == "list[str]":
                return [str(x) for x in v] if isinstance(v, list) else [str(v)]
            return str(v)
        except (TypeError, ValueError):
            stats[f"values_not_coercible_to_{t}"] += 1
            return None

    def query(self, q: str) -> list[dict]:
        res = self.conn.execute(q)
        if isinstance(res, list):
            res = res[-1]
        cols = res.get_column_names()
        return [dict(zip(cols, (plain(v) for v in (row.values() if isinstance(row, dict) else row))))
                for row in res.get_all()]

    def counts(self) -> dict:
        n = self.query("MATCH (n) RETURN count(n) AS c")[0]["c"]
        e = self.query("MATCH ()-[r]->() RETURN count(r) AS c")[0]["c"]
        return {"nodes": n, "edges": e}


# ── Relate ──────────────────────────────────────────────────────────────────────────────


class Relate:
    name = "relate"
    BATCH = 5000

    def __init__(self, path: Path):
        import importlib.metadata

        import relate

        self.version = importlib.metadata.version("relate-db")
        self.db = relate.Database(str(path))
        self.db.set_statement_timeout(TIMEOUT_S)

    def load(self, data: dict, tmp: Path) -> dict:
        stats: Counter = Counter()
        schema = data["schema"]
        dates = {e["label"]: {k for k, t in e["properties"].items() if t == "date"} for e in schema["entities"]}
        rdates = {r["label"]: {k for k, t in r["properties"].items() if t == "date"} for r in schema["relations"]}
        bce: list[tuple] = []
        for ent in schema["entities"]:
            self.db.execute(f"CREATE INDEX `idx_{ent['label']}_eid` FOR (n:`{ent['label']}`) ON (n.eid)")
        by_label = defaultdict(list)
        for e in data["entities"]:
            props = {"eid": e["eid"], "name": e["name"]}
            for k, v in e["properties"].items():
                if v is None:
                    continue
                if k in dates.get(e["label"], ()):
                    d = to_date(v)
                    if d is None:
                        bce.append((e["label"], e["eid"], k, v))
                        continue
                    v = d
                props[k] = v
            by_label[e["label"]].append(props)
        for lbl, rows in by_label.items():
            for i in range(0, len(rows), self.BATCH):
                self.db.execute(f"UNWIND $rows AS r CREATE (n:`{lbl}`) SET n = r", {"rows": rows[i:i + self.BATCH]})
        for lbl, eid, k, v in bce:  # dates Python cannot hold (BCE): converted by the engine
            try:
                self.db.execute(f"MATCH (n:`{lbl}` {{eid: $e}}) SET n.`{k}` = date($v)", {"e": eid, "v": v})
                stats["bce_dates_loaded"] += 1
            except Exception:  # noqa: BLE001
                stats["dates_not_representable"] += 1
        groups = defaultdict(list)
        for r in data["relations"]:
            props = {}
            for k, v in r["properties"].items():
                if v is None:
                    continue
                if k in rdates.get(r["label"], ()):
                    d = to_date(v)
                    if d is None:
                        stats["dates_not_representable"] += 1
                        continue
                    v = d
                props[k] = v
            groups[(r["label"], label_of(r["subj_id"]), label_of(r["obj_id"]))].append(
                {"s": r["subj_id"], "o": r["obj_id"], "p": props})
        for (lbl, a, b), rows in groups.items():
            for i in range(0, len(rows), self.BATCH):
                self.db.execute(f"UNWIND $rows AS r MATCH (x:`{a}` {{eid: r.s}}) MATCH (y:`{b}` {{eid: r.o}}) "
                                f"CREATE (x)-[e:`{lbl}`]->(y) SET e = r.p", {"rows": rows[i:i + self.BATCH]})
        return dict(stats)

    def query(self, q: str) -> list[dict]:
        return [{k: plain(v) for k, v in row.items()} for row in self.db.execute(q).data]

    def counts(self) -> dict:
        return {"nodes": self.db.node_count(), "edges": self.db.relationship_count()}


BACKENDS = {"ladybug": Ladybug, "relate": Relate}


# ── Prototype translation layer for LadybugDB (regex stand-in for an AST rewriter) ─────────

_UNION = re.compile(r"^CALL \{ MATCH (?P<p1>.+?) RETURN n, m0 as m UNION MATCH (?P<p2>.+?) RETURN n, m1 as m \} "
                    r"WITH DISTINCT n (?P<rest>.+)$", re.S)
_DATE_PART = re.compile(r"\b(\w+)\.(\w+)\.(year|month|day)\b")
_MATCH_CLAUSE = re.compile(r"(MATCH )(.+?)(?=( WHERE | WITH | RETURN | OPTIONAL MATCH | MATCH |$))", re.S)
_REL = re.compile(r"\[(r\d+):(\w+)\]")


def _unique_rels(clause: str) -> list[str]:
    by_type: dict[str, list[str]] = defaultdict(list)
    for var, typ in _REL.findall(clause):
        by_type[typ].append(var)
    conds = []
    for vs in by_type.values():
        conds += [f"id({a}) <> id({b})" for i, a in enumerate(vs) for b in vs[i + 1:]]
    return conds


def rewrite_for_ladybug(q: str) -> tuple[str, list[str]]:
    """Rewrite openCypher that LadybugDB rejects or answers differently. Returns (query, rules applied)."""
    applied = []
    m = _UNION.match(q.strip())
    if m:
        label = re.match(r"\(n:(\w+)", m.group("p1"))
        if label:
            q = (f"MATCH (n:{label.group(1)}) WHERE EXISTS {{ MATCH {m.group('p1')} }} "
                 f"OR EXISTS {{ MATCH {m.group('p2')} }} WITH DISTINCT n {m.group('rest')}")
            applied.append("call_union_to_exists")
    if _DATE_PART.search(q):
        q = _DATE_PART.sub(lambda x: f"date_part('{x.group(3)}', {x.group(1)}.{x.group(2)})", q)
        applied.append("date_property_to_date_part")
    out, pos = [], 0
    for mc in _MATCH_CLAUSE.finditer(q):
        conds = _unique_rels(mc.group(2))
        if not conds:
            continue
        end = mc.end(2)
        nxt = q[end:]
        if nxt.startswith(" WHERE "):
            out.append(q[pos:end] + " WHERE " + " AND ".join(conds) + " AND")
            pos = end + len(" WHERE")
        else:
            out.append(q[pos:end] + " WHERE " + " AND ".join(conds))
            pos = end
        applied.append("relationship_uniqueness")
    q = "".join(out) + q[pos:]
    return q, applied


# ── Running queries ─────────────────────────────────────────────────────────────────────


def tie_diagnosis(backend, cypher: str, answer_json: str) -> str | None:
    """Same test as benchmark/cypherbench/run_engine_parity.py, run on the backend: is an ORDER BY
    mismatch only the order (or LIMIT pick) among rows whose sort keys are equal?"""
    from benchmark.cypherbench.metrics import to_hashable
    from benchmark.cypherbench.run_engine_parity import _ORDER_RE

    m = _ORDER_RE.match(cypher.strip())
    if not m:
        return None
    key, direction = m.group("key"), m.group("dir")
    try:
        rows = backend.query(f"{m.group('head')}{m.group('proj')}, {key} AS __sort_key ORDER BY {key} {direction}")
    except Exception:  # noqa: BLE001
        return None
    gold = json.loads(answer_json)
    available: Counter = Counter()
    keys = []
    for r in rows:
        k = to_hashable(r["__sort_key"])
        available[(tuple(to_hashable(v) for c, v in r.items() if c != "__sort_key"), k)] += 1
        keys.append(k)
    limit = int(m.group("limit")) if m.group("limit") else None
    expected = keys[:limit] if limit is not None else keys
    if len(gold) != len(expected):
        return "not_tie"
    for row, k in zip(gold, expected):
        pair = (tuple(to_hashable(v) for v in row), k)
        if available[pair] == 0:
            return "not_tie"
        available[pair] -= 1
    return "tie_equivalent"


def run_one(backend, q: str, answer_json: str, gold_cypher: str) -> dict:
    t = time.perf_counter()
    try:
        rows = backend.query(q)
        ms = (time.perf_counter() - t) * 1000
        ex = execution_accuracy(rows, answer_json, gold_cypher)
        return {"status": "match" if ex == 1.0 else "mismatch", "execution_accuracy": ex, "latency_ms": round(ms, 2),
                **({} if ex == 1.0 else {"rows": len(rows), "sample": rows[:3]})}
    except Exception as exc:  # noqa: BLE001
        ms = (time.perf_counter() - t) * 1000
        msg = f"{type(exc).__name__}: {exc}"
        status = "timeout" if ("timeout" in msg.lower() or "interrupt" in msg.lower()) and ms >= TIMEOUT_S * 900 else "error"
        return {"status": status, "execution_accuracy": 0.0, "latency_ms": round(ms, 2), "error": msg[:400]}


def run_graph(backend_name: str, graph: str, db_root: Path, rewrite: bool = False) -> dict:
    import psutil

    proc = psutil.Process()
    path = db_root / backend_name / graph
    if path.exists():
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_root / "tmp" / graph
    tmp.mkdir(parents=True, exist_ok=True)

    with open(graph_path(graph), encoding="utf-8") as f:
        data = json.load(f)
    rss0 = proc.memory_info().rss
    t = time.perf_counter()
    backend = BACKENDS[backend_name](path if backend_name == "relate" else path)
    load_stats = backend.load(data, tmp)
    load_s = time.perf_counter() - t
    counts = backend.counts()
    expected = {"nodes": len(data["entities"]), "edges": len(data["relations"])}
    del data
    gc.collect()
    print(f"[{backend_name}/{graph}] loaded {counts} (expected {expected}) in {load_s:.1f}s; {load_stats}", flush=True)

    test = [t for t in load_test() if t["graph"] == graph]
    gold = []
    for i, it in enumerate(test, 1):
        sent, rules = rewrite_for_ladybug(it["gold_cypher"]) if rewrite else (it["gold_cypher"], [])
        rec = {"qid": it["qid"], "gold_cypher": it["gold_cypher"], **({"sent": sent, "rewrites": rules} if rules else {}),
               **run_one(backend, sent, it["answer_json"], it["gold_cypher"])}
        if rec["status"] == "mismatch" and "order by" in it["gold_cypher"].lower():
            rec["tie_diagnosis"] = tie_diagnosis(backend, sent, it["answer_json"])
        gold.append(rec)
        if i % 50 == 0:
            print(f"  gold {i}/{len(test)} matches {sum(r['status'] == 'match' for r in gold)}", flush=True)
    by_qid = {t["qid"]: t for t in test}
    nl = {}
    for cfg, f in NL_RUNS.items():
        recs = [r for r in json.loads(Path(f).read_text(encoding="utf-8"))["results"] if r["graph"] == graph]
        nl[cfg] = [{"qid": r["qid"], "pred_cypher": r["pred_cypher"], "gql_core_execution_accuracy": r["execution_accuracy"],
                    **run_one(backend, rewrite_for_ladybug(r["pred_cypher"])[0] if rewrite else r["pred_cypher"],
                              by_qid[r["qid"]]["answer_json"], by_qid[r["qid"]]["gold_cypher"])}
                   for r in recs]
    size = sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.is_dir() else (
        path.stat().st_size if path.exists() else None)
    shutil.rmtree(tmp, ignore_errors=True)
    out = {"backend": backend_name + ("+rewrite" if rewrite else ""), "backend_version": backend.version, "graph": graph,
           "load_seconds": round(load_s, 2), "load_stats": load_stats, "counts": counts, "expected_counts": expected,
           "rss_delta_mb": round((proc.memory_info().rss - rss0) / 2**20, 1),
           "peak_working_set_mb": round(getattr(proc.memory_info(), "peak_wset", 0) / 2**20, 1) or None,
           "on_disk_mb": round(size / 2**20, 1) if size else None,
           "gold": gold, "nl": nl}
    s = Counter(r["status"] for r in gold)
    print(f"[{backend_name}/{graph}] gold {dict(s)}; NL pipeline matches "
          f"{sum(r['status'] == 'match' for r in nl['pipeline'])}/{len(nl['pipeline'])}", flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--backend", choices=list(BACKENDS))
    ap.add_argument("--graph", choices=TEST_GRAPHS)
    ap.add_argument("--db-root", type=Path, default=Path(os.environ.get("SPIKE_DB_ROOT", "spike_db")))
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--rewrite", action="store_true", help="apply the prototype LadybugDB translation rules")
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.merge:
        from benchmark.backends.summarize import summarize
        summarize(args.out_dir)
        return
    import gql_core  # the front end under test: the PyPI release

    res = run_graph(args.backend, args.graph, args.db_root, args.rewrite)
    res["gql_core_front_end"] = gql_core.__version__
    p = args.out_dir / f"{args.backend}{'-rewrite' if args.rewrite else ''}_{args.graph}.json"
    p.write_text(json.dumps(res, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(f"saved {p}", flush=True)


if __name__ == "__main__":
    main()
