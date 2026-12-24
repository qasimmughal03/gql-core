"""Graph stores: the same queries must give the same answers as the in-memory engine.

The Relate and LadybugDB tests are skipped when the package is not installed (or, for LadybugDB on
Windows, when its OpenSSL DLLs are missing; set GQL_CORE_TEST_DLL_DIR to a folder that has them).
"""

from __future__ import annotations

import datetime as dt
import os
import sys

import pytest

from gql_core import Edge, Node, PropertyGraph, ask, run
from gql_core.nl import repair_query, value_hints
from gql_core.stores import LadybugStore, RelateStore, StoreError, UnsupportedByStore
from gql_core.stores.base import from_store
from gql_core.stores.ladybug_dialect import translate

if sys.platform == "win32" and os.environ.get("GQL_CORE_TEST_DLL_DIR"):
    os.add_dll_directory(os.environ["GQL_CORE_TEST_DLL_DIR"])


def make_graph() -> PropertyGraph:
    """Two-way, parallel, self-loop and shared-target relationships, nulls, and a 40-hop chain."""
    g = PropertyGraph()
    people = [("ann", 34, dt.date(1990, 5, 1), ["x", "y"]), ("bob", 51, dt.date(1973, 1, 9), []),
              ("cat", None, None, None), ("dan", 34, dt.date(1990, 12, 31), ["y"])]
    for name, age, born, tags in people:
        g.add_node(Node(name, "Person", {"name": name, "age": age, "born": from_store(born), "tags": tags, "ok": age == 34}))
    for name in ("acme", "zeta"):
        g.add_node(Node(name, "Company", {"name": name, "size": 1.5}))
    rels = [("KNOWS", "ann", "bob"), ("KNOWS", "bob", "ann"), ("KNOWS", "bob", "cat"), ("KNOWS", "bob", "cat"),
            ("KNOWS", "dan", "ann"), ("RATES", "dan", "dan"), ("RATES", "ann", "dan"), ("WORKS_AT", "ann", "acme"), ("WORKS_AT", "bob", "acme"),
            ("WORKS_AT", "dan", "zeta"), ("LIKES", "ann", "bob"), ("LIKES", "cat", "acme")]
    # RATES has a self-loop
    for i, (t, a, b) in enumerate(rels):
        g.add_edge(Edge(f"r{i}", t, a, b, {"since": 2000 + i}))
    for i in range(41):
        g.add_node(Node(f"s{i}", "Step", {"i": i}))
    for i in range(40):
        g.add_edge(Edge(f"n{i}", "NEXT", f"s{i}", f"s{i + 1}", {}))
    return g


GRAPH = make_graph()


@pytest.fixture(scope="module", params=["relate", "ladybug"])
def store(request):
    pytest.importorskip(request.param)
    try:
        s = {"relate": RelateStore, "ladybug": LadybugStore}[request.param]()
    except ImportError as exc:
        pytest.skip(str(exc))
    s.load(GRAPH)
    yield s
    s.close()


@pytest.fixture(scope="module")
def ladybug():
    pytest.importorskip("ladybug")
    try:
        s = LadybugStore()
    except ImportError as exc:
        pytest.skip(str(exc))
    s.load(GRAPH)
    yield s
    s.close()


