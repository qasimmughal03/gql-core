# Graph stores

A `PropertyGraph` keeps every node as a Python object. A **graph store** keeps the graph in an
embedded database instead: on disk, indexed, and larger than Python could hold. Queries and
`ask()` stay the same.

```python
from gql_core import ask, run
from gql_core.stores import RelateStore          # or LadybugStore

with RelateStore("company.db") as store:          # a path, or ":memory:"
    store.load(graph)                             # any PropertyGraph …
    store.add(nodes, edges)                       # … or Node and Edge objects, at any time
    run("MATCH (p:Person) RETURN p.name", store)
    store.query("MATCH (p:Person {name: $n}) RETURN p", {"n": "Ann"})   # with parameters
    ask(store, "Who works at Acme?", client=my_model)
```

| | `RelateStore` | `LadybugStore` |
| --- | --- | --- |
| Install | `pip install "gql-core[relate]"` | `pip install "gql-core[ladybug]"` |
| Database | [Relate](https://github.com/relatedb/relate), by Neo4j (Rust) | [LadybugDB](https://pypi.org/project/ladybug/), the Kùzu fork (C++) |
| Queries | Run unchanged, writes included | Read-only; translated, or refused |
| Labels per node | Any number | One |
| Property types | Free | One type per property and label |
| Loading | Batched Cypher | Bulk `COPY` |

Start with Relate. Choose LadybugDB for bulk-loaded, read-mostly graphs with a regular schema.

`add()` checks ids, endpoints, names and values before it writes anything. Ids are stored as
strings and must be unique. If writing itself fails (a full disk, say), a Relate load of up to
50,000 nodes and relationships leaves nothing behind; a larger one, or any LadybugDB load, can leave
part of the data.

## What the LadybugDB translator does

LadybugDB accepts text that looks like openCypher and can give it another meaning *without an
error*. These were found by running the same queries on all three engines:

| openCypher | LadybugDB, unchanged | The store |
| --- | --- | --- |
| `(a)-[:T]->(x)<-[:T]-(b)` never uses one relationship twice | It can, so `b` can be `a` | adds `id(r1) <> id(r2)` |
| `[:T*1..4]` never repeats a relationship | It repeats them | uses `TRAIL` |
| `[:T*]` has no limit | Stops at 30 hops | bounds it by the number of `T` relationships, which no path can exceed |
| `(a)-[:T]-(b)` returns a self-loop once | Twice | refuses, if `T` has a self-loop |
| `(n:A:B)` means both labels | Either label | refuses |
| `substring('hello', 1, 2)` is `'el'` | `'he'` | shifts the start |
| `n.date = '2020-01-01'` is false | Casts, so it can be true | refuses, and says to use `date('…')` |
| `list[1..]` skips the first item | Returns every item | refuses |

It also rewrites what LadybugDB rejects: `EXISTS { (a)-->(b) }`, `exists((a)-->(b))`,
`n.date.year`, `labels(n)`, `type(r)`, `n:Label`, and `CALL { … UNION … } WITH DISTINCT n`.

The translator is an **allow-list**. Any construct not checked to mean the same raises
`UnsupportedByStore`, with a hint where there is one; `ask()` shows that message to the model for
its retry. `store.translate(query)` returns the text LadybugDB receives and what was changed.

An allow-list is only as good as the checks behind it. The comparisons are in
`tests/test_stores.py`; please report any query whose answer differs.

## Results

CypherBench through `gql_core.stores`, scored with the official comparison
([`run_stores.py`](../benchmark/backends/run_stores.py), results in `benchmark/results/stores/`):

| | In-memory engine | `RelateStore` | `LadybugStore` |
| --- | ---: | ---: | ---: |
| 2,348 gold queries, strict | 98.00% | 98.42% | 97.74% |
| … also accepting any order among `ORDER BY` ties | 100%* | 99.91%** | 100% |
| 210 generated queries, sample seed 0 | 154 right | 158 right | 155 right, 1 refused |
| 210 generated queries, **sample seed 1 (held out)** | 164 right | 166 right | 163 right, 3 refused |
| Median gold query | 178 ms | 4 ms | 19 ms |
| Load 885k nodes and 1.5M relationships | – | 348 s | 51 s |

\* Five of these needed more than the benchmark's 120 s limit.
\*\* Two averages differ from Neo4j's in the last bit of a float; no answer is wrong.

- **Held out** means the LadybugDB rules were written without looking at those queries. All 3
  refusals are queries the in-memory engine answers correctly. No store gave a wrong answer to
  a query the in-memory engine got right, apart from different picks among `ORDER BY` ties.
- The in-memory numbers are from an earlier run of 0.2.0a4 on the same laptop, and load on the
  machine was not controlled. Treat the times as indicative.

## Limits

- `PlanBuilder` plans and `InferenceEngine` still need a `PropertyGraph`. To store inferred
  relationships, materialize them in memory and `load()` the result.
- An `Edge` returned by a query has its id, type and properties, but not `src` and `dst`.
- Dates must be in years 1–9999. Times, datetimes and durations cannot be stored yet.
- An unbounded path through a large graph with cycles can exhaust LadybugDB's memory. It raises
  an error; give the path an upper bound.
- LadybugDB's Windows wheel needs the OpenSSL 3 DLLs and does not include them. If loading it
  fails, call `os.add_dll_directory()` with a folder that has them first.
- Crash recovery and concurrent use are up to the database and were not tested here.
