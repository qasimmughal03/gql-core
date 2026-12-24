# Spike: GQL-Core's front end on embedded graph stores

**Question.** GQL-Core's own storage is in-memory Python objects, too slow and too large for real
use ([PERFORMANCE.md](PERFORMANCE.md)). Can its front end (query validation, repair, typed plans,
inference) sit on top of an existing embedded graph store instead, without losing correctness?

> **Later work:** building the store layer found more LadybugDB differences that give wrong
> answers without an error, which these queries did not reach. The full list, and the shipped
> translator that replaces the prototype here, are in [GRAPH_STORES.md](GRAPH_STORES.md).

**Answer: yes.** On all 2,348 CypherBench gold queries, against Neo4j's gold answers:

| Engine | Strict (official) | Semantic | Errors | Wrong answers | Median query | Slowest query |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| GQL-Core 0.2.0a4 (own engine) | 98.00% | 100% | 0 | 0 (5 over the 120 s limit) | 178 ms | 158 s |
| **Relate 1.7.0** (Neo4j, Rust) | **98.42%** | **99.91%** | **0** | **0** | **2.3 ms** | 14 s |
| LadybugDB 0.24.1 (Kùzu fork, C++), queries unchanged | 80.45% | 82.45% | 321 | 91 | 14 ms | 2.2 s |
| **LadybugDB + 3 prototype GQL-Core rewrites** | **97.83%** | **100%** | **0** | **0** | **17 ms** | **2.7 s** |

- **Semantic** counts mismatches that are only the order, or the `LIMIT` pick, among rows with
  equal `ORDER BY` keys. openCypher leaves those undefined. The same tie test is used for every
  engine. Relate's semantic score is below 100% only because of two `avg()` results that differ
  from Neo4j's in the last bit of a 64-bit float (relative difference about 5e-16).
- **Median and slowest query** are over the queries both that engine and GQL-Core answered
  correctly: 2,282 for Relate, 1,880 for LadybugDB unchanged and 2,286 with rewrites. Relate's
  median query is 20× faster than GQL-Core's own engine, and LadybugDB's 9× faster. The five
  movie queries that exceeded GQL-Core's 120 s limit (140–158 s) take 1.0–1.6 s on Relate, all
  correct.

## What was run

[`benchmark/backends/spike.py`](../benchmark/backends/spike.py) loads each of the seven
CypherBench test graphs into the backend from the official schema. Node and relationship counts
match the source exactly for every graph and both backends. It then runs:
1. every gold query, scored with the official CypherBench comparison;
2. the final queries of the three cached Gemini 2.5 Flash configurations (3 × 210), compared
   question by question with GQL-Core's recorded results.

The front end is `gql-core==0.2.0a4` from PyPI. Results are in
[`benchmark/results/backends/`](../benchmark/results/backends/), and the summary is in
`summary.json` ([`summarize.py`](../benchmark/backends/summarize.py)).

## What each backend needs from GQL-Core

**Relate** answered every query unchanged: zero errors, zero wrong answers, and the same answers
as GQL-Core on 206 of 210 NL-pipeline questions. It scores higher on the other 4. Three of those
are `ORDER BY` ties, where Relate's arbitrary order happens to match Neo4j's. The fourth is a
real gain: GQL-Core exceeded 120 s and Relate answered correctly. On these read queries it works
as a drop-in backend; the openCypher TCK has not been run through it.

**LadybugDB** fails 459 of 2,348 queries unchanged, in three ways. Each is a mechanical rewrite
that GQL-Core's front end can make:

| Gap in LadybugDB | Queries | Effect | Prototype rewrite |
| --- | ---: | --- | --- |
| No `CALL { … }` subqueries | 310 | Parser error | `CALL { MATCH P1 RETURN n … UNION MATCH P2 RETURN n … } WITH DISTINCT n …` → `MATCH (n:L) WHERE EXISTS { MATCH P1 } OR EXISTS { MATCH P2 } WITH DISTINCT n …` |
| **No relationship uniqueness** within a `MATCH` | 231 rewritten | **Silently wrong answers**: `(a)-[r0:t]->(x)<-[r1:t]-(b)` matches `r0 = r1`, so `b` comes back as its own neighbour | add `id(r0) <> id(r1)` for relationships of one type |
| No property access on dates | 11 | Binder error | `x.date.year` → `date_part('year', x.date)` |