QUERIES = [
    # relationship uniqueness within one MATCH
    "MATCH (a:Person)-[:WORKS_AT]->(c)<-[:WORKS_AT]-(b) RETURN a.name, b.name",
    "MATCH (a)-[:KNOWS]->(b)-[:KNOWS]->(c) RETURN a.name, b.name, c.name",
    "MATCH (a)-[:KNOWS]-(b)-[:KNOWS]-(c) RETURN a.name, b.name, c.name",
    "MATCH (a:Person)-->(x), (b:Person)-->(x) RETURN a.name, b.name, x.name",
    "MATCH (a)-[r1:KNOWS]->(b), (a)-[r2:KNOWS|LIKES]->(b) RETURN a.name, b.name, r1.since, r2.since",
    "MATCH (a)-[:RATES]->(b), (b)-[:RATES]->(c), (c)-[:RATES]->(a) RETURN a.name, b.name, c.name",
    "MATCH (a:Person)-[:KNOWS]->(b) MATCH (c:Person)-[:KNOWS]->(b) RETURN a.name, c.name",
    "MATCH (a:Person)-[:WORKS_AT]->(c)<-[:WORKS_AT]-(b) WHERE a.age > 100 OR b.age = 51 RETURN a.name, b.name",
    "MATCH (a:Person) OPTIONAL MATCH (a)-[:WORKS_AT]->(c)<-[:WORKS_AT]-(b) RETURN a.name, b.name",
    # variable-length paths
    "MATCH (a:Person {name: 'ann'})-[:KNOWS*1..4]->(b) RETURN b.name",
    "MATCH (a:Person)-[:KNOWS*]->(b) RETURN a.name, b.name",
    "MATCH (a:Person)-[:KNOWS*0..1]->(b) RETURN a.name, b.name",
    "MATCH (a:Person)-[:KNOWS*2]->(b) RETURN a.name, b.name",
    "MATCH (a:Person)-[:KNOWS*2..]->(b) RETURN a.name, b.name",
    "MATCH (a:Person)-[:KNOWS*..2]-(b) RETURN a.name, b.name",
    "MATCH (a:Step {i: 0})-[:NEXT*]->(b) RETURN count(*) AS n",
    "MATCH p = (a:Step {i: 0})-[:NEXT*3]->(b) RETURN length(p) AS l, b.i AS i",
    "MATCH (a:Person)-[:KNOWS*1..2]->(b)-[:WORKS_AT]->(c) RETURN a.name, c.name",
    "MATCH (a:Person)-[:RATES*]->(b) RETURN a.name, b.name",
    "MATCH (a:Person)-[:RATES]->(b) RETURN a.name, b.name",
    # pattern predicates and EXISTS, in every spelling
    "MATCH (a:Person) WHERE (a)-[:WORKS_AT]->() RETURN a.name",
    "MATCH (a:Person) WHERE NOT (a)-[:LIKES]->(:Company) RETURN a.name",
    "MATCH (a:Person) WHERE exists((a)-[:LIKES]->()) RETURN a.name",
    "MATCH (a:Person) WHERE EXISTS { (a)-[:LIKES]->(:Person) } RETURN a.name",
    "MATCH (a:Person) WHERE EXISTS { MATCH (a)-[:LIKES]->(x) WHERE x.name = 'bob' } RETURN a.name",
    "MATCH (a:Person) WHERE EXISTS { (a)-[:KNOWS]->(x) WHERE x.age > 40 } OR a.age IS NULL RETURN a.name",
    "MATCH (a:Person) WHERE (a)-[:WORKS_AT]->()<-[:WORKS_AT]-() RETURN a.name",
    "MATCH (a:Person) WHERE EXISTS { (a)-[:WORKS_AT]->()<-[:WORKS_AT]-() } RETURN a.name",
    "MATCH (a)-[:KNOWS]->(b) WHERE (a)-[:KNOWS]->(b) RETURN a.name, b.name",
    # CALL { … UNION … } WITH DISTINCT
    "CALL { MATCH (n:Person)-[:WORKS_AT]->(m:Company {name: 'acme'}) RETURN n, m UNION "
    "MATCH (n:Person)-[:LIKES]->(m:Company) RETURN n, m } WITH DISTINCT n RETURN count(n)",
    "CALL { MATCH (n:Person)-[:KNOWS]->()<-[:KNOWS]-(m) RETURN n UNION MATCH (n:Person) WHERE n.age = 51 RETURN n } "
    "WITH DISTINCT n WHERE n.age > 1 RETURN n.name",
    # both sides of a UNION may use one relationship name
    "MATCH (a)-[r:LIKES]->() RETURN a.name AS n UNION MATCH (a)-[r:KNOWS]->() RETURN a.name AS n",
    # aggregation, nulls, ordering, paging
    "MATCH (a:Person) RETURN count(*), count(a.age), avg(a.age), min(a.age), max(a.age), sum(a.age)",
    "MATCH (a:Person)-[:KNOWS]->(b) RETURN a.name, count(b) AS n, count(DISTINCT b) AS d ORDER BY n DESC, a.name",
    "MATCH (a:Person) RETURN a.name ORDER BY a.age DESC, a.name",
    "MATCH (a:Person) RETURN a.name ORDER BY a.age, a.name SKIP 1 LIMIT 2",
    "MATCH (a:Person) RETURN DISTINCT a.age",
    "MATCH (a:Person) WITH a ORDER BY a.name DESC LIMIT 2 RETURN a.name",
    "MATCH (a:Person)-[r:KNOWS]->() WITH a, count(r) AS n WHERE n > 1 RETURN a.name, n",
    "MATCH (a:Person) WHERE a.age <> 34 RETURN a.name",
    "MATCH (a:Person) WHERE NOT a.age = 34 RETURN a.name",
    # dates, functions, labels, types
    "MATCH (a:Person) WHERE a.born.year = 1990 RETURN a.name, a.born.month, a.born.day, a.born",
    "MATCH (a:Person) WHERE a.born > date('1980-01-01') RETURN a.name",
    "MATCH (a:Person) RETURN a.name, labels(a)",
    "MATCH (:Person {name: 'ann'})-[r]->(x) RETURN type(r), r.since",
    "MATCH (x) WHERE x:Company RETURN x.name, x.size",
    "MATCH (a:Person) RETURN toUpper(a.name), size(a.name), substring(a.name, 1, 2), coalesce(a.age, 0)",
    "MATCH (a:Person) UNWIND a.tags AS t RETURN a.name, t",
    "MATCH (a:Person) RETURN CASE WHEN a.age > 40 THEN 'old' WHEN a.age IS NULL THEN '?' ELSE 'young' END AS c",
    "MATCH (a:Person) WHERE a.name STARTS WITH 'a' XOR a.name CONTAINS 'o' RETURN a.name",
    'MATCH (a:Person) WHERE a.name IN ["ann", "cat"] AND a.ok = false RETURN a.name',
    "MATCH (a:Person) RETURN a.age / 5, a.age % 5, a.age * 1.5, -a.age",
    "MATCH (a:Person {name: 'ann'})-[r:LIKES]->(b) RETURN a, b.name",
]


