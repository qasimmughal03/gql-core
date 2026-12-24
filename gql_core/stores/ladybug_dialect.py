"""Translate openCypher to LadybugDB's dialect, or refuse.

LadybugDB (the Kùzu fork) accepts text that looks like openCypher and sometimes gives it another
meaning without an error: a pattern can use one relationship twice, ``[:T*]`` repeats
relationships and stops at 30 hops, ``(a)-[:T]-(b)`` returns a self-loop twice, ``(n:A:B)`` means
A *or* B, ``substring`` counts from 1, and ``n.date = '2020-01-01'`` casts instead of being false. A translator that only fixed what fails
loudly would return wrong answers.

So this is an allow-list over GQL-Core's parse tree. A construct is passed through or rewritten
only if it was checked to mean the same thing; everything else raises
:class:`~gql_core.stores.base.UnsupportedByStore`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from lark import Token, Tree

from gql_core.query.directions import _node_info, _parse_tree, _rel_types, _text
from gql_core.stores.base import UnsupportedByStore

STORE = "LadybugDB"

# Grammar rules whose text means the same in LadybugDB once their children are translated.
_SAME = frozenset("""
    union_query clause unwind_clause alias order_by order_term direction skip limit
    pattern ident label_name map_lit map_entry value str_val single_str_val num_val true_val false_val null_val
    or_op xor_op and_op not_op eq_op neq_op lt_op lte_op gt_op gte_op is_null_op is_not_null_op
    starts_with_op ends_with_op contains_op regex_op in_op add_op sub_op mul_op div_op mod_op pow_op neg_op pos_op
    var_ref list_lit paren_expr param case_expr when_then quantifier_call where_clause with_clause return_clause
""".split())

_SAME_FUNCTIONS = frozenset("""
    count avg min max collect size abs sqrt sign coalesce range replace trim tolower toupper upper lower
    reverse date length nodes ceil floor