With those three rules, LadybugDB reaches 100% semantic, with no errors. **This is not a held-out
result:** the rules were written after seeing which of these same queries failed, and the gold
queries come from a small set of templates. The NL queries below, which the rules were not
written for, are the fairer test. The rules are
regular-expression stand-ins in this spike. The real layer would rewrite GQL-Core's AST, which
also covers what the NL queries showed the prototype misses:
- the `EXISTS((pattern))` function form and `EXISTS { pattern }` without `MATCH` (4 errors on questions GQL-Core answers correctly);
- a pattern comprehension (1 error);
- uniqueness for unnamed relationships (2 wrong answers).

That leaves LadybugDB with rewrites 1.4 points below GQL-Core on the NL pipeline: 71.9% against
73.3%.

The uniqueness gap is the most important finding. Those answers are wrong *without any error*.
This is the kind of semantic guarantee GQL-Core's validation and rewriting layer exists to
provide.

Other LadybugDB differences seen:
- `labels(n)` returns a string, not a list;
- dates before year 1 cannot be stored;
- the 0.24.1 Windows wheel needs OpenSSL 3 DLLs it does not bundle. `import` fails on a clean
  Windows machine. This spike pointed it at Git for Windows' copy (`LBUG_OPENSSL_DIR`).

## Loading and size

| Graph | Nodes / relationships | Relate load | Relate on disk | LadybugDB load | LadybugDB on disk |
| --- | --- | ---: | ---: | ---: | ---: |
| nba | 4,327 / 18,991 | 3.1 s | 5.9 MB | 3.3 s | 6.1 MB |
| flight_accident | 1,683 / 2,212 | 1.0 s | 1.1 MB | 2.0 s | 10.4 MB |
| fictional_character | 28,915 / 40,548 | 6.1 s | 15.3 MB | 3.8 s | 16.7 MB |
| company | 581,306 / 299,581 | 78 s | 38 MB | 12 s | 86 MB |
| geography | 773,489 / 903,794 | 125 s | 70 MB | 16 s | 110 MB |
| movie | 459,393 / 1,892,202 | 232 s | 91 MB | 26 s | 108 MB |
| politics | 885,188 / 1,548,416 | 249 s | 149 MB | 34 s | 166 MB |

LadybugDB was bulk-loaded from Parquet with `COPY`. Relate was loaded through batched Cypher
`UNWIND … CREATE` statements, which is why it loads more slowly; its bulk import paths were not
tried. For comparison, GQL-Core's own engine holds the politics graph only in memory, at about
400 bytes per node or relationship.

## Caveats

- **Latency conditions.** GQL-Core's latencies come from its 24 November gold-query run, and the
  backends' from this run on 24 December. Both used the same laptop, with other applications and
  Docker running and the power state not controlled. Battery power alone slowed this machine
  about 2.5-4x in earlier runs. The ratios are indicative, not a controlled benchmark.
  Memory-use figures from this run are not reported: the machine was under memory pressure, and
  Windows trimmed process memory.
- **Where Relate is slower.** Relate is slower than GQL-Core on 116 queries. Most are tiny, at
  about 2 ms against 1.4 ms, which is per-call overhead. Three heavy politics aggregations take
  12–14 s against 3.5–3.8 s.
- **Scope.** This spike tests read queries on CypherBench's graphs. It did not test writes,
  concurrency, crash recovery, GQL-Core's typed-plan or inference APIs on a backend, or graphs
  larger than about 1.9M relationships.
- **Young projects.** Relate is weeks old (1.7.0), and LadybugDB is a year-old fork of an
  archived project. An adapter boundary keeps GQL-Core independent of either.

## Recommendation from the spike

Build GQL-Core as a front end and reasoning layer over pluggable embedded stores, starting with
Relate as the default backend, because it is correct unchanged. Add LadybugDB through an
AST-level translation layer, starting from the three rules here; it is faster to load and smaller
on disk. Keep GQL-Core's own engine as the reference implementation and test oracle. The
existing benchmarks (openCypher TCK, CypherBench gold queries, the NL suites, Performance
Benchmark v1) become the conformance suite every backend has to pass.

Next steps, in order:
1. A `GraphStore` adapter interface, with Relate and LadybugDB implementations and bulk loaders.
2. Dialect translation on the AST, covering the gaps above, with the gold queries as its
   regression suite.
3. Inference that materializes derived relationships, with provenance, into the backend.
4. Typed plans compiled to backend Cypher.