# Correct answers that are empty: each would need one relationship twice.
EMPTY = {"MATCH (a)-[:RATES]->(b), (b)-[:RATES]->(c), (c)-[:RATES]->(a) RETURN a.name, b.name, c.name"}


def rows(result, ordered: bool) -> list[str]:
    def show(v):
        if isinstance(v, (Node, Edge)):
            return sorted((k, str(x)) for k, x in v.props.items() if x is not None)
        return str(v)
    out = [repr([(k, show(v)) for k, v in r.items()]) for r in result]
    return out if ordered else sorted(out)


@pytest.mark.parametrize("query", QUERIES)
def test_same_answer_as_the_in_memory_engine(store, query):
    ordered = "ORDER BY" in query and "WITH a ORDER BY" not in query
    expected, got = run(query, GRAPH), run(query, store)
    assert bool(expected) != (query in EMPTY), "a query that returns nothing by accident proves little"
    assert rows(got, ordered) == rows(expected, ordered)


# ── LadybugDB refuses what it would answer wrongly ────────────────────────────────────


@pytest.mark.parametrize("query, says", [
    ("MATCH (n:Person:Company) RETURN n.name", "several labels"),
    ("MATCH (a:Person) WHERE a.born = '1990-05-01' RETURN a.name", "date with a string"),
    ("MATCH (a:Person {born: '1990-05-01'}) RETURN a.name", "date with a string"),
    ("MATCH (a:Person) WHERE a.age = '34' RETURN a.name", "number with a string"),
    ("MATCH (a:Person) WHERE a.age IN ['34'] RETURN a.name", "number with a string"),
    ("MATCH (a:Person) WITH a, a.born AS d WHERE d > '1980' RETURN a.name", "date with a string"),
    ("MATCH (a:Person) RETURN a.tags[0]", "index op"),
    ("MATCH (a:Person) RETURN a.tags[1..]", "slice op"),
    ("MATCH (a:Person) RETURN round(a.age)", "round()"),
    ("MATCH (a:Person) RETURN [(a)-[:KNOWS]->(b) | b.name]", "pattern comprehension"),
    ("MATCH (a)-[:KNOWS*1..2]->(b)-[:KNOWS]->(c) RETURN a.name", "variable-length"),
    ("MATCH (a)-[r:KNOWS*1..2]->(b) RETURN r", "variable-length"),
    ("MATCH (a:Person)-[:KNOWS]->()-[:KNOWS]->(c) RETURN *", "list the columns"),
    ("MATCH (a:Person) CALL { WITH a MATCH (a)-[:KNOWS]->(b) RETURN count(b) AS c } RETURN a.name, c", "CALL { }"),
    ("MATCH (a:Person)-[:RATES]-(b) RETURN a.name", "self-loop"),
    ("MATCH (a:Person)--(b) RETURN a.name", "self-loop"),
    ("CREATE (:Person {name: 'eve'})", "read-only"),
])
def test_ladybug_refuses_instead_of_guessing(ladybug, query, says):
    with pytest.raises(UnsupportedByStore) as err:
        run(query, ladybug)
    assert says in str(err.value)


