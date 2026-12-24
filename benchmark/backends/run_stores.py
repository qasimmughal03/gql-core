"""CypherBench on gql_core.stores: gold queries, and generated queries the translator never saw.

Unlike the spike, this loads through ``GraphStore.add`` and queries through ``gql_core.run``, so it
measures the shipped code. Generated queries come from the two pipeline samples: seed 0, whose
failures were looked at while writing the LadybugDB rules, and **seed 1, which was not**.

    python -m benchmark.backends.run_stores --store ladybug --graph nba
    python -m benchmark.backends.run_stores --summary
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from benchmark.cypherbench.common import load_test
from benchmark.cypherbench.download import TEST_GRAPHS, graph_path
from benchmark.cypherbench.metrics import execution_accuracy, to_hashable
from benchmark.cypherbench.run_engine_parity import _ORDER_RE

OUT = Path("benchmark/results/stores")
PIPELINE = "benchmark/results/cypherbench_nl2cypher__gemini_gemini-2.5-flash__pipeline"
SAMPLES = {"seed0": f"{PIPELINE}.json", "seed1": f"{PIPELINE}__seed1.json"}


def open_store(name: str, path: Path):
    from gql_core.stores import LadybugStore, RelateStore

    if sys.platform == "win32" and os.environ.get("GQL_CORE_TEST_DLL_DIR"):
        os.add_dll_directory(os.environ["GQL_CORE_TEST_DLL_DIR"])
    return LadybugStore(path, timeout=120, buffer_mb=768) if name == "ladybug" else RelateStore(path, timeout=120)


def load(store, graph: str) -> dict:
    from gql_core import Edge, Node

    data = json.loads(graph_path(graph).read_text(encoding="utf-8"))
    dates = {x["label"]: {k for k, t in x["properties"].items() if t == "date"}
             for part in ("entities", "relations") for x in data["schema"][part]}
    skipped = Counter()

    def props(item: dict) -> dict:
        out = dict(item["properties"])
        for k in dates.get(item["label"], ()):
            if isinstance(out.get(k), str):
                try:
                    out[k] = dt.date.fromisoformat(out[k])
                except ValueError:
                    skipped["dates outside years 1-9999"] += 1
                    del out[k]
        return out

    nodes = [Node(e["eid"], e["label"], {"name": e["name"], **props(e)}) for e in data["entities"]]
    edges = [Edge(f"r{r['rid']}", r["label"], r["subj_id"], r["obj_id"], props(r)) for r in data["relations"]]
    del data
    t = time.perf_counter()
    store.add(nodes, edges)
    return {"nodes": len(nodes), "edges": len(edges), "seconds": round(time.perf_counter() - t, 1), **skipped}


def tie_only(store, cypher: str, gold: list) -> bool:
    """The test of run_engine_parity.tie_diagnosis, on the store."""
    from gql_core import run

    m = _ORDER_RE.match(cypher.strip())
    if not m:
        return False
    key, direction = m["key"], m["dir"]
    rows = run(f"{m['head']}{m['proj']}, {key} AS sort_key ORDER BY {key} {direction}", store)
    keys = [to_hashable(r["sort_key"]) for r in rows][:int(m["limit"]) if m["limit"] else None]
    have = Counter((tuple(to_hashable(v) for k, v in r.items() if k != "sort_key"), to_hashable(r["sort_key"])) for r in rows)
    for row, k in zip(gold, keys):
        have[(tuple(map(to_hashable, row)), k)] -= 1
    return len(gold) == len(keys) and min(have.values(), default=0) >= 0


def score(store, cypher: str, item: dict) -> dict:
    from gql_core import run
    from gql_core.stores import UnsupportedByStore

    t = time.perf_counter()
    try:
        rows = run(cypher, store)
    except UnsupportedByStore as exc:
        return {"status": "refused", "why": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "why": f"{type(exc).__name__}: {exc}"[:300]}
    ms = round((time.perf_counter() - t) * 1000, 2)
    if execution_accuracy(rows, item["answer_json"], item["gold_cypher"]) == 1.0:
        return {"status": "match", "ms": ms}
    return {"status": "mismatch", "ms": ms, "rows": len(rows)}


def run_graph(name: str, graph: str) -> dict:
    test = {t["qid"]: t for t in load_test() if t["graph"] == graph}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, open_store(name, Path(tmp) / "g.db") as store:
        out = {"store": name, "graph": graph, "load": load(store, graph), "gold": [], "generated": {}}
        for qid, it in test.items():
            r = {"qid": qid, **score(store, it["gold_cypher"], it)}
            if r["status"] == "mismatch" and "ORDER BY" in it["gold_cypher"]:
                r["tie_only"] = tie_only(store, it["gold_cypher"], json.loads(it["answer_json"]))
            out["gold"].append(r)
        for sample, file in SAMPLES.items():
            recs = [r for r in json.loads(Path(file).read_text(encoding="utf-8"))["results"] if r["graph"] == graph]
            out["generated"][sample] = [{"qid": r["qid"], "query": r["pred_cypher"],
                                         "gql_core": r["execution_accuracy"] == 1.0,
                                         **score(store, r["pred_cypher"], test[r["qid"]])} for r in recs]
    return out


def summary() -> None:
    import statistics

    for name in ("relate", "ladybug"):
        parts = [json.loads(p.read_text(encoding="utf-8")) for g in TEST_GRAPHS if (p := OUT / f"{name}_{g}.json").exists()]
        if not parts:
            continue
        gold = [r for d in parts for r in d["gold"]]
        ok, ties = sum(r["status"] == "match" for r in gold), sum(bool(r.get("tie_only")) for r in gold)
        print(f"{name}: {len(parts)} graphs, {len(gold)} gold queries, strict {ok / len(gold):.2%}, semantic "
              f"{(ok + ties) / len(gold):.2%}, {dict(Counter(r['status'] for r in gold))}, median "
              f"{statistics.median(r['ms'] for r in gold if 'ms' in r):.1f} ms")
        for sample in SAMPLES:
            rs = [r for d in parts for r in d["generated"][sample]]
            print(f"  {sample}: {len(rs)} queries, store {sum(r['status'] == 'match' for r in rs)}, GQL-Core engine "
                  f"{sum(r['gql_core'] for r in rs)}, {dict(Counter(r['status'] for r in rs))}")
            for r in rs:
                if r["status"] in ("refused", "error") or (r["status"] == "match") != r["gql_core"]:
                    print(f"    {'engine right' if r['gql_core'] else 'engine wrong'} | {r['status']} | {r.get('why', '')[:110]} | {r['query'][:150]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", choices=["relate", "ladybug"])
    ap.add_argument("--graph", choices=TEST_GRAPHS)
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    if args.summary:
        return summary()
    OUT.mkdir(parents=True, exist_ok=True)
    out = run_graph(args.store, args.graph)
    (OUT / f"{args.store}_{args.graph}.json").write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    print(args.store, args.graph, out["load"], dict(Counter(r["status"] for r in out["gold"])), flush=True)


if __name__ == "__main__":
    main()
