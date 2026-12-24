"""Summarize the backend spike: correctness, dialect gaps, latency and NL accuracy per backend,
compared query by query with GQL-Core's own engine (benchmark/results/cypherbench_engine_parity.json).

    python -m benchmark.backends.summarize
"""

from __future__ import annotations

import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

OUT_DIR = Path("benchmark/results/backends")
GQL = Path("benchmark/results/cypherbench_engine_parity.json")
GRAPHS = ["nba", "flight_accident", "fictional_character", "company", "geography", "movie", "politics"]

ERROR_CLASSES = [
    (r"CALL \{|expected rule oC_Statement.*CALL", "CALL { } subquery not supported"),
    (r"has data type (DATE|TIMESTAMP)[^.]*but \(NODE,REL,STRUCT", "property access on a date (n.date.year)"),
    (r"Parser exception", "other syntax not supported"),
    (r"Binder exception", "binder / type error"),
    (r"Catalog exception", "unknown label, type or property"),
    (r"Runtime exception|RuntimeError", "runtime error"),
]


def classify(err: str) -> str:
    for pat, name in ERROR_CLASSES:
        if re.search(pat, err):
            return name
    return "other error"


def q(xs: list[float], f: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(f * (len(xs) - 1))))]


def summarize(out_dir: Path = OUT_DIR) -> dict:
    gql = {r["qid"]: r for r in json.loads(GQL.read_text(encoding="utf-8"))["results"]}
    files = sorted(p for p in out_dir.glob("*_*.json") if p.stem.split("_", 1)[0] in ("ladybug", "ladybug-rewrite", "relate"))
    by_backend: dict[str, list[dict]] = defaultdict(list)
    for p in files:
        d = json.loads(p.read_text(encoding="utf-8"))
        by_backend[d["backend"]].append(d)

    summary: dict = {"gql_core_reference": str(GQL).replace("\\", "/"), "backends": {}}
    for b, parts in sorted(by_backend.items()):
        parts.sort(key=lambda d: GRAPHS.index(d["graph"]))
        gold = [r for d in parts for r in d["gold"]]
        total = len(gold)
        match = sum(r["status"] == "match" for r in gold)
        ties = sum(r["status"] == "mismatch" and r.get("tie_diagnosis") == "tie_equivalent" for r in gold)
        statuses = Counter(r["status"] for r in gold)
        errors = Counter(classify(r["error"]) for r in gold if r["status"] == "error")
        mism = [r for r in gold if r["status"] == "mismatch" and r.get("tie_diagnosis") != "tie_equivalent"]
        both = [r for r in gold if r["qid"] in gql]
        cmp = Counter(("gql_ok" if gql[r["qid"]]["execution_accuracy"] == 1.0 else "gql_fail")
                      + "/" + ("backend_ok" if r["status"] == "match" else "backend_fail") for r in both)
        # Latency only where both answered correctly, so the comparison is like for like.
        pairs = [(gql[r["qid"]]["latency_ms"], r["latency_ms"]) for r in both
                 if r["status"] == "match" and gql[r["qid"]]["execution_accuracy"] == 1.0]
        lat_b = [p[1] for p in pairs]
        lat_g = [p[0] for p in pairs]
        speed = [g / max(bk, 0.01) for g, bk in pairs]
        per_graph = {}
        for d in parts:
            gg = d["gold"]
            gm = sum(r["status"] == "match" for r in gg)
            gt = sum(r["status"] == "mismatch" and r.get("tie_diagnosis") == "tie_equivalent" for r in gg)
            lat = [r["latency_ms"] for r in gg if r["status"] == "match"]
            gql_g = [gql[r["qid"]] for r in gg if r["qid"] in gql]
            per_graph[d["graph"]] = {
                "questions": len(gg), "strict": round(gm / len(gg), 4), "semantic": round((gm + gt) / len(gg), 4),
                "errors": sum(r["status"] == "error" for r in gg), "timeouts": sum(r["status"] == "timeout" for r in gg),
                "gql_core_strict": round(sum(x["execution_accuracy"] for x in gql_g) / len(gql_g), 4),
                "median_ms": round(statistics.median(lat), 2) if lat else None,
                "gql_core_median_ms": round(statistics.median(x["latency_ms"] for x in gql_g
                                                              if x["execution_accuracy"] == 1.0), 2),
                "load_seconds": d["load_seconds"], "nodes": d["counts"]["nodes"], "edges": d["counts"]["edges"],
                "counts_match_source": d["counts"] == d["expected_counts"], "load_stats": d["load_stats"],
                "rss_delta_mb": d["rss_delta_mb"], "on_disk_mb": d["on_disk_mb"],
            }
        nl = {}
        for cfg in ("model-only", "direction-corrected", "pipeline"):
            rs = [r for d in parts for r in d["nl"][cfg]]
            nl[cfg] = {"questions": len(rs), "backend": round(sum(r["status"] == "match" for r in rs) / len(rs), 4),
                       "gql_core": round(sum(r["gql_core_execution_accuracy"] for r in rs) / len(rs), 4),
                       "agree": sum((r["status"] == "match") == (r["gql_core_execution_accuracy"] == 1.0) for r in rs),
                       "backend_errors": dict(Counter(classify(r["error"]) for r in rs if r["status"] == "error"))}
        summary["backends"][b] = {
            "version": parts[0]["backend_version"], "graphs": [d["graph"] for d in parts],
            "questions": total, "strict": round(match / total, 4), "semantic": round((match + ties) / total, 4),
            "status_counts": dict(statuses), "tie_only_mismatches": ties,
            "error_classes": dict(errors.most_common()),
            "non_tie_mismatches": len(mism),
            "non_tie_mismatch_examples": [{"qid": r["qid"], "gold_cypher": r["gold_cypher"][:300], "sample": r.get("sample")}
                                          for r in mism[:12]],
            "vs_gql_core": dict(cmp),
            "latency_where_both_correct": {
                "queries": len(pairs),
                "backend_median_ms": round(statistics.median(lat_b), 2) if lat_b else None,
                "backend_p90_ms": round(q(lat_b, 0.9), 2) if lat_b else None,
                "backend_max_ms": round(max(lat_b), 2) if lat_b else None,
                "gql_core_median_ms": round(statistics.median(lat_g), 2) if lat_g else None,
                "gql_core_p90_ms": round(q(lat_g, 0.9), 2) if lat_g else None,
                "gql_core_max_ms": round(max(lat_g), 2) if lat_g else None,
                "speedup_median": round(statistics.median(speed), 1) if speed else None,
                "speedup_p10": round(q(speed, 0.1), 1) if speed else None,
                "backend_slower_count": sum(s < 1 for s in speed),
            },
            "per_graph": per_graph, "nl": nl,
        }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({b: {k: v for k, v in s.items() if k not in ("per_graph", "non_tie_mismatch_examples")}
                      for b, s in summary["backends"].items()}, indent=2))
    return summary


if __name__ == "__main__":
    summarize()