def test_ladybug_checks_parameter_types(ladybug):
    q = "MATCH (a:Person) WHERE a.born = $d RETURN a.name"
    assert ladybug.query(q, {"d": dt.date(1990, 5, 1)}) == [{"a.name": "ann"}]
    with pytest.raises(UnsupportedByStore, match="date with a string"):
        ladybug.query(q, {"d": "1990-05-01"})


def test_translation_is_plain_text_and_reports_its_changes():
    t = translate("MATCH (a:P)-[:T]->(x)<-[:T]-(b) WHERE a.k = 1 OR b.k = 2 RETURN b.k")
    assert t.query == ("MATCH (a:P)-[gqlrel0:T]->(x)<-[gqlrel1:T]-(b) "
                       "WHERE id(gqlrel0) <> id(gqlrel1) AND (a.k = 1 OR b.k = 2) RETURN b.k")
    assert t.columns == ["b.k"] and t.changes == ["relationships of one MATCH kept distinct"]
    same = "MATCH (a:P)-[:T]->(b) WHERE a.k = 1 RETURN b.k AS k ORDER BY k LIMIT 3"
    assert translate(same).query == same and translate(same).changes == []


# ── loading, persistence and the natural-language layer ───────────────────────────────


def test_parameters(store):
    assert store.query("MATCH (a:Person {name: $n}) RETURN a.age AS age", {"n": "bob"}) == [{"age": 51}]


def test_nodes_and_relationships_come_back_as_gql_core_objects(store):
    row = run("MATCH (a:Person {name: 'ann'})-[r:LIKES]->(b) RETURN a, r, labels(b) AS l", store)[0]
    assert isinstance(row["a"], Node) and row["a"].id == "ann" and row["a"].props["age"] == 34
    assert isinstance(row["r"], Edge) and row["r"].id == "r10" and row["r"].props == {"since": 2010}
    assert row["l"] == ["Person"]


@pytest.mark.parametrize("cls, module", [(RelateStore, "relate"), (LadybugStore, "ladybug")])
def test_data_survives_closing_and_can_grow(cls, module, tmp_path):
    pytest.importorskip(module)
    path = tmp_path / "graph.db"
    try:
        s = cls(path)
    except ImportError as exc:
        pytest.skip(str(exc))
    with s:
        s.load(GRAPH)
    with cls(path) as s:
        assert run("MATCH (n) RETURN count(n) AS n", s) == [{"n": len(GRAPH._nodes)}]
        s.add([Node("eve", "Person", {"name": "eve", "city": "Rome"}), Node("p1", "Pet", {"name": "Rex"})],
              [Edge("x1", "KNOWS", "eve", "ann", {"note": "new"}), Edge("x2", "LIKES", "ann", "p1", {})])
        assert run("MATCH (a {city: 'Rome'})-[r:KNOWS]->(b) RETURN b.name, r.note", s) == [
            {"b.name": "ann", "r.note": "new"}]
        assert ("LIKES", "Person", "Pet") in s.triples() and "city" in s.node_properties()["Person"]