""".split())

_STRING = "string"
_KNOWN_ESCAPES = re.compile(r"\\[\\'\"nt]")


def _refuse(what: str, hint: str = "") -> UnsupportedByStore:
    return UnsupportedByStore(f"{STORE} store: {what} is not supported{'; ' + hint if hint else ''}")


def _nothing_known(label: str | None, prop: str) -> set[str]:
    return set()


@dataclass
class Facts:
    """What the translator may ask about the stored data. Relationship types are given as a list;
    an empty list means every type."""

    # Stored types of a property ('string', 'number', 'boolean', 'date', 'list') on a node label or
    # relationship type, or on all of them for None. Lets a comparison that would be cast be refused.
    property_types: Callable[[str | None, str], set[str]] = _nothing_known
    # No path without repeats is longer than this, so it is an exact bound for ``[:T*]``.
    relationship_count: Callable[[list[str]], int] | None = None
    has_self_loop: Callable[[list[str]], bool] = lambda types: False


@dataclass
class Translation:
    query: str
    columns: list[str] | None  # result column names as openCypher gives them; None for RETURN *
    changes: list[str] = field(default_factory=list)


def _trees(t: Tree) -> list[Tree]:
    return [c for c in t.children if isinstance(c, Tree)]


def _has_token(t: Tree, *types: str) -> bool:
    return any(isinstance(c, Token) and c.type in types for c in t.children)


class _Translator:
    def __init__(self, source: str, facts: Facts, param_types: dict[str, str]):
        self.src = source
        self.facts = facts
        self.param_types = param_types
        self.alias_types: dict[str, set[str]] = {}
        self.changes: list[str] = []
        self.rel_names: dict[int, str] = {}
        self.bound_rels: set[str] = set()
        self.var_labels: dict[str, set[str]] = {}
        self.fresh = 0
        self.has_star = False

    # ── plumbing ─────────────────────────────────────────────────────────────────────

    def note(self, change: str) -> None:
        if change not in self.changes:
            self.changes.append(change)

    def emit(self, t: Any) -> str:
        if isinstance(t, Token):
            return str(t)
        handler = getattr(self, f"_{t.data}", None)
        if handler is not None:
            return handler(t)
        if t.data in _SAME:
            return self.splice(t)
        raise _refuse(str(t.data).replace("_", " "))

    def splice(self, t: Tree) -> str:
        """The rule's source text with each child replaced by its translation."""
        out, pos = [], None
        for c in t.children:
            if isinstance(c, Tree) and c.meta.empty:
                continue
            start, end = (c.start_pos, c.end_pos) if isinstance(c, Token) else (c.meta.start_pos, c.meta.end_pos)
            if pos is not None:
                out.append(self.src[pos:start])
            out.append(self.emit(c))
            pos = end
        return "".join(out)

    def source(self, t: Tree) -> str:
        return self.src[t.meta.start_pos:t.meta.end_pos]

    # ── relationships ────────────────────────────────────────────────────────────────

    @staticmethod
    def _part(rel: Tree, name: str) -> Tree | None:
        return next((c for c in _trees(rel) if c.data == name), None)

    @staticmethod
    def _quantifier(rel: Tree) -> Tree | None:
        return next((c for c in _trees(rel) if str(c.data).startswith("q_")), None)

    def _uniqueness(self, patterns: list[Tree], *, exposed: bool) -> list[str]:
        """Conditions making the relationships of one MATCH pairwise different, naming anonymous
        relationships where a condition needs a name. ``exposed``: names are visible to WITH *."""
        rels = [c for p in patterns for c in _trees(p) if str(c.data).startswith("rel_")]
        conditions, seen = [], set()
        for r in rels:
            var = self._part(r, "edge_var")
            if var is None:
                continue
            name = _text(var)
            if name in seen or name in self.bound_rels:
                raise _refuse(f"matching the relationship variable `{name}` a second time")
            seen.add(name)
        for i, a in enumerate(rels):
            for b in rels[i + 1:]:
                ta, tb = set(_rel_types(a)), set(_rel_types(b))
                if ta and tb and not ta & tb:
                    continue  # different types: never the same relationship
                if self._quantifier(a) is not None or self._quantifier(b) is not None:
                    raise _refuse("a variable-length relationship next to another that can have the same type",
                                  "split the pattern or use different relationship types")
                conditions.append(f"id({self._rel_name(a, exposed)}) <> id({self._rel_name(b, exposed)})")
        if conditions:
            self.note("relationships of one MATCH kept distinct")
        self.bound_rels |= seen
        return conditions

    def _rel_name(self, rel: Tree, exposed: bool) -> str:
        var = self._part(rel, "edge_var")
        if var is not None:
            return self.splice(var)
        if id(rel) not in self.rel_names:
            if exposed and self.has_star:
                raise _refuse("`*` in WITH or RETURN together with unnamed relationships that must differ",
                              "list the columns")
            while f"gqlrel{self.fresh}" in self.src:
                self.fresh += 1
            self.rel_names[id(rel)] = f"gqlrel{self.fresh}"
            self.fresh += 1
        return self.rel_names[id(rel)]

    def _relationship(self, rel: Tree) -> str:
        kind = str(rel.data)
        if kind.startswith("rel_out"):
            left, right = "-[", "]->"
        elif kind.startswith("rel_in"):
            left, right = "<-[", "]-"
        else:
            left, right = "-[", "]-"
            if self.facts.has_self_loop(_rel_types(rel)):
                raise _refuse("an undirected match on a relationship type that has a self-loop",
                              "it would be returned twice; give the relationship a direction")
        var, quant, props = self._part(rel, "edge_var"), self._quantifier(rel), self._part(rel, "map_lit")
        name = self.splice(var) if var is not None else self.rel_names.get(id(rel), "")
        label = self._part(rel, "edge_label")
        types = "|".join(self.splice(c) for c in _trees(label) if c.data == "label_name") if label is not None else ""
        body = name + (f":{types}" if types else "")
        if quant is not None:
            if var is not None:
                raise _refuse("naming a variable-length relationship", "name the path instead: p = (a)-[:T*]->(b)")
            if props is not None:
                raise _refuse("a property filter on a variable-length relationship")
            body += self._bounds(quant, _rel_types(rel))
            self.note("variable-length path kept from repeating a relationship")
        if props is not None:
            self._check_map(props, None, set(_rel_types(rel)))
            body += " " + self.emit(props)
        return f"{left}{body}{right}"

    def _bounds(self, q: Tree, types: list[str]) -> str:
        n = [int(c) for c in q.children if isinstance(c, Token) and c.type == "INT"]
        kind = str(q.data)
        low = n[0] if kind in ("q_exactly", "q_range", "q_range_from") else 1
        high: int | str = n[-1] if kind in ("q_exactly", "q_range", "q_range_to") else ""
        if high == "" and self.facts.relationship_count is not None:
            high = max(low, self.facts.relationship_count(types))
        return f"* TRAIL {low}..{high}"

    _rel_out = _rel_in = _rel_undirected = _relationship
    _rel_out_anon = _rel_in_anon = _rel_undirected_anon = _relationship

    # ── nodes, MATCH and pattern predicates ──────────────────────────────────────────

    def _node_pat(self, t: Tree) -> str:
        var, labels = _node_info(t)
        if len(labels) > 1:
            raise _refuse("a node with several labels", "it stores one label per node")
        props = self._part(t, "map_lit")
        if props is not None:
            self._check_map(props, var, labels)
        return self.splice(t)

    def _match(self, t: Tree, *, exposed: bool = True) -> str:
        patterns = [c for c in _trees(t) if c.data == "pattern"]
        where = self._part(t, "where_clause")
        conditions = self._uniqueness(patterns, exposed=exposed)
        text = "MATCH " + ", ".join(self.emit(p) for p in patterns)
        if where is not None:
            own = self.emit(_trees(where)[-1])
            conditions.append(f"({own})" if conditions else own)
        return text + (" WHERE " + " AND ".join(conditions) if conditions else "")

    def _match_clause(self, t: Tree) -> str:
        return self._match(t)

    def _optional_match_clause(self, t: Tree) -> str:
        return "OPTIONAL " + self._match(t)

    def _exists(self, body: str) -> str:
        self.note("pattern test written as EXISTS { MATCH … }")
        return f"EXISTS {{ {body} }}"

    def _exists_subquery(self, t: Tree) -> str:
        saved = set(self.bound_rels)
        try:
            if self._part(t, "pattern") is not None:
                return self._exists(self._match(t, exposed=False))
            return f"EXISTS {{ {self.emit(_trees(t)[0])} }}"
        finally:
            self.bound_rels = saved

    def _pattern_predicate(self, t: Tree) -> str:
        saved = set(self.bound_rels)
        try:
            conditions = self._uniqueness([t], exposed=False)
            return self._exists(f"MATCH {self.splice(t)}" + (" WHERE " + " AND ".join(conditions) if conditions else ""))
        finally:
            self.bound_rels = saved

    # ── CALL { … UNION … } ───────────────────────────────────────────────────────────

    def _clause_query(self, t: Tree) -> str:
        clauses = [c.children[0] if c.data == "clause" else c for c in _trees(t)]
        outer = set(self.bound_rels)  # each side of a UNION has its own relationship variables
        out = []
        for i, c in enumerate(clauses):
            if c.data != "call_subquery":
                out.append(self.emit(c))
                continue
            following = clauses[i + 1] if i + 1 < len(clauses) else None
            if i != 0 or following is None:
                raise _refuse("a CALL { } subquery after another clause")
            out.append(self._union_as_exists(c, following))
        self.bound_rels = outer
        return " ".join(out)

    def _union_as_exists(self, call: Tree, following: Tree) -> str:
        """``CALL { MATCH P1 RETURN n UNION MATCH P2 RETURN n } WITH DISTINCT n`` is every n that
        matches P1 or P2, once. That holds only because DISTINCT n is all the outer query keeps."""
        refusal = _refuse("this CALL { } subquery",
                          "only MATCH … RETURN n UNION MATCH … RETURN n, followed by WITH DISTINCT n, is")
        items = [c for c in _trees(following) if c.data == "proj_item"]
        if (following.data not in ("with_clause", "return_clause") or not _has_token(following, "DISTINCT")
                or len(items) != 1 or len(_trees(items[0])) != 1 or _trees(items[0])[0].data != "var_ref"):
            raise refusal
        var = _text(items[0])
        tests, labels = [], None
        for branch in _trees(_trees(call)[0]):
            parts = [c.children[0] if c.data == "clause" else c for c in _trees(branch)]
            if [p.data for p in parts] != ["match_clause", "return_clause"]:
                raise refusal
            match, ret = parts
            if any(c.data in ("order_by", "skip", "limit") for c in _trees(ret)):
                raise refusal
            if not any(p.data == "proj_item" and len(_trees(p)) == 1 and _trees(p)[0].data == "var_ref"
                       and _text(p) == var for p in _trees(ret)):
                raise refusal
            found = set()
            for np in match.find_data("node_pat"):
                v, ls = _node_info(np)
                if v == var:
                    found |= ls
            if len(found) != 1 or (labels is not None and found != labels):
                raise refusal
            labels = found
            saved = set(self.bound_rels)
            tests.append(f"EXISTS {{ {self._match(match, exposed=False)} }}")
            self.bound_rels = saved
        self.note("CALL { … UNION … } written as EXISTS tests")
        return f"MATCH (`{var}`:`{next(iter(labels))}`) WHERE {' OR '.join(tests)}"

    # ── expressions ──────────────────────────────────────────────────────────────────

    def _prop_op(self, t: Tree) -> str:
        base, name = _trees(t)[0], _text(_trees(t)[-1])
        if base.data == "prop_op" or (base.data == "postfix_call" and _text(_trees(base)[0]).lower() == "date"):
            if name in ("year", "month", "day") and self.types_of(base) == {"date"}:
                self.note("date component written as date_part()")
                return f"date_part('{name}', {self.emit(base)})"
            raise _refuse(f"`.{name}` on this expression")
        return self.splice(t)

    def _label_check_op(self, t: Tree) -> str:
        base, label = _trees(t)[0], _text(_trees(t)[-1])
        if base.data != "var_ref":
            raise _refuse("a label test on an expression")
        return f"(label({self.emit(base)}) = '{label}')"

    def _postfix_call(self, t: Tree) -> str:
        callee, args = _trees(t)[0], _trees(t)[1:]
        name = _text(callee).lower()
        if name == "exists" and len(args) == 1:
            inner = args[0]
            while inner.data == "paren_expr":
                inner = _trees(inner)[0]
            if inner.data == "pattern_predicate":
                return self.emit(inner)
        if callee.data == "var_ref":
            if name in ("labels", "type") and len(args) == 1:
                self.note(f"{name}() written with label()")
                return f"[label({self.emit(args[0])})]" if name == "labels" else f"label({self.emit(args[0])})"
            if name == "sum" and len(args) == 1:
                distinct = "DISTINCT " if _has_token(t, "DISTINCT") else ""
                return f"coalesce(sum({distinct}{self.emit(args[0])}), 0)"
            if name == "relationships" and len(args) == 1:
                return f"rels({self.emit(args[0])})"
            if name == "substring" and len(args) == 3:
                self.note("substring() start shifted to count from 1")
                s, start, n = (self.emit(a) for a in args)
                return f"substring({s}, ({start}) + 1, {n})"
            if name in _SAME_FUNCTIONS:
                return self.splice(t)
        raise _refuse(f"the function {self.source(callee)}()")

    def _string(self, t: Tree) -> str:
        text = self.splice(t)
        if "\\" in _KNOWN_ESCAPES.sub("", text):
            raise _refuse("this escape sequence in a string")
        return text

    _str_val = _single_str_val = _string

    # ── comparisons LadybugDB would answer by casting ────────────────────────────────

    def types_of(self, t: Any) -> set[str]:
        """The types an expression can have: 'string', 'number', 'boolean', 'date', 'list'.
        Empty if nothing is known about it."""
        if isinstance(t, Token):
            return set()
        kind = str(t.data)
        if kind in ("str_val", "single_str_val"):
            return {_STRING}
        if kind == "num_val":
            return {"number"}
        if kind in ("true_val", "false_val"):
            return {"boolean"}
        if kind in ("list_lit",):
            return {"list"}
        if kind in ("paren_expr", "value"):
            return self.types_of(_trees(t)[0])
        if kind == "param":
            known = self.param_types.get(_text(t).lstrip("$"))
            return {known} if known else set()
        if kind == "var_ref":
            return self.alias_types.get(_text(t), set())
        if kind == "postfix_call" and _text(_trees(t)[0]).lower() == "date":
            return {"date"}
        if kind == "prop_op" and _trees(t)[0].data == "var_ref":
            return self._property_types(_text(_trees(t)[0]), _text(_trees(t)[-1]))
        return set()

    def _property_types(self, var: str | None, prop: str) -> set[str]:
        labels = self.var_labels.get(var or "") or {None}
        return set().union(*(self.facts.property_types(lbl, prop) for lbl in labels))

    def _proj_item(self, t: Tree) -> str:
        alias = self._part(t, "alias")
        if alias is not None:
            name, types = _text(_trees(alias)[0]), self.types_of(_trees(t)[0])
            self.alias_types[name] = self.alias_types.get(name, set()) | types
        return self.splice(t)

    @staticmethod
    def _check_types(a: set[str], b: set[str]) -> None:
        clash = next(((x, y) for x in sorted(a) for y in sorted(b) if x != y), None)
        if clash:
            hint = "write date('YYYY-MM-DD')" if set(clash) == {"date", _STRING} else ""
            raise _refuse(f"comparing a {clash[0]} with a {clash[1]}", hint)

    def _check_map(self, m: Tree, var: str | None, labels: set[str] | None = None) -> None:
        for entry in (c for c in _trees(m) if c.data == "map_entry"):
            key = _text(entry.children[0]).strip('"')
            saved = self.var_labels.get(var or "")
            if labels:
                self.var_labels[var or ""] = set(labels)
            stored = self._property_types(var, key)
            if saved is None:
                self.var_labels.pop(var or "", None)
            else:
                self.var_labels[var or ""] = saved
            self._check_types(stored, self.types_of(_trees(entry)[-1]))

    def _comparison(self, t: Tree) -> str:
        a, b = _trees(t)[0], _trees(t)[-1]
        self._check_types(self.types_of(a), self.types_of(b))
        return self.splice(t)

    _eq_op = _neq_op = _lt_op = _lte_op = _gt_op = _gte_op = _comparison

    def _in_op(self, t: Tree) -> str:
        a, b = _trees(t)[0], _trees(t)[-1]
        if b.data == "list_lit":
            for item in _trees(b):
                self._check_types(self.types_of(a), self.types_of(item))
        return self.splice(t)

    # ── entry point ──────────────────────────────────────────────────────────────────

    def run(self, tree: Tree) -> Translation:
        for np in tree.find_data("node_pat"):
            var, labels = _node_info(np)
            if var and labels:
                self.var_labels.setdefault(var, set()).update(labels)
        for rel in tree.find_pred(lambda t: str(t.data).startswith("rel_")):
            var = self._part(rel, "edge_var")
            if var is not None and _rel_types(rel):
                self.var_labels.setdefault(_text(var), set()).update(_rel_types(rel))
        self.has_star = any(_has_token(t, "STAR") for t in tree.find_pred(
            lambda t: t.data in ("with_clause", "return_clause")))
        first = _trees(tree)[0]
        final = [c for c in tree.find_data("return_clause") if any(
            c is x or (x.data == "clause" and c is x.children[0]) for x in _trees(first))]
        columns = None
        if final and not _has_token(final[-1], "STAR"):
            columns = []
            for item in (c for c in _trees(final[-1]) if c.data == "proj_item"):
                alias = self._part(item, "alias")
                columns.append(_text(_trees(alias)[0]) if alias is not None else self.source(item))
        return Translation(self.emit(tree), columns, self.changes)


def translate(source: str, facts: Facts | None = None, param_types: dict[str, str] | None = None) -> Translation:
    """Translate one openCypher read query.

    Without ``facts`` the differences that depend on the stored data cannot be detected; the store
    always passes them. ``param_types`` gives the types of query parameters, named as in ``Facts``.
    """
    return _Translator(source, facts or Facts(), param_types or {}).run(_parse_tree(source))