@pytest.mark.parametrize("nodes, edges, says", [
    ([Node("ann", "Person", {})], [], "already stored"),
    ([Node("n1", "Person", {}), Node("n1", "Person", {})], [], "twice"),
    ([Node("n1", "Person", {})], [Edge("z", "KNOWS", "n1", "ghost", {})], "does not exist"),
    ([Node("n1", "Person", {"x": object()})], [], "cannot be stored"),
    ([Node("n1", "Bad`Label", {})], [], "cannot be used"),
])
def test_bad_data_is_rejected_before_anything_is_written(store, nodes, edges, says):
    before = run("MATCH (n) RETURN count(n) AS n", store)
    with pytest.raises(StoreError, match=says):
        store.add(nodes, edges)
    assert run("MATCH (n) RETURN count(n) AS n", store) == before


def test_ladybug_needs_one_type_per_property(ladybug):
    with pytest.raises(StoreError, match="different types"):
        ladybug.add([Node("m1", "Mix", {"v": 1}), Node("m2", "Mix", {"v": "one"})])
    with pytest.raises(StoreError, match="stored as INT64"):
        ladybug.add([Node("m3", "Person", {"age": "old"})])
    with pytest.raises(UnsupportedByStore, match="several labels"):
        ladybug.add([Node("m4", "A", {}, ("A", "B"))])
    assert "Mix" not in ladybug.node_properties()


def test_repair_and_hints_read_the_store(store):
    assert store.triples() == {("KNOWS", "Person", "Person"), ("WORKS_AT", "Person", "Company"),
                               ("LIKES", "Person", "Person"), ("LIKES", "Person", "Company"), ("RATES", "Person", "Person"),
                               ("NEXT", "Step", "Step")}
    in_memory = [line for line in value_hints(GRAPH).splitlines() if not line.startswith("Person.born")]
    assert value_hints(store).splitlines() == in_memory  # the stores know a date is not a string
    fixed = repair_query("MATCH (c:Company {name: 'ACME'})-[:WORKS_AT]->(p:Person) RETURN p.name", store)
    assert fixed.query == "MATCH (c:Company {name: 'acme'})<-[:WORKS_AT]-(p:Person) RETURN p.name"


def test_ask_retries_with_the_stores_own_error(ladybug):
    prompts = []

    def model(prompt: str) -> str:
        prompts.append(prompt)
        date = "date('1990-05-01')" if len(prompts) > 1 else "'1990-05-01'"
        return f"MATCH (p:Person) WHERE p.born = {date} RETURN p.name AS name"

    out = ask(ladybug, "Who was born on 1 May 1990?", client=model, explain=True)
    assert out["results"] == [{"name": "ann"}] and len(out["attempts"]) == 2
    assert "write date('YYYY-MM-DD')" in prompts[1]


def test_operations_that_need_python_objects_say_so(store):
    with pytest.raises(AttributeError, match="needs a PropertyGraph"):
        store.get_node("ann")


def test_relate_loads_in_several_commits_and_says_what_a_failure_left(monkeypatch):
    pytest.importorskip("relate")
    from gql_core.stores import relate as module

    monkeypatch.setattr(module, "_BATCH", 5)
    monkeypatch.setattr(module, "_COMMIT", 10)
    with RelateStore() as s:
        s.load(GRAPH)
        assert run("MATCH (n) RETURN count(n) AS n", s) == [{"n": len(GRAPH._nodes)}]
        assert run("MATCH ()-[r]->() RETURN count(r) AS n", s) == [{"n": len(GRAPH._edges)}]
    with RelateStore() as s:
        execute, calls = s._execute, []

        def failing(source, params=None):
            calls.append(source)
            if sum(c.startswith("UNWIND $rows") for c in calls) == 4:
                raise StoreError("disk full")
            return execute(source, params)

        monkeypatch.setattr(s, "_execute", failing)
        with pytest.raises(StoreError, match="disk full .10 of"):
            s.add([Node(f"n{i}", "N", {}) for i in range(40)])
        assert execute("MATCH (n) RETURN count(n) AS n") == [{"n": 10}]
