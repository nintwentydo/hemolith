"""The generator and the SQL translator: that they notice mistakes, and don't make up any."""
import contextlib
import io
import itertools
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from fractions import Fraction
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from conformance import generate, mutants
from conformance.compare import Loose, right_in_another_order, rows_fit
from conformance.databases import SQLite, tables_from
from conformance.generate import Case, Checks, Different, Maker, as_question, features, read_back, shrink, write
from conformance.reader import Reader, known_codes
from conformance.reference import check, evaluate, text as t
from conformance.reference.evaluate import Ranked
from conformance.tests.liar import LIES, TRUE
from conformance.to_sql import Disagree, Skip, translate

ROWS = {
    "Shop": [{"id": generate.row_id(1), "name": "B", "cost": 5, "parent": None},
             {"id": generate.row_id(2), "name": "a", "cost": None, "parent": generate.row_id(1)},
             {"id": generate.row_id(3), "name": "\U0001f600", "cost": -2, "parent": generate.row_id(3)}],
    "Trip": [{"id": generate.row_id(4), "src": generate.row_id(1), "dst": generate.row_id(2), "toll": 3},
             {"id": generate.row_id(5), "src": generate.row_id(2), "dst": generate.row_id(1), "toll": 0},
             {"id": generate.row_id(6), "src": generate.row_id(1), "dst": generate.row_id(2), "toll": 1}],
}
SCHEMA = """create table Shop (name text, cost int optional, parent references Shop inverse kids optional);
create table Trip (src references Shop inverse leaves, dst references Shop inverse arrives, toll int check (toll >= 0), from src to dst)"""


def case(text, params=None, schema=SCHEMA, rows=ROWS):
    return Case(tuple(t.parse(schema)), rows, tuple(t.parse(text)), params or {})


def sql(text, params=None, dialect="sqlite", schema=SCHEMA, **facts):
    return translate(text, params or {}, tables_from(schema), dialect, **facts)


class Translating(unittest.TestCase):
    """SQL is worked out here by hand, so a mistake shared with the evaluator shows."""

    def ask(self, text, params=None):
        engine = SQLite()
        self.addCleanup(engine.close)
        engine.load("x", tables_from(SCHEMA), ROWS)
        query = sql(text, params)
        self.assertTrue(all(engine.run(one)[0][0] == 1 for one in query.ones))
        return [tuple(r) for r in engine.run(query.sql)]

    def test_adding_up_nothing_is_zero_and_a_missing_value_is_not_a_row(self):
        self.assertEqual(self.ask("select sum(cost) as a, count(cost) as b, count(*) as c, max(cost) as d from Shop where cost > 9"),
                         [(0, 0, 0, None)])
        self.assertEqual(self.ask("select sum(cost) as a, count(cost) as b, count(*) as c from Shop"), [(3, 2, 3)])

    def test_missing_values_go_last_both_ways(self):
        self.assertEqual(self.ask("select cost from Shop order by cost"), [(-2,), (5,), (None,)])
        self.assertEqual(self.ask("select cost from Shop order by cost desc"), [(5,), (-2,), (None,)])

    def test_text_sorts_by_code_point(self):
        self.assertEqual(self.ask("select name from Shop order by name"), [("B",), ("a",), ("\U0001f600",)])

    def test_a_total_that_only_uses_the_row_outside_still_counts_the_rows_inside(self):
        self.assertEqual(self.ask("select count(s.cost from Trip) as a from Shop as s order by name"), [(3,), (0,), (3,)])

    def test_counting_different_rows_counts_each_once(self):
        # Shops 1 and 2 have three trips between them. Shop 3 has none.
        schema = SCHEMA.replace("from src to dst)", "between src and dst inverse near)").replace("src references Shop inverse leaves", "src references Shop").replace(
            "dst references Shop inverse arrives", "dst references Shop")
        engine = SQLite()
        self.addCleanup(engine.close)
        engine.load("x", tables_from(schema), ROWS)
        query = sql("select count(near) as a, count(distinct near) as b, count(distinct near as n where n.cost > 0) as c, count(distinct Trip) as d "
                    "from Shop order by name", schema=schema)
        self.assertEqual([tuple(r) for r in engine.run(query.sql)], [(3, 1, 0, 3), (3, 1, 1, 3), (0, 0, 0, 3)])

    def test_a_group_key_can_start_a_longer_sum(self):
        self.assertEqual(self.ask("select toll + toll + 1 as a, count(*) as n from Trip group by toll + toll order by a"), [(1, 1), (3, 1), (7, 1)])
        self.assertEqual(self.ask("select toll * 2 * count(*) as a from Trip group by toll * 2 order by a"), [(0,), (2,), (6,)])
        for text in ("select toll + 1 as a from Trip group by toll + 2", "select 1 + toll + 1 as a from Trip group by toll + 1"):
            with self.subTest(text), self.assertRaises(Disagree):
                sql(text)

    def test_a_group_key_can_start_a_longer_condition(self):
        """Only shop 2 has no cost and a parent. The brackets change nothing."""
        key = "cost is null and parent is not null"
        for longer in (f"{key} and count(*) > 0", f"({key}) and count(*) > 0", f"cost is null and (parent is not null and count(*) > 0)"):
            self.assertEqual(self.ask(f"select {longer} as x, count(*) as n from Shop group by {key} order by n"), [(1, 1), (0, 2)])
        with self.assertRaises(Disagree):
            sql(f"select parent is not null and cost is null and count(*) > 0 as x from Shop group by {key}")

    def test_a_key_is_the_same_whatever_its_inner_rows_are_called(self):
        """Shop 1 costs 5, shop 2 has no cost, and shop 3 costs -2. So there is a shop that costs 5, and none that costs 6."""
        here = "exists(Shop as {0} where {0}.cost = 5)"
        for word, row_2 in [("and", 1), ("or", 1)]:
            key = f"cost is null {word} " + here.format("q")
            for x in (here.format("p"), here.format("q"), "exists(Shop where cost = 5)"):
                for longer in (f"cost is null {word} {x} {word} count(*) > {'0' if word == 'and' else '9'}", f"cost is null {word} {x}"):
                    with self.subTest(longer):
                        found = self.ask(f"select {longer} as x, count(*) as n from Shop group by {key} order by n")
                        self.assertEqual(found, [(1, 1), (0, 2)] if word == "and" else [(1, 3)])
        sums = self.ask("select cost + count(Shop as p where p.cost = 5) + 1 as x from Shop where cost > -9 group by cost + count(Shop as q where q.cost = 5) order by x")
        self.assertEqual(sums, [(0,), (7,)])

    def test_another_row_inside_a_key_makes_another_key(self):
        """A trip has a field called src, so there `src` is that field, whatever the row around it is called."""
        for x, y in [("exists(Shop as p where p.cost = 5)", "exists(Shop as p where p.cost = 6)"),
                     ("exists(Shop as p where p.cost = 5)", "exists(Trip as p where p.toll = 5)"),
                     ("exists(Shop as src where exists(Trip where src.cost = 5))", "exists(Shop as q where exists(Trip where q.cost = 5))"),
                     ("exists(Shop as p where exists(Shop as q where p.cost = 5))", "exists(Shop as p where exists(Shop as q where q.cost = 5))"),
                     ("exists(Shop as p where exists(Shop as q where p.cost = 5))", "exists(Shop as q where exists(Shop as p where p.cost = 5))")]:
            for a, b in ((x, y), (y, x)):
                for more in ("", " and count(*) > 0"):
                    with self.subTest(a + more, key=b), self.assertRaises(Disagree):
                        sql(f"select cost is null and {a}{more} as x from Shop group by cost is null and {b}")
        found = self.ask("select cost is null and exists(Shop as p where exists(Trip where src.cost = 5)) and count(*) > 0 as x, count(*) as n "
                         "from Shop group by cost is null and exists(Shop as src where exists(Trip where src.cost = 5)) order by n")
        self.assertEqual(found, [(1, 1), (0, 2)])

    def test_an_index_and_a_typed_id_change_nothing(self):
        plain, more = tables_from(SCHEMA), tables_from(SCHEMA + "; create index on Shop (cost); create index by_toll on Trip (toll, src)")
        self.assertEqual(plain, more)
        for of in ("id", "parent", "parent.id"):        # Shop 1 is only the parent of 2.
            found = self.ask(f"select name from Shop where {of} = uuid '{generate.row_id(1).upper()}'")
            self.assertEqual(found, [("B",)] if of == "id" else [("a",)])
        lower, upper = generate.row_id(10), generate.row_id(10).upper()
        self.assertEqual(self.ask(f"select uuid '{upper}' as x, uuid '{upper}' = uuid '{lower}' as same from Shop limit 1"), [(lower, 1)])
        self.assertEqual(sql(f"select uuid '{upper}' as x from Shop").types, ("id",))

    def test_routes(self):
        self.assertEqual(self.ask("select start.name as a, end.name as b, hops from reachable(Trip) order by a, b"),
                         [("B", "B", 2), ("B", "a", 1), ("a", "B", 1), ("a", "a", 2)])
        self.assertEqual(self.ask("select count(*) as n from paths(Trip, 2)"), [(4,)])
        self.assertEqual(self.ask("select sum(toll from edges) as cost from cheapest(Trip, toll) order by start.name, end.name"),
                         [(1,), (1,), (0,), (1,)])

    def test_one_is_checked_with_a_query_of_its_own(self):
        self.assertEqual(self.ask("select one(Shop where name = $n).cost as c from Trip limit 1", {"n": "B"}), [(5,)])
        self.assertFalse(sql("select one(Shop where name = 'B').cost as c from Trip").late)
        self.assertTrue(sql("select one(Shop where id = u.src.id).cost as c from Trip as u").late)

    def test_it_skips_what_sql_answers_differently(self):
        decimals = "create table Item (price decimal(2), rate float)"
        for text, schema, dialect in [
                ("select price from Item", decimals, "sqlite"), ("select count(*) as n from Item where 1.5 is null", decimals, "sqlite"),
                ("select sum(rate) as a from Item", decimals, "postgres"), ("select '\0' as a from Shop", SCHEMA, "postgres"),
                ("update Shop set cost = 1 where cost = 2", SCHEMA, "sqlite"), ("select id from Shop; select id from Shop", SCHEMA, "sqlite")]:
            with self.subTest(text), self.assertRaises(Skip):
                sql(text, dialect=dialect, schema=schema)

    def test_it_disagrees_with_a_request_that_should_have_been_refused(self):
        for text in ["select nothing from Shop", "select name from Shop group by cost", "select parent from Shop",
                     "select id from Shop where cost", "select id from Shop where cost = name", "select id from Shop where count(*) = 1"]:
            with self.subTest(text), self.assertRaises(Disagree):
                sql(text)

    def test_it_disagrees_with_an_id_that_should_have_been_refused(self):
        schema = SCHEMA + "; create table Note (n int); create table Pin (what references Shop | Trip optional, shop references Shop optional)"
        id = generate.row_id(1)
        good = {"table": "Shop", "id": id}
        for text, value in [("what = $x", good), ("$x = shop", good), ("what.id = $x", good), ("shop.id = $x", good), ("$x is null", good), ("shop = $x", id),
                            ("shop.id = $x", id.upper()), ("shop = $x", None), ("shop = one(Trip).src", None), ("shop.id = one(Trip).src.id", None),
                            (f"shop.id = uuid '{id}'", None), (f"uuid '{id}' < shop.id", None), ("shop.id < one(Shop).id", None)]:
            sql(f"select shop.id from Pin where {text}", {"x": value}, schema=schema)
        for text, value in [("what = $x", id), ("$x = what", id), (f"what = '{id}'", None), (f"what = uuid '{id}'", None), ("what.id = $x", id),
                            ("what = $x", {**good, "n": 1}), ("shop = $x", {"id": id}), ("what.id = $x", {**good, "table": None}),
                            ("shop.id = $x", {**good, "id": 1}), ("what = $x", {**good, "table": "shop"}), ("what = $x", ["Shop", id]),
                            ("shop = $x", {**good, "id": id.replace("-7", "-4")}), ("shop = $x", "5"), ("shop.id = $x", id + "0"), ("what = $x", {**good, "table": ["Shop"]}),
                            ("$x is null", {**good, "table": "Nothing"}), ("$x is null", {**good, "id": "x"}), ("$x = $x", good), ("$x < what.id", good),
                            ("shop.id = one(Trip).id", None), ("shop.id < one(Trip).id", None), ("shop = one(Trip).id", None),
                            ("what.id = one(Note).id", None), (f"what.id = uuid '{id}'", None),
                            ("shop.id = uuid '019b0000-0000-4000-8000-000000000001'", None), ("uuid '5' = uuid '5'", None)]:
            with self.subTest(text, value=value), self.assertRaises(Disagree):
                sql(f"select shop.id from Pin where {text}", {"x": value}, schema=schema)

    def test_a_heading_already_has_its_type(self):
        schema = SCHEMA + "; create table Pin (n int, what references Shop | Trip)"
        params = {"x": {"table": "Shop", "id": generate.row_id(1)}}
        engine = SQLite()
        self.addCleanup(engine.close)
        engine.load("x", tables_from(schema), {**ROWS, "Pin": [
            {"id": generate.row_id(7), "n": 1, "what": params["x"]},
            {"id": generate.row_id(8), "n": 2, "what": {"table": "Trip", "id": generate.row_id(4)}}]})
        for text, wanted in [("select n, what.id as x from Pin order by x = $x, n", [2, 1]), ("select n, $x as x from Pin order by x = what.id, n", [2, 1]),
                             ("select n, $x as x from Pin order by x = $x, n desc", [2, 1])]:
            with self.subTest(text):
                self.assertEqual([r[0] for r in engine.run(sql(text, params, schema=schema).sql)], wanted)
        for text in ["select n, $x as x from Pin order by x = one(Shop)", "select n, '5' as x from Pin order by x = n"]:
            with self.subTest(text), self.assertRaises(Disagree):
                sql(text, params, schema=schema)


class Making(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = [c for seed in (1, 2, 3, 4, 5) for c in cls.make(seed)]

    @staticmethod
    def make(seed):
        maker = Maker(seed)
        for n in range(120):
            if n % 8 == 0:
                tables, rows = maker.data()
            yield Case(tables, rows, maker.request(), maker.params)

    def test_a_seed_gives_the_same_cases(self):
        again = Maker(1)
        tables, rows = again.data()
        self.assertEqual((tables, rows, again.request()), (self.cases[0].tables, self.cases[0].rows, self.cases[0].request))

    def test_every_request_reads_back_as_it_was_written(self):
        for c in self.cases:
            read_back(c)

    def test_the_rows_hold_the_awkward_things(self):
        found = Counter()
        for c in self.cases[::8]:
            model = tables_from(c.schema)
            for name, rows in c.rows.items():
                found["an empty table"] += not rows
                links = Counter(json.dumps([r.get("src"), r.get("dst")]) for r in rows if "src" in r)
                found["parallel links"] += any(n > 1 for n in links.values())
                found["a link to itself"] += any("src" in r and r["src"] == r["dst"] for r in rows)
                for row in rows:
                    for f, (kind, details) in model[name].fields.items():
                        v = row[f]
                        found["missing"] += v is None
                        found["a row pointing at itself"] += kind == "row" and v == row["id"]
                        found["zero"] += kind == "int" and v == 0
                        found["negative"] += kind == "int" and int(v or 0) < 0
                        found["an end of int"] += kind == "int" and abs(int(v or 0)) >= 2**63 - 1
                        found["NUL"] += kind == "text" and "\0" in (v or "")
                        found["past UTF-16"] += kind == "text" and (v or "") > "\uffff"
                        found["combining"] += v == "e\u0301"
        for what in ["an empty table", "parallel links", "a link to itself", "missing", "a row pointing at itself", "zero", "negative",
                     "an end of int", "NUL", "past UTF-16", "combining"]:
            self.assertGreater(found[what], 0, what)

    def test_most_answers_hold_something_and_few_are_refused(self):
        checks, refused, empty, answers = Checks(None), 0, 0, 0
        for c in self.cases:
            asked = checks.ask(c)
            refused += asked.code is not None
            if asked.answer:
                answers += 1
                empty += not asked.answer.rows.groups
        self.assertLess(refused, len(self.cases) * 0.35)
        self.assertLess(empty, answers * 0.5)

    def test_every_part_of_the_language_turns_up(self):
        used = set().union(*map(features, self.cases))
        self.assertEqual({"insert", "update", "delete", "update one", "delete one", "select", "where", "group", "having", "order", "limit",
                          "offset", "distinct", "alias", "from a table", "from reachable", "from paths", "from shortest", "from cheapest",
                          "nodes", "edges", "first", "last", "a dot", "is null", "$parameters", "and", "or", "not", "arithmetic", "negative",
                          "one(… from …)", "exists(… from …)", "list(… from …)", "count(… from …)", "sum(… from …)", "min(… from …)",
                          "max(… from …)", "avg(… from …)", "count(…)", "sum(…)", "min(…)", "max(…)", "avg(…)", "sum(all …)",
                          "count(distinct …)", "list(distinct …)", "order by in a list", "limit in a list",
                          "count(distinct rows …)", "group by an expression", "a check between fields", "int default", "decimal default",
                          "float default", "text default", "boolean default", "date default", "time default", "timestamp default",
                          "enum default", "json default", "bytes default", "date '…'", "time '…'", "timestamp '…'", "bytes '…'",
                          "uuid '…'", "an exponent", "create index", "create text index", "matches(…)", "matches_all(…)",
                          "score(…)", "distance(…)", "a heading inside a sort key"} - used, set())

    def test_the_numbers_in_its_vectors_add_up_exactly(self):
        """Two rows tie if the reference finds the same distance. Any program finds that too, but only while no sum has to round."""
        maker, made = Maker(1), set()
        for length in (1, 2, 3):
            made |= {tuple(maker.value(("vector", (length, "dot")))) for _ in range(3000)}
        self.assertGreater(len(made), 500)
        some = made | {tuple(v) for c in self.cases for table in c.tables if isinstance(table, t.Create)
                       for f in table.fields if f.type == "vector" for row in c.rows[table.table] if (v := row[f.name])}
        numbers = sorted({float(x) for v in some for x in v})
        self.assertEqual(numbers, sorted({float(x) for x in generate.STEPS}))
        products = {x * y for x in numbers for y in numbers} | {(x - y) ** 2 for x in numbers for y in numbers}
        self.assertTrue(all(Fraction(x) * Fraction(y) in products and (Fraction(x) - Fraction(y)) ** 2 in products for x in numbers for y in numbers))
        for found in itertools.product(products, repeat=max(map(len, some))):
            self.assertEqual(sum(found), sum(map(Fraction, found)))

    def test_rows_are_sorted_by_things_made_from_a_score_or_a_distance(self):
        found = {type(k).__name__ for c in self.cases for s in c.request if isinstance(s, t.Select) for k, _ in s.order
                 if not isinstance(k, t.Name) and generate.bare_names(k) & {x.heading for x in s.columns if generate.is_measured(x.value)}}
        self.assertEqual({"Arithmetic", "Negative", "IsNull"} - found, set())

    def test_a_cost_is_checked_in_several_ways(self):
        beside, alone = set(), set()
        for seed in range(200):
            for table in (x for x in Maker(seed).data()[0] if isinstance(x, t.Create)):
                alone |= {write(rule) for rule, _ in table.checks}
                beside |= {write(rule) for f in table.fields for rule, _ in f.checks if f.name == "toll"}
        ways = {"toll >= 0", "toll > -1", "0 <= toll", "-1 < toll", "toll != 4 and 0 <= toll"}
        self.assertEqual(beside, ways)
        self.assertTrue(alone & ways)       # The same rules, written on their own.

    def test_a_sort_never_reads_a_heading_in_place_of_a_field(self):
        """Here `size` is `cost + 1`, so `size + 1` isn't the field any more. `cost` still is, and so is `size` before a dot."""
        size, cost = map(generate.name, ["size", "cost"])

        def add(a, n):
            return t.Arithmetic(0, 0, a, (("+", generate.lit("number", n)),))
        columns = [t.Column(add(cost, "1"), "size", 0), t.Column(cost, "cost", 0)]
        keys = [size, cost, add(size, "1"), add(cost, "2"), generate.dot(size, "cost")]
        self.assertEqual(list(map(write, generate.steady_keys(keys, columns, []))), ["size", "cost", "cost + 2", "size.cost"])
        self.assertEqual(list(map(write, generate.steady_keys(keys, columns, [add(cost, "2")]))), ["size", "cost", "size.cost"])

    def test_brackets_that_change_nothing_turn_up(self):
        """Then two programs, or a program and SQL, have to agree about them."""
        plain = [replace(c, request=generate.joined(c.request)) for c in self.cases]
        self.assertGreater(sum(c.text != p.text for c, p in zip(self.cases, plain)), 5)
        self.assertEqual([p.text for p in plain], [p.text for p in (replace(c, request=tuple(t.parse(c.text))) for c in self.cases)])

    def test_a_mistake_in_how_the_parser_drops_brackets_is_noticed(self):
        """Every tree here is made by hand, so the parser can't have changed it first."""
        a, b, c = map(generate.name, "abc")

        def logic(word, *parts):
            return t.Logic(0, 0, word, parts)

        def add(first, *rest):
            return t.Arithmetic(0, 0, first, rest)
        keep, flat = lambda word, parts: tuple(parts), lambda word, parts: tuple(q for p in parts for q in getattr(p, "parts", (p,)))
        keep_sum = lambda first, rest: (first, rest)
        for helper, wrong, tree in [
            ("one_run", keep, logic("and", logic("and", a, b), c)), ("one_run", keep, logic("or", a, logic("or", b, c))),
            ("one_run", flat, logic("and", logic("or", a, b), c)), ("one_run", lambda word, parts: tuple(parts)[:2], logic("and", a, b, c)),
            ("one_sum", keep_sum, add(add(a, ("-", b)), ("-", c))), ("one_sum", keep_sum, add(add(a, ("*", b)), ("/", c))),
            ("one_sum", lambda first, rest: (first, rest[:1]), add(a, ("-", b), ("-", c))),
        ]:
            made = Case((), {}, (t.Select(0, 0, False, (t.Column(tree, "x", 0),), t.Source(0, 0, "table", "T", 0), None, 0, None, (), None, (), None, None),), {})
            with self.subTest(made.text):
                read_back(made)
                with mock.patch.object(t, helper, wrong), self.assertRaisesRegex(Different, "read as something else"):
                    read_back(made)

    def test_an_id_with_its_table_turns_up_everywhere_it_can_go(self):
        found, checks = Counter(), Checks(None)
        for c in self.cases:
            asked = checks.ask(c)
            if asked.answer:
                kinds = [str(kind) for kind in asked.answer.types]
                found["a column"] += "table_and_id" in kinds
                found["in a list"] += any(kind.startswith("list(") and "table_and_id" in kind for kind in kinds)
            both = {name for name, value in c.params.items() if isinstance(value, dict) and set(value) == {"table", "id"}}
            for s in c.request:
                found["shown by itself"] += asked.code is None and any(isinstance(x.value, t.Param) and x.value.name in both for x in getattr(s, "columns", ()))
                found["compared with nothing"] += asked.code is None and any(isinstance(x, t.IsNull) and isinstance(x.value, t.Param) and x.value.name in both for x in generate.nodes(s))
                found["counted"] += asked.code is None and any(isinstance(x, t.Call) and x.name == "count" and any(isinstance(a, t.Param) and a.name in both for a in x.args) for x in generate.nodes(s))
                found["JSON"] += asked.code is None and any(isinstance(x, t.Param) and x.name in both and c.params[x.name]["table"] == "Nothing" for _, _, x in getattr(s, "sets", ()))
                found["set"] += asked.code is None and any(isinstance(x, t.Param) and x.name in both for _, _, x in getattr(s, "sets", ()))
                found["compared"] += asked.code is None and any(isinstance(x, t.Compare) and any(
                    isinstance(side, t.Param) and side.name in both for side in (x.left, x.right)) for x in generate.nodes(s))
        for what in ["a column", "in a list", "set", "compared", "shown by itself", "compared with nothing", "counted", "JSON"]:
            self.assertGreater(found[what], 0, what)

    def test_a_longer_condition_that_starts_with_a_key_turns_up(self):
        def longer(s):
            keys = [write(k) for k in getattr(s, "group", ()) if not isinstance(k, (t.Name, t.Dot))]
            return any(isinstance(c.value, t.Logic) and write(c.value.parts[0]) in keys for c in s.columns) if keys else False
        self.assertTrue(any(longer(s) for c in self.cases for s in c.request))

    def test_a_longer_run_with_the_same_word_as_its_key_turns_up(self):
        """As in `a and b and count(*) > 1`, grouped by `a and b`. It's written with brackets and without. Each of the four
        comes about twice in 600 requests, so this makes up to 3,600 and stops once it has seen them all."""
        found, wanted = set(), {("and", True), ("and", False), ("or", True), ("or", False)}
        for c in itertools.chain(self.cases, *map(self.make, range(6, 31))):
            for written, read in zip(c.request, t.parse(c.text)):
                for key in getattr(read, "group", ()):
                    for before, after in zip(written.columns, read.columns):
                        run = after.value
                        if isinstance(key, t.Logic) and isinstance(run, t.Logic) and key.word == run.word and len(key.parts) < len(run.parts):
                            if write(replace(run, parts=run.parts[:len(key.parts)])) == write(key):
                                found.add((key.word, write(generate.joined(before.value.parts[0])) == write(key)))
            if found == wanted:
                break
        self.assertEqual(found, wanted)

    def test_a_longer_sum_that_starts_with_a_key_turns_up(self):
        def longer(s):
            keys = [k for k in getattr(s, "group", ()) if isinstance(k, t.Arithmetic)]
            sums = [c.value for c in s.columns if isinstance(c.value, t.Arithmetic)] if keys else []
            return any(len(c.rest) > len(k.rest) and write(c).startswith(write(k)) for c in sums for k in keys)
        self.assertTrue(any(longer(s) for c in self.cases for s in c.request))


class Noticing(unittest.TestCase):
    """Plants a mistake, then expects the check to see it."""

    def spoil(self, holder, name, new):
        old = getattr(holder, name)
        setattr(holder, name, new(old))
        self.addCleanup(setattr, holder, name, old)

    def test_sql_objects_when_rows_are_put_in_order_or_two_tables_meet(self):
        """Its text would sort, and two tables can use one ID, so agreeing with the reference would prove nothing."""
        post, photo = ({"table": name, "id": generate.row_id(1)} for name in ("Post", "Photo"))
        schema = ("create table Post (n int); create table Photo (n int); "
                  "create table Pin (n int, what references Post | Photo, post references Post)")
        rows = {"Post": [{"id": post["id"], "n": 1}], "Photo": [{"id": photo["id"], "n": 1}],
                "Pin": [{"id": generate.row_id(5), "n": 1, "what": photo, "post": post["id"]}]}
        wrong = ["select n from Pin where post.id < $post", "select n from Pin where what.id >= post.id", "select n from Pin order by what.id",
                 "select max(what.id) as m from Pin", "select min(what.id from Pin) as m from Post", "select list(n from Pin order by what.id) as l from Post",
                 "select n from Pin where post = $photo", "select n from Pin where post.id = $photo", "select id from Photo where id = $post"]
        cases = [case(text, {name: value for name, value in (("post", post), ("photo", photo)) if f"${name}" in text}, schema, rows) for text in wrong]
        checks = Checks("sqlite")
        self.addCleanup(checks.close)
        for c in cases:
            self.assertEqual(checks.check(c), "refused", c.text)
        self.spoil(check.Checker, "sortable", lambda old: lambda self, node, doing: node)
        self.spoil(check.Checker, "comparable", lambda old: lambda *_: True)
        for c in cases:
            self.assertRegex(self.differs(checks, c) or "", "in order|compared a row", c.text)

    def test_a_smaller_case_has_the_same_problem(self):
        class Finds:        # One check finds what's wrong with the whole request, and another finds something else in a part of it.
            def check(self, c):
                self.whole(c) if "cost" in c.text and "name" in c.text else self.part()
            def whole(self, c):
                raise Different(f"The whole is wrong: {c.text}")
            def part(self):
                raise Different("A part is wrong.")
        found, why = shrink(case("select name, cost + 1 as x from Shop where cost > -5 order by name"), Finds())
        self.assertLess(len(found.text), 45)
        self.assertEqual(why, f"The whole is wrong: {found.text}")

    def test_a_problem_the_checks_cannot_see_stays_whole(self):
        """The reference refuses a good request, which only the main loop knows. The checks find something else in every cut."""
        whole, output = [], io.StringIO()
        def ask(self, c, text=None, rows=None):
            whole.append(c.text)
            return generate.Asked("syntax")
        def check(self, c):
            if c.text != whole[0]:
                raise Different("Some other problem.")
            return "refused"
        with mock.patch.object(Checks, "ask", ask), mock.patch.object(Checks, "check", check), contextlib.redirect_stdout(output):
            self.assertEqual(generate.main(["--count", "1", "--stop-after", "1", "--seed", "3"]), 1)
        self.assertIn("The request follows every rule, and the reference refuses it with syntax.", output.getvalue())
        self.assertIn(f"--- ask\n{whole[0]}\n", output.getvalue())
        self.assertIn("# This is the whole request", output.getvalue())
        self.assertNotIn("Some other problem", output.getvalue())

    def test_a_missing_row_does_not_become_a_wrong_count(self):
        class LosesRows:        # It leaves out the last of several rows. With one row or none, it says something changed.
            def open(self, schema, rows):
                self.case = schema, rows
            def ask(self, text, params):
                asked = Checks(None).ask(case(text, params, *self.case))
                said = {"error": {"code": asked.code}} if asked.code else generate.reply(asked.answer, asked.changed)
                if len(said.get("rows", ())) > 1:
                    return {**said, "rows": said["rows"][:-1]}
                return said if asked.code else {**said, "changed": 7}
            def dump(self):
                db = generate.Database()
                db.open(*self.case)
                return db.dump()
        checks, whole = Checks(None), case("select name, cost + 1 as x from Shop where name != 'q' order by name")
        checks.program = LosesRows()
        kind, why = generate.problem(whole, checks)
        self.assertIn("It should have 3 rows, and it has 2.", why)
        found, smaller_why = shrink(whole, checks, kind)
        self.assertLess(len(found.text), len(whole.text) / 2)
        self.assertRegex(smaller_why, r"It should have \d rows, and it has \d")

    def test_a_failure_that_comes_and_goes_keeps_its_report(self):
        for times in range(1, 8):
            seen, output = [], io.StringIO()
            def check(self, c):
                seen.append(c.text)
                if len(seen) <= times:
                    raise Different(f"Report number {len(seen)}.")
                return "agreed"
            with self.subTest(times), mock.patch.object(Checks, "check", check), contextlib.redirect_stdout(output):
                self.assertEqual(generate.main(["--count", "1", "--seed", "3"]), 1)
                said = output.getvalue()
                self.assertRegex(said, r"# +Report number 1\.\n")      # Whatever it says later.
                self.assertIn(seen[0], said)        # The request it came from, even if a cut failed too.
                self.assertEqual("because the same problem didn't come back" in said, times == 1)
                self.assertEqual("because it couldn't be cut down" in said, times == 2)
                self.assertEqual("# It was cut down from this" in said, times > 2)

    def test_another_problem_the_second_time_is_left_alone(self):
        seen, output = [], io.StringIO()
        def check(self, c):
            self.ask(c)
            seen.append(c)
            raise Different("The first problem.", "one") if len(seen) == 1 else Different("Some other problem.", "two")
        with mock.patch.object(Checks, "check", check), contextlib.redirect_stdout(output):
            self.assertEqual(generate.main(["--count", "1", "--seed", "3"]), 1)
        self.assertIn("# The first problem.", output.getvalue())
        self.assertIn("because the same problem didn't come back", output.getvalue())
        self.assertNotIn("Some other problem", output.getvalue())

    def test_the_first_report_stays_when_only_rows_go(self):
        whole = case("select name from Shop")
        fewer = replace(whole, rows={"Shop": whole.rows["Shop"][:1]})
        said = generate.report(whole, fewer, "Three rows are wrong.", "One row is wrong.", "--seed 3")
        self.assertEqual(said.splitlines()[0], "One row is wrong.")
        self.assertIn("  select name from Shop\n", said)
        self.assertIn("  Three rows are wrong.\n", said)
        self.assertNotIn("whole request", said)

    def test_the_first_request_can_be_made_again(self):
        def run(check, *args):
            output = io.StringIO()
            with mock.patch.object(Checks, "check", check), contextlib.redirect_stdout(output):
                generate.main(["--seed", "3", *args])
            return output.getvalue()

        def fails(self, c):
            self.ask(c)     # The real one starts with this, so a cut has to be a request.
            if "distinct" in c.text:
                failed.append(c)
                raise Different("It has distinct.")
            return "agreed"

        def whole(case, *_):        # Don't cut anything, so each one that fails is the first of its own.
            return case, None
        failed = []
        with mock.patch.object(generate, "shrink", whole):
            said = run(fails, "--count", "200", "--stop-after", "5")
            again = re.findall(r"To make the first request again.*: (--seed 3 .*?),", said)
            self.assertEqual((len(again), len(failed)), (5, 5))     # More than the 3 it stops after by itself.
            last = failed[-1]
            failed.clear()
            run(fails, *again[-1].split())
        self.assertEqual((len(failed), failed[-1]), (5, last))

    def test_a_broken_reference_still_gives_a_report(self):
        output = io.StringIO()
        with mock.patch.object(generate.Database, "ask", side_effect=RuntimeError("oh no")), contextlib.redirect_stdout(output):
            self.assertEqual(generate.main(["--count", "1", "--seed", "3"]), 1)
        self.assertIn("--- ask\n", output.getvalue())
        self.assertIn("The reference broke: RuntimeError('oh no')", output.getvalue())

    def test_differences_have_kinds(self):
        columns = [("a", "text"), ("b", "int")]
        fixed, free = Loose.in_order([["x", 1], ["y", None], ["z", 3]]), Loose.any_order([["x", 1], ["y", None], ["z", 3]])
        for rows, kind in [([["x", 1], ["y", None]], "too few rows"), ([["x", 1], ["y", None], ["z", 3], ["z", 3]], "too many rows"),
                           ([["x", 2], ["y", None], ["z", 3]], "another value"), ([["x", 1], ["y", None], ["z", None]], "a value is missing"),
                           ([["x"], ["y", None], ["z", 3]], "another shape")]:
            for loose in (fixed, free):
                self.assertEqual(generate.difference(columns, loose, {"columns": [list(c) for c in columns], "rows": rows}).kind, kind, (rows, loose))
        swapped = {"columns": [list(c) for c in columns], "rows": [["y", None], ["x", 1], ["z", 3]]}
        self.assertEqual(generate.difference(columns, fixed, swapped).kind, "another order")
        self.assertIsNone(generate.difference(columns, free, swapped))
        one = Loose.in_order([["y", None]])
        self.assertEqual(generate.difference(columns, one, {"columns": [list(c) for c in columns], "rows": [["y", 0]]}).kind, "a value that should be missing")

    def test_a_wrong_order_is_told_from_a_wrong_value(self):
        """Against trying every order. The lists inside some rows can come in any order themselves."""
        rng, found = random.Random(1), Counter()
        for n in range(3000):
            inside = n % 5 == 0
            def row():
                return [Loose.any_order(rng.choices([1, 2], k=2))] if inside else [rng.randint(1, 3)]
            ties = [[row() for _ in range(rng.randint(1, 3))] for _ in range(rng.randint(1, 4))]
            answer = Loose(generate.cut(ties, rng.choice([None, 1, 2, 3]), rng.choice([0, 0, 1, 2])).groups)
            count, types = sum(take for _, take in answer.groups), ["list(int)" if inside else "int"]
            if count > 5:
                continue        # There are too many orders to try.
            rows = [[rng.choices([1, 2], k=2)] if inside else [rng.randint(1, 3)] for _ in range(count)]
            if n % 2:       # Half of them hold rows that are really there, so more of them only need sorting.
                rows = [[rng.sample(list(m[0].groups[0][0]), 2)] if inside else list(m) for m in rng.sample([m for tie in ties for m in tie], count)]
            if not rows_fit(types, answer, rows):
                sorts = any(rows_fit(types, answer, list(way)) for way in itertools.permutations(rows))
                self.assertEqual(right_in_another_order(types, answer, rows), sorts, (answer, rows))
                found[inside, sorts, len(answer.groups) > 1] += 1
        self.assertTrue(all(found[inside, sorts, True] > 20 for inside in (False, True) for sorts in (False, True)), found)

    def test_naming_a_wrong_answer_takes_little_memory(self):
        columns, many = [("n", "int")], [[1]] * 3000
        for groups, rows in [([(many, 1)], [[9]]), ([([[0]], 1), (many, 1)], [[1], [0]]), ([(many, 2999), (many, 1)], [*many[1:], [9]])]:
            loose = Loose(tuple((tuple(members), take) for members, take in groups))
            tracemalloc.start()
            self.addCleanup(tracemalloc.stop)
            generate.difference(columns, loose, {"columns": [["n", "int"]], "rows": rows}).kind
            self.assertLess(tracemalloc.get_traced_memory()[1], 5_000_000)
            tracemalloc.stop()

    def test_a_wrong_order_stays_a_wrong_order(self):
        schema = "create table T (n int, k int)"
        rows = {"T": [{"id": generate.row_id(n), "n": n, "k": k} for n, k in [(1, 1), (2, 2), (3, 2)]]}
        checks, whole = Checks(None), case("select n from T order by k limit 2", None, schema, rows)
        answer = checks.ask(whole).answer
        for given, kind in [([[2], [1]], "another order"), ([[3], [1]], "another order"), ([[2], [3]], "another value"), ([[4], [1]], "another value")]:
            wrong = generate.difference(generate.columns(answer), generate.loose(answer), {"columns": [["n", "int"]], "rows": given})
            self.assertEqual(wrong.kind, kind, given)

        class Backwards:        # It gives several rows the wrong way round. With only one, it gets the value wrong.
            def open(self, schema, rows):
                self.case = schema, rows
            def ask(self, text, params):
                asked = Checks(None).ask(case(text, params, *self.case))
                said = {"error": {"code": asked.code}} if asked.code else generate.reply(asked.answer, asked.changed)
                rows = said.get("rows", ())
                return {**said, "rows": rows[::-1] if len(rows) > 1 else [[7 for _ in row] for row in rows]} if rows else said
            def dump(self):
                db = generate.Database()
                db.open(*self.case)
                return db.dump()
        checks.program = Backwards()
        kind, _ = generate.problem(whole, checks)
        self.assertEqual(kind[1], "another order")
        found, _ = shrink(whole, checks, kind)
        self.assertEqual(len(checks.ask(found).answer.rows.first()), 2)

    def test_a_total_that_is_too_big_only_matters_if_it_is_needed(self):
        """Reading cost-overflow. Going from 1 to 2 and from 2 to 3 takes one hop each, and both totals fit an int. Going from 1 to 3
        takes two hops, and its total is one too many. The answers are worked out by hand."""
        schema = "create table Place (n int); create table Road (a references Place, b references Place, cost int check (cost >= 0), from a to b)"
        ids = [generate.row_id(n) for n in range(5)]
        rows = {"Place": [{"id": i, "n": n} for n, i in enumerate(ids[:3], 1)],
                "Road": [{"id": ids[3], "a": ids[0], "b": ids[1], "cost": "9223372036854775807"}, {"id": ids[4], "a": ids[1], "b": ids[2], "cost": 1}]}
        checks, by_start = Checks(None), "select start.n as s, count(*) as c from cheapest(Road, cost) group by start.n"

        def says(text, answer, changed=0, keep=True, data=rows, first="number_overflow"):
            made = case(text, None, schema, data)
            asked = checks.ask(made)
            self.assertEqual(asked.code, first, text)
            reply = answer if isinstance(answer, dict) else {"columns": [[h, "int"] for h in headings(text)], "rows": answer, "changed": changed}
            checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: reply, dump=lambda: asked.dump if keep else {})
            return checks.compare_program(made, asked)

        def headings(text):
            return ["s", "c"] if text.startswith("select start") else ["x"] if " as x " in text else ["hops"]
        for text, right, wrong in [
                ("select hops from cheapest(Road, cost) limit 0", [], [[[1]]]),
                ("select hops from cheapest(Road, cost) limit 0 offset 3", [], [[[1]]]),
                ("select hops from cheapest(Road, cost) where hops = 1", [[1], [1]], [[], [[1]], [[1], [2]], [[1], [1], [2]]]),
                ("select hops from cheapest(Road, cost) limit 2", [[1], [1]], [[[1]], [[1], [2]]]),
                ("select hops from cheapest(Road, cost) order by hops limit 1 offset 1", [[1]], [[], [[2]]]),
                ("select distinct hops from cheapest(Road, cost) where hops = 1", [[1]], [[], [[2]], [[1], [1]]]),
                ("select distinct hops from cheapest(Road, cost) limit 0", [], [[[1]]]),
                ("select count(*) as x from cheapest(Road, cost) where hops = 1", [[2]], [[[1]], [[3]]]),
                (by_start.replace(" group", " where hops = 1 group") + " order by s", [[1, 1], [2, 1]], [[[1, 2], [2, 1]], [[2, 1]]]),
                (by_start + " limit 0", [], [[[1, 2]]])]:
            with self.subTest(text):
                self.assertEqual(says(text, right), "agreed")
                self.assertEqual(says(text, {"error": {"code": "number_overflow"}}), "refused")
                self.assertRaises(Different, says, text, right, changed=7)
                self.assertRaises(Different, says, text, right, keep=False)
                for answer in wrong:
                    self.assertRaises(Different, says, text, answer)
        for text, answer in [       # Each needs the pair, or could fail on it. The answer is what it would be if an int had no end.
                ("select hops from cheapest(Road, cost)", [[1], [1], [2]]),
                ("select hops from cheapest(Road, cost) where hops > 0", [[1], [1], [2]]),
                ("select hops from cheapest(Road, cost) where hops > 0", [[-1]]),
                ("select hops from cheapest(Road, cost) order by hops offset 1", [[1], [2]]),
                ("select hops from cheapest(Road, cost) limit 3", [[1], [1], [2]]),
                ("select hops from cheapest(Road, cost) limit 1 offset 2", [[1]]),
                ("select hops from cheapest(Road, cost) order by hops desc limit 1", [[2]]),
                ("select distinct hops from cheapest(Road, cost) limit 1", [[1]]),
                ("select distinct hops from cheapest(Road, cost) limit 2", [[1], [2]]),
                ("select distinct 1 as x from cheapest(Road, cost) limit 2", [[1]]),        # It can't know there's no other row.
                ("select count(*) as x from cheapest(Road, cost) limit 1", [[3]]),
                ("select min(hops) as x from cheapest(Road, cost)", [[1]]),
                (by_start + " order by s limit 1", [[1, 2]]),
                (by_start + " order by s desc limit 1", [[2, 1]]),
                (by_start + " order by c, s limit 1", [[2, 1]]),        # It can't know that 1 has more without counting the pair.
                (by_start + " having count(*) = 1", [[2, 1]]),
                (by_start + " having count(*) = 1 order by s limit 1", [[2, 1]]),
                ("select hops from paths(Road, 1); select hops from cheapest(Road, cost)", [[1], [1]]),
                ("select 1 / (hops - 2) as x from cheapest(Road, cost) limit 1", [[-1]])]:
            for fewer in range(len(answer) + 1):
                with self.subTest(text, fewer=fewer):
                    self.assertRaises(Different, says, text, answer[fewer:])
        # Six free loops at 2 make thousands of routes. With one hop there's still only 1 to 2 and 2 to 3, and now each loop.
        loops = [{"id": generate.row_id(n), "a": ids[1], "b": ids[1], "cost": 0} for n in range(10, 16)]
        long, many = "select hops from cheapest(Road, cost) where exists(Road) and hops = 1", {**rows, "Road": rows["Road"] + loops}
        self.assertEqual(says(long, [[1]] * 8, data=many), "agreed")
        self.assertRaises(Different, says, long, [[1]] * 7, data=many)
        self.assertEqual(says(long.replace("hops from", "count(*) as x from", 1), [[8]], data=many), "agreed")      # It goes over them twice.
        with mock.patch.object(Checks, "more_steps", 20_000):
            self.assertIn("skipped because the reference ran out of steps", says(long, [[1]] * 8, data=many))
            self.assertEqual(says(long, {"error": {"code": "number_overflow"}}, data=many), "refused")
        fits = {**rows, "Road": [{**road, "cost": 1} for road in rows["Road"]]}
        with mock.patch.object(Checks, "steps", 2):     # Too few for the first look, and enough for the closer one.
            self.assertEqual(says("select hops from cheapest(Road, cost)", [[1], [1], [2]], data=fits, first="work_limit"), "agreed")
            self.assertRaises(Different, says, "select hops from cheapest(Road, cost)", [[1], [1]], data=fits, first="work_limit")
        self.assertRaises(Different, says, "select hops + 9223372036854775807 as x from cheapest(Road, cost) limit 1", [[1]], data=fits)
        self.assertRaises(Different, says, "select 9223372036854775807 + n as x from Place limit 0", [])

    def test_a_smaller_insert_keeps_its_id(self):
        """The reference makes up an ID that isn't given, so two runs would save something else."""
        whole = case("insert into Shop set id = '019b0000-0000-7000-8000-000000000009', name = 'x', cost = 1")
        texts = [c.text for c in generate.smaller_cases(whole)]
        self.assertTrue(any("cost" not in x for x in texts))
        self.assertFalse([x for x in texts if "insert" in x and " id = " not in x])

    def test_a_wrong_sum_is_found_and_made_smaller(self):
        """Shop 3 has two kids, itself with -2 and the new one with -9. So the sum is -11 and the greatest is -2. Only the new one has
        no kids, because a sum of nothing is another problem: 0 and null."""
        first, *others = ROWS["Shop"]
        kid = {"id": generate.row_id(7), "name": "C", "cost": -9, "parent": generate.row_id(3)}
        whole = case("select name, sum(cost from kids) + 1 as total from Shop where cost > -5 and name != 'q' order by name",
                     rows=ROWS | {"Shop": [{**first, "parent": generate.row_id(2)}, *others, kid]})
        self.spoil(generate, "translate", lambda old: lambda text, *a, **k: old(text.replace("sum(", "max("), *a, **k))
        checks = Checks("sqlite")
        self.addCleanup(checks.close)
        self.assertIn("'total' should be -10, and it is -1.", str(generate.problem(whole, checks)[1]))     # Before anything is cut.
        found, why = shrink(whole, checks)
        self.assertIn("SQLite gives another answer", why)
        self.assertLess(len(found.text), 60)
        self.assertEqual(len(found.tables), 1)

        text = as_question(found, why, 7)
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "questions").mkdir()
            Path(folder, "questions", "found.txt").write_text(text.replace("why:", "why: It was found by accident.") + "\n")
            questions, problems = Reader(Path(folder)).read_all()
        self.assertEqual((len(questions), problems), (1, []))

    def test_a_wrong_sum_seen_from_the_start_is_made_smaller(self):
        """Two of shop 1's kids have a cost, 4 and 7, so the sum and the greatest differ before anything is cut."""
        kids = [{"id": generate.row_id(n), "name": name, "cost": cost, "parent": generate.row_id(1)} for n, name, cost in ((7, "C", 4), (8, "D", 7))]
        whole = case("select name, sum(cost from kids) + 1 as total from Shop where cost > -5 and name != 'q' order by name",
                     rows=ROWS | {"Shop": ROWS["Shop"] + kids})
        checks = Checks("sqlite")
        self.addCleanup(checks.close)
        self.assertEqual(generate.problem(whole, checks), (None, None))     # Nothing's wrong until the mistake is planted.
        self.spoil(generate, "translate", lambda old: lambda text, *a, **k: old(text.replace("sum(", "max("), *a, **k))
        which, why = generate.problem(whole, checks)
        self.assertIn("SQLite gives another answer", why)
        self.assertIn('["B", 8]', why)      # 7 + 1, and it should be 4 + 7 + 1 = 12.
        found, smaller_why = shrink(whole, checks, which)
        self.assertEqual(generate.problem(found, checks), (which, smaller_why))
        self.assertRegex(smaller_why, r"SQLite gives another answer.* (it is|Row \d is) \[?-?\d")     # Not 0 and null, which is another problem.
        self.assertLess(len(found.text), 60)
        self.assertLess(generate.size(found), generate.size(whole))
        self.assertIn("sum(", found.text)

    def test_a_wrong_type_is_found(self):
        checks = Checks("sqlite")
        self.addCleanup(checks.close)
        self.assertEqual(checks.check(case("select cost from Shop")), "agreed")
        self.spoil(generate, "translate", lambda old: lambda text, *a, **k: old("select name as cost from Shop", *a, **k))
        with self.assertRaisesRegex(Different, "types"):
            checks.check(case("select cost from Shop"))

    def test_rows_that_a_split_loses_are_found(self):
        self.spoil(generate.Checks, "ask", lambda old: lambda self, c, *a, **k: old(
            self, generate.replace(c, request=tuple(t.parse(c.text.replace("where not ", "where ")))), *a, **k))
        with self.assertRaisesRegex(Different, "split the rows"):
            Checks(None).check(case("select id from Shop where cost > 0"))

    def test_an_answer_that_depends_on_the_stored_order_is_found(self):
        # Nothing here has a fixed order, so claiming the order it came in is a mistake.
        self.spoil(generate, "loose", lambda old: lambda answer: Loose.in_order([tuple(map(str, r)) for r in answer.rows.first()]))
        with self.assertRaisesRegex(Different, "stored in another order"):
            Checks(None).check(case("select id from Shop"))

    def test_a_tie_that_is_not_there_is_found(self):
        # Every order would pass as an answer to this, so only counting the ties shows it.
        def tied(old):
            def ask(self, *args, **more):
                asked = old(self, *args, **more)
                members = tuple(m for group, _ in asked.answer.rows.groups for m in group)
                asked.answer = generate.dataclasses.replace(asked.answer, rows=Ranked(((members, len(members)),)))
                return asked
            return ask
        checks = Checks("sqlite")
        self.addCleanup(checks.close)
        self.assertEqual(checks.check(case("select cost from Shop order by cost")), "agreed")
        self.spoil(generate.Checks, "ask", tied)
        self.spoil(generate.Checks, "shuffled", lambda old: lambda *args: None)
        with self.assertRaisesRegex(Different, "has ties of"):
            checks.check(case("select cost from Shop order by cost"))

    SPOTS = "create table Spot (n int, v vector(2) optional)"
    NEAR = {"Spot": [{"id": generate.row_id(n), "n": n, "v": v} for n, v in enumerate([None, [3, 3], [1, 1], [1, 1], [1, 0], None], 1)]}

    def test_scores_that_are_only_just_apart_tie_inside_a_sum_too(self):
        """Spots 2, 3 and 4 are in one direction, and their distances are a hair apart. 3 and 4 have the same vector, so 2 can't
        come between them."""
        for key in ("d", "-d desc", "d + 0.5", "1 - d desc", "0.5 + 2 * d", "d + d"):
            asked = Checks(None).ask(case(f"select n, distance(v, '[1, 0]') as d from Spot order by {key}", schema=self.SPOTS, rows=self.NEAR))
            (members, _), = asked.answer.rows.groups
            found = {tuple(members[n][0] for which, _ in order for n in which) for order in members.orders}
            self.assertEqual(found, {(5, 2, 3, 4, 1, 6), (5, 3, 4, 2, 1, 6)}, key)
        # Without 2 beside them there's only one right order.
        asked = Checks(None).ask(case("select n, distance(v, '[1, 0]') as d from Spot where n > 2 order by d + 1, n", schema=self.SPOTS, rows=self.NEAR))
        self.assertEqual([len(members) for members, _ in asked.answer.rows.groups], [1] * 4)

    def test_sql_can_give_tied_rows_in_any_order_and_no_others(self):
        """SQL has no rule about the oldest row. Everything that the request does settle still has to be right."""
        def swapped(text, change, target):
            """Runs a request, and lets `change` move the rows that come back."""
            checks = Checks(target)
            self.addCleanup(checks.close)
            holder, name = (checks.program, "ask") if checks.program else (checks.engine, "run")
            honest = getattr(holder, name)

            def answer(*args):
                got = honest(*args)
                if checks.program:
                    return got | {"rows": change(got["rows"])}
                return got if "rank()" in args[0] else change(got)
            setattr(holder, name, answer)
            return self.differs(checks, case(text, schema=self.SPOTS, rows=self.NEAR))
        liar = f"{sys.executable} {Path(__file__).with_name('liar.py')} nothing"
        near = "select n, distance(v, '[1, 0]') as d from Spot order by "
        def swap(i, j):
            return lambda rows: [rows[{i: j, j: i}.get(k, k)] for k in range(len(rows))]
        # The distances go 5, then 2, 3 and 4, then the missing ones, which are 1 and 6.
        for key in ("d", "d + 1", "-d desc", "distance(v, '[1, 0]')"):
            for i, j, tied in [(0, 0, True), (4, 5, True), (2, 3, True), (0, 1, False), (3, 4, False)]:
                why = swapped(near + key, swap(i, j), "sqlite")
                self.assertEqual(why is None, tied, (key, i, j, why))
            # A program has to follow the rule.
            self.assertIsNone(swapped(near + key, swap(0, 0), liar))
            self.assertRegex(swapped(near + key, swap(4, 5), liar) or "nothing", "should be|can't come in this order")
        self.assertIsNotNone(swapped(near + "d, n", swap(4, 5), "sqlite"))
        self.assertIsNone(swapped("select n, distance(v, '[1, 0]') as d from Spot", swap(0, 5), "sqlite"))

        def lists(key, change):
            text = f"select list(n from Spot order by {key}) as l, distance(v, '[1, 0]') as d from Spot where n = 1"
            return swapped(text, lambda rows: [[json.dumps(change(json.loads(rows[0][0]))), *rows[0][1:]]], "sqlite")
        self.assertIsNone(lists("n", list))
        self.assertIsNotNone(lists("n", swap(4, 5)))
        self.assertIsNone(lists("distance(v, '[1, 0]')", swap(4, 5)))
        self.assertIsNotNone(lists("distance(v, '[1, 0]')", swap(0, 5)))

    LIAR = f"{sys.executable} {Path(__file__).with_name('liar.py')} "

    @staticmethod
    def looked(keys, values, measure="euclidean", tail="", shown=None):
        """A read of rows that hold these texts or vectors, numbered from 1, with `d` for the score or the distance."""
        text = isinstance(values[0], str)
        kind, d = ("text", "score(v, 'red')") if text else (f"vector({len(values[0])}, {measure})", f"distance(v, '{[0] * len(values[0])}')")
        if measure == "cosine":
            d = d.replace("[0", "[1")
        schema = f"create table T (n int, v {kind} optional)" + ("; create text index on T (v)" if text else "")
        rows = {"T": [{"id": generate.row_id(n), "n": n, "v": v} for n, v in enumerate(values, 1)]}
        return case(f"select n, {shown or d} as d from T order by {keys}{tail}", schema=schema, rows=rows)

    def given(self, target, c, numbers):
        """What the checks say if the rows with these numbers come back, in this order."""
        if target not in self.targets:
            self.targets[target] = Checks(target, timeout=60)
            self.addCleanup(self.targets[target].close)
        checks = self.targets[target]
        if checks.program:
            whole = replace(c, request=(replace(c.request[0], limit=None, offset=None),)).text
            honest, holder, name = checks.program.ask, checks.program, "ask"

            def answer(text, params):
                got = honest(whole, params)
                return got | {"rows": [next(r for r in got["rows"] if r[0] == n) for n in numbers]}
        else:
            honest, holder, name = checks.engine.run, checks.engine, "run"

            def answer(query):
                got = honest(query if "rank()" in query else re.sub(r" limit -?\d+( offset \d+)?$", "", query))
                return got if "rank()" in query else [next(r for r in got if r[0] == n) for n in numbers]
        with mock.patch.object(holder, name, answer):
            return self.differs(checks, c)

    def setUp(self):
        self.targets = {}

    def test_rows_that_are_sure_to_tie_have_one_order(self):
        """Their texts or vectors aren't the same, and every program still has to give them the same sort key."""
        for keys, values, measure, right, wrong in [
                ("d * 0", [[3, 4], [1, 0]], "euclidean", [1, 2], [2, 1]),               # Nothing times 0 can move.
                ("d * 0", ["red", "blue"], "", [1, 2], [2, 1]),
                ("d * 0", [[1, 2], [3, 4], [1, 1]], "dot", [1, 2, 3], [2, 1, 3]),
                ("d + 1", [[3, 4], [0, -5]], "euclidean", [1, 2], [2, 1]),              # Both are the root of 25.
                ("-d", [[1, 2], [2, 1]], "dot", [1, 2], [2, 1]),
                ("1 - d", [[2], [3], [0.5]], "cosine", [1, 2, 3], [1, 3, 2]),           # One number has only two directions.
                ("d + d desc", [[3, 4], [4, 3], [0.5, 1]], "euclidean", [1, 2, 3], [2, 1, 3]),
                ("-d", ["blue", "green"], "", [1, 2], [2, 1]),                          # Neither has the word.
                ("0.5 - d desc", ["blue", "red green", "green red"], "", [1, 2, 3], [1, 3, 2]),
                ("d + 1", [[3, 4], [0, 5], [0, 5]], "euclidean", [1, 2, 3], [1, 3, 2]), # The first one hides nothing about the others.
                ("d * 0", [[3, 4], [0, 5], [0, 5]], "euclidean", [1, 2, 3], [1, 3, 2]),
                ("d is null", ["red", "blue", None, None], "", [1, 2, 3, 4], [2, 1, 3, 4])]:
            for more in ("", ", n"):        # Either way, the first row is 1. If the next key says so, SQL has to agree.
                c = self.looked(keys + more, values, measure)
                with self.subTest(c.text, values=values):
                    self.assertIsNone(self.given(self.LIAR + "nothing", c, right))
                    self.assertIn("should be", self.given(self.LIAR + "nothing", c, wrong) or "nothing")
                    if not isinstance(values[0], str):
                        self.assertIsNone(self.given("sqlite", c, right))
                        self.assertEqual(self.given("sqlite", c, wrong) is None, not more)
        # The same, when only the first one is asked for.
        for keys, values in [("d * 0", [[3, 4], [1, 0]]), ("d + 1", [[3, 4], [0, 5]]), ("d + 1", [[3, 4], [3, 4]]), ("d * 0, n", [[3, 4], [1, 0]])]:
            c = self.looked(keys, values, tail=" limit 1")
            self.assertIsNone(self.given(self.LIAR + "nothing", c, [1]))
            self.assertIn("should be", self.given(self.LIAR + "nothing", c, [2]) or "nothing", c.text)
            self.assertEqual(self.given("sqlite", c, [2]) is None, ", n" not in keys, c.text)

    def test_scores_that_come_out_the_same_are_sure_to_tie(self):
        """Their parts are different, and they still tie. So the next key decides, and then the oldest is first."""
        across, both = [[0, 1, 1], [0, 1, 0]], "score(v, 'red') + score(v, 'blue')"
        made = [self.looked(keys, across, "cosine") for keys in ("d", "d + 1", "-d desc", "d, n", "d + 1, n")]
        made += [self.looked(keys, ["red", "red red blue"]) for keys in ("d - d", "d - d, n")]
        made += [self.looked(keys, ["red", "red red blue"], shown="score(v, 'red') - score(v, 'red')") for keys in ("d", "d, n")]
        made += [self.looked(keys, ["red", "blue"], shown=both) for keys in ("d", "d, n", "d + 1")]
        notes = "create table Writer (n int); create table Note (writer references Writer inverse notes, v text optional); create text index on Note (v)"
        for total, texts in [("avg", ["red", "red"]), ("sum", ["red", "blue"])]:
            rows = {"Writer": [{"id": generate.row_id(n), "n": n} for n in (1, 2)],
                    "Note": [{"id": generate.row_id(9 + n), "writer": generate.row_id(1 + (n > 0)), "v": v} for n, v in enumerate(["red", *texts])]}
            made.append(case(f"select n, {total}(score(v, 'red') from notes) as d from Writer order by d, n", schema=notes, rows=rows))
        for c in made:
            with self.subTest(c.text):
                self.assertEqual(self.orders(self.LIAR + "nothing", c, of=2), {"12"})
        for keys, tail, right in [("d", " limit 1", "1"), ("d", " limit 1 offset 1", "2"), ("d, n", " limit 1", "1")]:
            self.assertEqual(self.orders(self.LIAR + "nothing", self.looked(keys, across, "cosine", tail), 1, of=2), {right})

    def test_a_grouped_average_that_comes_out_the_same_is_sure_to_tie(self):
        rows = {"T": [{"id": generate.row_id(m), "n": n, "v": "red"} for m, n in enumerate((1, 2, 2), 1)]}
        c = case("select n, avg(score(v, 'red')) as d from T group by n order by d, n", schema="create table T (n int, v text); create text index on T (v)", rows=rows)
        self.assertEqual(self.orders(self.LIAR + "nothing", c, of=2), {"12"})

    def test_a_programs_own_numbers_have_to_be_in_order(self):
        """These distances are a last digit apart, so they could go either way. The answer shows them, so it has to agree with itself."""
        slope = [[1, 1], [3, 3], None]
        for target in (self.LIAR + "nothing", "sqlite"):        # The missing one is always last.
            for keys, right in [("d", "213"), ("d, n", "213"), ("d desc", "123")]:
                self.assertEqual(self.orders(target, self.looked(keys, slope, "cosine")), {right}, keys)
            self.assertEqual(self.orders(target, self.looked("distance(v, '[1, 0]')", slope, "cosine")), {"123", "213"})
        checks = Checks(self.LIAR + "nothing", timeout=60)
        self.addCleanup(checks.close)
        less, more = 0.2928932188134524, 0.29289321881345254
        for keys, rows, fine in [("d", [[1, less], [2, more]], True), ("d", [[1, less], [2, less]], True),
                                 ("d desc", [[1, less], [2, more]], False), ("d desc", [[2, more], [1, less]], True), ("d", [[2, more], [1, less]], False)]:
            with mock.patch.object(checks.program, "ask", lambda *_: {"columns": [["n", "int"], ["d", "float"]], "rows": rows, "changed": 0}):
                why = self.differs(checks, self.looked(keys, slope[:2], "cosine"))
            self.assertEqual(why is None, fine, (keys, rows, why))

    def test_two_rows_keep_their_order_from_one_group_to_the_next(self):
        rows = {"T": [{"id": generate.row_id(n), "n": n, "b": (n + 1) // 2, "v": [[3, 3], [1, 1]][n % 2]} for n in (1, 2, 3, 4)]}
        c = case("select n from T order by b, distance(v, '[1, 0]')", schema="create table T (n int, b int, v vector(2, cosine))", rows=rows)
        self.assertEqual(self.orders(self.LIAR + "nothing", c, of=4), {"1234", "2143"})
        self.assertEqual(self.orders("sqlite", c, of=4), {"1234", "2143", "1243", "2134"})      # If they tie, SQL can give either one first.

    def orders(self, target, c, take=None, of=3):
        """Every order of some rows, or of a few of them, that the checks accept."""
        found = itertools.permutations(range(1, of + 1), take or of)
        return {"".join(map(str, numbers)) for numbers in found if self.given(target, c, numbers) is None}

    def test_only_rows_that_are_close_themselves_can_swap(self):
        """Row 2 is close to 1 and to 3, and those two are further apart than the limit. So 1 always comes before 3."""
        chain = [[0, 0], [2**-40, 0], [2**-39, 0]]
        for keys, close in [("d + 1", {"123", "213", "132"}), ("1 - d desc", {"123", "213", "132"}), ("-d", {"321", "312", "231"})]:
            for target in (self.LIAR + "nothing", "sqlite"):
                self.assertEqual(self.orders(target, self.looked(keys, chain)), close, keys)
        for target in (self.LIAR + "nothing", "sqlite"):
            self.assertEqual(self.orders(target, self.looked("d + 1", chain, tail=" limit 1"), 1), {"1", "2"})
            self.assertEqual(self.orders(target, self.looked("d + 1", chain, tail=" limit 1 offset 1"), 1), {"1", "2", "3"})
            self.assertEqual(self.orders(target, self.looked("d + 1", chain, tail=" limit 2"), 2), {"12", "21", "13"})
            self.assertEqual(self.orders(target, self.looked("d + 1", chain, tail=" limit 2 offset 1"), 2), {"23", "32", "13"})
            hidden = self.looked("d + 1", chain)       # It's the same if the answer doesn't show the distance.
            hidden = replace(hidden, request=tuple(t.parse(hidden.text.replace(", distance(v, '[0, 0]') as d", "").replace("d + 1", "distance(v, '[0, 0]')"))))
            self.assertEqual(self.orders(target, hidden), {"123", "213", "132"}, hidden.text)
        # Without row 2, or with one that's further away, nothing can swap.
        self.assertEqual(self.orders(self.LIAR + "nothing", self.looked("d + 1", [[0, 0], [2**-39, 0], [2**-38, 0]])), {"123"})
        # Two vectors that are the same have the same distance. If 1 comes between them, then it ties with both, and it's the oldest.
        same = self.looked("distance(v, '[1, 0]')", [[3, 3], [1, 1], [1, 1]], "cosine")
        self.assertEqual(self.orders(self.LIAR + "nothing", same), {"123", "231"})
        self.assertEqual(self.orders("sqlite", same), {"123", "132", "213", "231", "312", "321"})
        later = self.looked("d + 1, n desc", [[0, 0], [2**-40, 0], [2**-39, 0]])        # If they do tie, the last comes first.
        self.assertEqual(self.orders(self.LIAR + "nothing", later), {"123", "213", "132"})

    def test_only_items_that_are_close_themselves_can_swap_in_a_list(self):
        checks = Checks(self.LIAR + "nothing", timeout=60)
        self.addCleanup(checks.close)
        for values, tail, fine in [([[0, 0], [2**-40, 0], [2**-39, 0]], "", {"123", "213", "132"}),
                                   ([[0, 0], [2**-40, 0], [2**-39, 0]], " limit 1", {"1", "2"}),
                                   ([[0, 0], [2**-40, 0], [2**-39, 0]], " limit 1 offset 2", {"2", "3"}),
                                   ([[3, 4], [0, 5], [5, 1]], "", {"123", "213"})]:     # In a list, the oldest needn't come first.
            made = self.looked("d", values)
            made = replace(made, request=tuple(t.parse(f"select list(n from T order by distance(v, '[0, 0]') + 1{tail}) as l from T limit 1")))
            found, size = set(), len(min(fine))
            for numbers in itertools.permutations((1, 2, 3), size):
                with mock.patch.object(checks.program, "ask", lambda *_: {"columns": [["l", "list(int)"]], "rows": [[list(numbers)]], "changed": 0}):
                    if self.differs(checks, made) is None:
                        found.add("".join(map(str, numbers)))
            self.assertEqual(found, fine, (values, tail))

    def test_the_right_orders_are_the_ones_that_some_values_give(self):
        """Moves every score by up to 1 either way, in halves, sorts the rows, and expects the same orders. The same score always moves the same way."""
        rng, several = random.Random(19), 0
        for _ in range(150):
            order = [(rng.random() < 0.8, rng.random() < 0.5) for _ in range(rng.choice([1, 2]))]
            some = [rng.sample(range(4), 3) + [None] for _ in order]
            rows, oldest = [tuple(map(rng.choice, some)) for _ in range(rng.choice([2, 3, 3, 4]))], rng.random() < 0.5
            keys = [(at, v) for at, (rough, _) in enumerate(order) for v in {row[at] for row in rows} - {None}]
            wanted = set()
            for moved in itertools.product(*([-1, -0.5, 0, 0.5, 1] if order[at][0] else [0] for at, _ in keys)):
                value = {(at, v): v + by for (at, v), by in zip(keys, moved)}
                place = [tuple((v is None, value.get((at, v), 0) * (-1 if down else 1)) for at, (v, (_, down)) in enumerate(zip(row, order))) for row in rows]
                found = sorted(range(len(rows)), key=lambda age: (place[age], age))
                wanted.add(tuple((age,) for age in found) if oldest else tuple(tuple(same) for _, same in itertools.groupby(found, place.__getitem__)))
            with mock.patch.object(generate, "reach", lambda v: (v - 1, v + 1)):
                given = generate.right_orders(rows, order, oldest)
            self.assertEqual(set(given), wanted, (rows, order, oldest))
            several += len(wanted) > 1
        self.assertGreater(several, 50)

    def test_totals_of_scores_are_as_close_as_their_parts(self):
        """At first, two writers' notes are 5 and 1 away, and the third's are 6 and 0. All three totals are the same."""
        def orders(key, notes):
            writers = [{"id": generate.row_id(n), "n": n} for n in range(1, 4)]
            rows = {"Writer": writers, "Note": [{"id": generate.row_id(10 * n + m), "writer": generate.row_id(n), "v": v} for n, found in enumerate(notes, 1)
                                                for m, v in enumerate(found)]}
            c = case(f"select n from Writer order by {key}", rows=rows, schema="create table Writer (n int); "
                     "create table Note (writer references Writer inverse notes, v vector(2, euclidean) optional)")
            return self.orders(self.LIAR + "nothing", c)
        far = "distance(v, '[0, 0]')"
        self.assertEqual(orders(f"sum({far} from notes)", [[[3, 4], [1, 0]], [[0, -1], [5, 0]], [[6, 0], [0, 0]]]), {"123"})
        self.assertEqual(orders(f"sum({far} from notes)", [[[2**-40, 0], [1, 0]], [[1, 0]], [[2, 0]]]), {"123", "213"})
        self.assertEqual(orders(f"max({far} from notes) + 1", [[[3, 4], [1, 0]], [[5, 0], [5, 0]], [[1, 1]]]), {"312"})
        self.assertEqual(orders(f"min({far} from notes) desc", [[[3, 4], None], [None], [[5, 0]]]), {"132"})
        self.assertEqual(orders(f"count({far} from notes)", [[[0, 0], [2**-40, 0]], [[0, 0], [1, 0]], [[1, 0], None]]), {"312"})

    def test_a_wrong_order_in_the_reference_is_found(self):
        """Its own scores say which orders are right, so it doesn't take another program to notice."""
        c = self.looked("d + 1", [[3, 4], [0, -5], [1, 0]])
        self.assertIsNone(self.differs(Checks(None), c))
        with mock.patch.object(evaluate.Evaluator, "keys", lambda self, order: [(partial(lambda n, f: self.value(n, f), n), not down) for n, down in order]):
            self.assertIn("don't allow the order", self.differs(Checks(None), c) or "nothing")
        table = evaluate.Evaluator.table
        with mock.patch.object(evaluate.Evaluator, "table", lambda self, name: table(self, name)[::-1]):     # So the newest comes first.
            self.assertIn("don't allow the order", self.differs(Checks(None), c) or "nothing")
            self.assertIn("don't allow the order", self.differs(Checks(None), self.looked("d * 0", ["red", "blue"])) or "nothing")

    def test_it_says_what_it_could_not_check(self):
        close = self.looked("d + 1", [[0, 0], [2**-40, 0], [2**-39, 0]])
        checks = Checks("sqlite")
        self.addCleanup(checks.close)
        self.assertEqual(checks.check(close), "agreed")
        self.assertRegex(" ".join(checks.notes), "more than one order was right")
        checks.notes.clear()
        self.assertEqual(checks.check(self.looked("d", [[3, 4], [0, 5]])), "agreed")
        self.assertRegex(" ".join(checks.notes), "oldest first, which SQL has no rule about")
        checks.notes.clear()
        self.assertEqual(checks.check(self.looked("d, n", [[3, 4], [0, 5]])), "agreed")
        self.assertFalse(checks.notes)
        # Ten distances that are all within the limit could come in millions of orders.
        many = self.looked("d", [[n * 2**-44, 0] for n in range(10)])
        self.assertRegex(checks.check(many), "skipped because too many rows are too close")
        # Each list is checked by itself, so two of them can have the same rows in opposite orders. That's counted too.
        lists = self.looked("n", [[0, 0], [2**-40, 0]])
        lists = replace(lists, request=tuple(t.parse("select list(n from T order by distance(v, '[0, 0]'), n) as l from T")))
        self.assertEqual(checks.check(lists), "agreed")
        self.assertRegex(" ".join(checks.notes), "more than one order was right")

    def test_it_counts_the_extra_checks_that_were_left_out(self):
        rows = {"T": [{"id": generate.row_id(n + 1), "n": n} for n in (0, 2)]}
        checks = Checks(None)
        half = case("update T set n = 1 where n = 0; select n from T where 1 / n > 0 order by n", schema="create table T (n int)", rows=rows)
        self.assertEqual(checks.check(half), "agreed")      # Before the update, that where divides by zero.
        self.assertRegex(" ".join(checks.notes), "where split in three")
        checks.notes.clear()
        self.assertEqual(checks.check(replace(half, request=half.request[1:])), "refused")
        self.assertFalse(checks.notes)      # There's no answer that went without.
        whole, honest = case("select n from T where n > 0", schema="create table T (n int)", rows=rows), Checks.ask
        self.assertEqual(checks.check(whole), "agreed")
        self.assertFalse(checks.notes)
        with mock.patch.object(Checks, "ask", lambda self, c, *a, rows=None, **k: generate.Asked("work_limit") if rows else honest(self, c, *a, **k)):
            self.assertEqual(checks.check(whole), "agreed")
        self.assertRegex(" ".join(checks.notes), "stored in another order, because the reference ran out of steps")

    def test_only_rows_that_do_tie_count_as_tied(self):
        checks = Checks("sqlite")
        self.addCleanup(checks.close)
        chain = [[0, 0], [2**-40, 0], [2**-39, 0]]
        for values, tail, tied in [(chain, "", False), ([*chain, [3, 4], [0, 5]], "", True), ([*chain, [3, 4], [0, 5]], " limit 3", False),
                                   ([[3, 4], [0, 5]], " limit 1", True), ([[3, 4], [0, 5], [6, 0]], " limit 1 offset 2", False)]:
            checks.notes.clear()
            self.assertEqual(checks.check(self.looked("d + 1", values, tail=tail)), "agreed")
            self.assertEqual("oldest first" in " ".join(checks.notes), tied, (values, tail))

    def test_the_reference_does_not_run_out_of_steps_by_looking_again(self):
        """Its keys are looked at twice, and only the first time is work that the request asked for."""
        rows = {"T": [{"id": generate.row_id(n), "n": n, "v": [n, 0]} for n in range(1, 41)]}
        for key in ("-k, n", "d + 1, -k", "count(* from T) + n", "-d, count(* from T)"):
            c = case("; ".join([f"select n, count(* from T) as k, distance(v, '[0, 0]') as d from T order by {key} limit 1"] * 2),
                     schema="create table T (n int, v vector(2, euclidean))", rows=rows)

            def fits(steps, evaluator):
                db = generate.Database(steps)
                db.evaluator = evaluator
                db.open(c.schema, c.rows)
                try:
                    return bool(db.ask(c.text, {}))
                except generate.Refused as error:
                    self.assertEqual(error.code, "work_limit")
            enough = next(n for n in range(6_000, 15_000, 40) if fits(n, evaluate.Evaluator))
            self.assertTrue(fits(enough, generate.Near), key)
            self.assertFalse(fits(enough - 40, generate.Near), key)     # The second read doesn't get any for free.

    def test_every_kind_of_lie_from_a_program_is_found(self):
        only_the_runner = {"nothing", "vague-message", "another-row-changes", "a-row-goes", "a-table-goes", "a-field-goes",
                           "a-new-id-is-random"}
        cases = []
        for seed in (1, 2):
            maker = Maker(seed)
            for n in range(80):
                if n % 8 == 0:
                    tables, rows = maker.data()
                cases.append(Case(tables, rows, maker.request(), maker.params))
        cases.append(case("delete from Shop where name = 'B'", schema=SCHEMA.replace("src references Shop inverse leaves,",
                                                                                 "src references Shop inverse leaves on delete restrict,")))

        def caught(lie):
            checks = Checks(f"{sys.executable} {Path(__file__).with_name('liar.py')} {lie}", timeout=2 if lie in ("hang", "skip-a-line") else 60)
            try:
                return next((str(error) for error in map(partial(self.differs, checks), cases) if error), None)
            finally:
                with contextlib.suppress(generate.Trouble):
                    checks.close()
        lies = sorted(LIES.keys() - only_the_runner) + sorted(TRUE)
        with ThreadPoolExecutor(12) as pool:
            for lie, why in zip(lies, pool.map(caught, lies)):
                with self.subTest(lie):
                    self.assertEqual(why is None, lie in TRUE or lie == "not-built", why)
                    self.assertEqual("exit code" in str(why), lie == "crash", why)

    @staticmethod
    def differs(checks, c):
        try:
            checks.check(c)
        except Different as error:
            return str(error)

    def test_the_rows_in_the_way_can_come_in_any_order(self):
        def reply(change):
            """Runs a delete that two trips block, and lets `change` rewrite the blockers in the reply."""
            checks = Checks(f"{sys.executable} {Path(__file__).with_name('liar.py')} nothing")
            self.addCleanup(checks.close)
            honest = checks.program.ask

            def ask(*args):
                got = honest(*args)
                got["error"]["blockers"] = change(got["error"]["blockers"])
                return got
            checks.program.ask = ask
            return self.differs(checks, case("delete from Shop where name = 'B'"))
        self.assertIsNone(reply(lambda b: b))
        self.assertIsNone(reply(lambda b: [dict(reversed(one.items())) for one in reversed(b)]))
        for wrong in (lambda b: b[:1], lambda b: b + b[:1], lambda b: [{**one, "count": True} for one in b], lambda b: [], lambda b: None,
                      lambda b: 5, lambda b: "x", lambda b: {"table": "Trip"}, lambda b: True, lambda b: [5, None], lambda b: [[b]]):
            self.assertIn("rows in the way", reply(wrong) or "nothing")

    def test_a_blocked_delete_has_its_blockers_even_as_another_reason(self):
        """The reference divides by 0 here. A program may have seen something else first, but it still has to say it whole."""
        for blockers, wrong in [([{"table": "Trip", "field": "src", "count": 2}], False), (None, True), ([], True), ([1], True), ("Trip", True),
                                ([{"table": "Trip", "field": "src"}], True), ([{"table": "Trip", "field": "src", "count": True}], True)]:
            checks = Checks(f"{sys.executable} {Path(__file__).with_name('liar.py')} nothing")
            self.addCleanup(checks.close)
            error = {"code": "delete_blocked"} | ({} if blockers is None else {"blockers": blockers})
            checks.program.ask = lambda *_: {"error": error}
            self.assertEqual("rows in the way" in (self.differs(checks, case("select 1 / 0 as x from Shop")) or ""), wrong, blockers)

    def test_an_answer_has_nothing_beside_it(self):
        for lie, word in [("says-more", "partial"), ("warns", "warnings"), ("null-error", "with a code")]:
            checks = Checks(f"{sys.executable} {Path(__file__).with_name('liar.py')} {lie}")
            self.addCleanup(checks.close)
            for text in ("select cost from Shop order by cost", "update Shop set cost = 1 where cost = 5"):
                self.assertIn(word, self.differs(checks, case(text)) or "nothing", (lie, text))

    def test_a_line_after_the_last_reply_is_found(self):
        for args in ([], ["--quiet"]):
            code, out = self.run_against("one-line-too-many", "--count", "1", *args)
            self.assertEqual(code, 1, out)
            self.assertIn("nobody asked for", out)
            self.assertEqual("1 requests" in out, not args, out)

    def test_a_code_that_is_not_in_the_list_is_found(self):
        checks = Checks(f"{sys.executable} {Path(__file__).with_name('liar.py')} unknown-code")
        self.addCleanup(checks.close)
        self.assertIn("isn't one of the codes", self.differs(checks, case("select 1 / 0 as x from Shop")) or "nothing")

    def test_only_a_float_field_can_say_5_for_a_float(self):
        floats = {("Shop", "rate")}
        self.assertEqual(generate.saved({"Shop": [{"rate": 5}]}, floats), generate.saved({"Shop": [{"rate": 5.0}]}, floats))
        self.assertNotEqual(generate.saved({"Trip": [{"rate": 5}]}, floats), generate.saved({"Trip": [{"rate": 5.0}]}, floats))
        self.assertNotEqual(generate.saved({"Shop": [{"n": 5}]}, floats), generate.saved({"Shop": [{"n": 5.0}]}, floats))
        self.assertEqual(generate.saved({"Shop": [{"rate": [5, 1.5]}]}, floats), generate.saved({"Shop": [{"rate": [5.0, 1.5]}]}, floats))
        for wrong in ([5, 1.25], [1.5, 5], [5], [5, 1.5, 0], [5, "1.5"], "[5,1.5]", None):
            self.assertNotEqual(generate.saved({"Shop": [{"rate": [5, 1.5]}]}, floats), generate.saved({"Shop": [{"rate": wrong}]}, floats))

    @staticmethod
    def run_against(lie, *args):
        done = subprocess.run([sys.executable, str(Path(generate.__file__)), "--seed", "1", *args, "--against",
                               f"{sys.executable} {Path(__file__).with_name('liar.py')} {lie}"], capture_output=True, text=True)
        return done.returncode, done.stdout + done.stderr

    def test_a_program_can_use_other_names_for_errors(self):
        broken = case("select nothing from Shop")
        program = f"{sys.executable} {Path(__file__).with_name('liar.py')} wrong-code"
        for codes, wrong in [({}, True), ({"syntax": "unknown_field"}, False)]:
            checks = Checks(program, codes=codes)
            self.addCleanup(checks.close)
            self.assertEqual(bool(self.differs(checks, broken)), wrong)

    def test_only_a_failure_while_running_can_have_another_code(self):
        program = f"{sys.executable} {Path(__file__).with_name('liar.py')} nothing"
        for text, codes, wrong in [
            ("select 1 / 0 as x from Shop", {"divide_by_zero": "inexact"}, False),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": "unknown_field"}, True),
            ("select nothing from Shop", {"unknown_field": "unknown_table"}, True),
            ("select nothing from Shop", {"unknown_field": "inexact"}, True),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": "long_name"}, True),
            ("select nothing from Shop", {"unknown_field": ["syntax", "unknown_field"]}, False),
            ("select nothing from Shop", {"unknown_field": ["syntax", "unknown_table"]}, True),
            ("select nothing from Shop", {"unknown_field": ["syntax", "inexact"]}, True),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": ["syntax", "divide_by_zero"]}, False),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": ["syntax", "inexact"]}, False),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": ["syntax", "unknown_field"]}, True),
            # If it can only mean delete_blocked, it has to say what's in the way.
            ("select 1 / 0 as x from Shop", {"divide_by_zero": "delete_blocked"}, True),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": ["delete_blocked", "delete_blocked"]}, True),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": ["syntax", "delete_blocked"]}, True),
            ("select 1 / 0 as x from Shop", {"divide_by_zero": ["inexact", "delete_blocked"]}, False),
        ]:
            with self.subTest(text, codes=codes):
                checks = Checks(program, codes=codes)
                self.addCleanup(checks.close)
                self.assertEqual(bool(self.differs(checks, case(text))), wrong)

    def test_it_counts_refusals_that_needed_a_list(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "codes.json"
            path.write_text(json.dumps({"syntax": sorted(known_codes())}))
            code, out = self.run_against("wrong-code", "--count", "60", "--codes", str(path))
            self.assertEqual(code, 0, out)
            self.assertRegex(out, r"\n  \d+ refused with syntax, which --codes also lets mean (?!syntax)\w+\n")
            path.write_text('{"syntax": ["nope"]}')
            code, out = self.run_against("wrong-code", "--count", "1", "--codes", str(path))
        self.assertEqual(code, 1)
        self.assertIn("Can't use the codes", out)

    def test_it_says_when_another_reason_needed_a_list(self):
        for codes, said in [({"divide_by_zero": "inexact"}, "refused for another reason"),
                            ({"divide_by_zero": ["syntax", "inexact"]},
                             "refused for another reason, with divide_by_zero, which --codes gives several meanings")]:
            checks, broken = Checks(f"{sys.executable} {Path(__file__).with_name('liar.py')} nothing", codes=codes), case("select 1 / 0 as x from Shop")
            self.addCleanup(checks.close)
            self.assertEqual(checks.compare_program(broken, checks.ask(broken)), said)

    def test_one_code_can_mean_a_blocked_delete_or_something_else(self):
        """A request can break both rules, and the program picks which one to report. What's in the way says which it was. If the
        reference finds a blocked delete, a program that lists nothing has most likely forgotten to, so that's wrong."""
        checks, blocker = Checks(f"{sys.executable} {Path(__file__).with_name('liar.py')} nothing", codes={"rule": ["unique_clash", "delete_blocked"]}), {"table": "Trip", "field": "src", "count": 1}
        self.addCleanup(checks.close)
        made, another = case("select 1 as x from Shop"), "refused for another reason, with rule, which --codes gives several meanings"
        for ours, theirs, said in [("unique_clash", None, "refused with rule, which --codes also lets mean unique_clash"), ("unique_clash", [blocker], another),
                                   ("unique_clash", [{**blocker, "count": 0}], Different), ("delete_blocked", None, Different),
                                   ("delete_blocked", [blocker], "refused with rule, which --codes also lets mean delete_blocked"),
                                   ("delete_blocked", [{**blocker, "count": 2}], Different)]:
            error = {"code": "rule", "message": "", **({"blockers": theirs} if theirs else {})}
            checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: {"error": error}, dump=lambda: {}, close=lambda: None)
            asked = generate.Asked(ours, dump={}, blockers=[blocker] if ours == "delete_blocked" else None)
            with self.subTest(ours, theirs=theirs):
                if said is Different:
                    self.assertRaises(Different, checks.compare_program, made, asked)
                else:
                    self.assertEqual(checks.compare_program(made, asked), said)

    def test_a_closer_look_still_allows_close_scores(self):
        """Going from 1 to 2 and from 1 to 3 takes one hop each, and their distances are a hair apart. From 2 to 4 is far away. If the
        total of 1 to 4 is too big, nobody can say which pairs come before the limit."""
        ids = [generate.row_id(n) for n in range(8)]
        schema = ("create table Place (n int, v vector(2, euclidean)); "
                  "create table Road (a references Place, b references Place, cost int check (cost >= 0), from a to b)")
        checks, text = Checks(None), "select end.n as e from cheapest(Road, cost) where start.n = 1 order by distance(end.v, '[0, 0]') limit 2"
        for cost, wanted in [(1, {(2, 3): None, (3, 2): None, (2, 4): Different, (4, 2): Different, (2, 2): Different}), (2**63 - 1, {(2, 3): Skip, (4, 2): Skip})]:
            rows = {"Place": [{"id": i, "n": n, "v": v} for n, i, v in zip((1, 2, 3, 4), ids, ([9, 0], [2**-40, 0], [0, 0], [5, 0]))],
                    "Road": [{"id": ids[4 + n], "a": ids[a - 1], "b": ids[b - 1], "cost": c} for n, (a, b, c) in enumerate([(1, 2, 1), (1, 3, 1), (2, 4, cost)])]}
            made = case(text, None, schema, rows)
            with mock.patch.object(Checks, "steps", 2):     # So it always takes the closer look.
                asked = checks.ask(made)
            for ends, wrong in wanted.items():
                reply = {"columns": [["e", "int"]], "rows": [[n] for n in ends], "changed": 0}
                checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: reply, dump=lambda: asked.dump)
                with self.subTest(cost=cost, ends=ends):
                    if wrong:
                        self.assertRaises(wrong, checks.compare_program, made, asked)
                    else:
                        self.assertEqual(checks.compare_program(made, asked), "agreed")

    def test_a_wrong_order_of_close_scores_has_a_kind_of_its_own(self):
        c = self.looked("d + 1", [[0, 0], [2**-40, 0], [2**-39, 0]])
        answer = Checks(None).ask(c).answer
        for numbers, kind in [((3, 2, 1), "another order"), ((3, 1, 2), "another order"), ((1, 2, 4), "another value"), ((1, 2), "too few rows")]:
            given = {"columns": [["n", "int"], ["d", "float"]], "rows": [[n, (n - 1) * 2**-40] for n in numbers]}
            self.assertEqual(generate.difference(generate.columns(answer), generate.loose(answer), given).kind, kind, numbers)

    def test_a_smaller_insert_still_shows_the_real_difference(self):
        """Without its ID, each run makes an ID from the clock. Then no two runs save the same thing, and that hides the real difference."""
        class Odd:
            def check(self, c):
                first, second = (Checks(None).ask(c).dump for _ in range(2))
                if first != second:
                    raise Different("Two runs saved different IDs.")
                if any(row["cost"] == 5 for row in first["Shop"]):
                    raise Different("The real difference.")
        made = case(f"insert into Shop set name = 'q', id = '{generate.row_id(9)}', cost = 2 + 3; select name from Shop where cost > 1",
                    rows=ROWS | {"Shop": [row | {"cost": 1} for row in ROWS["Shop"]]})
        found, why = shrink(made, Odd())
        self.assertEqual(why, "The real difference.")
        self.assertIn(f"id = '{generate.row_id(9)}'", found.text)
        self.assertLess(len(found.text), len(made.text))

    def test_a_smaller_case_shows_the_same_mistake(self):
        """A cut can make another mistake. Then the one that was found is lost."""
        class Odd:
            def check(self, c):
                asked = Checks(None).ask(c)
                if asked.code is None and "limit" in c.text:
                    raise Different("The reference answers, and the program says work_limit.", ("code", None, "work_limit"))
                if asked.code:      # Such as a column that a cut took away.
                    raise Different(f"The reference says {asked.code}.", ("code", asked.code, None))
        found, why = shrink(case("select name, cost from Shop where cost > 1 order by name limit 2"), Odd())
        self.assertEqual(why, "The reference answers, and the program says work_limit.")
        self.assertIn("limit", found.text)
        self.assertLess(len(found.text), 40)
        # Cutting the table away makes the reference complain about that instead.
        checks = Checks(self.LIAR + "nothing", codes={"dot_not_allowed": "type_mismatch"})
        self.addCleanup(checks.close)
        checks.program.ask = lambda *_: {"error": {"code": "dot_not_allowed", "message": "No."}}
        made = case("select missing from Shop limit 2")
        self.assertIn("The reference gives unknown_field", self.differs(checks, made) or "nothing")
        self.assertIn("The reference gives unknown_field", shrink(made, checks)[1])
        # If it doesn't happen again, there's nothing to go by, so the case stays whole.
        self.assertEqual(shrink(made, Checks(None)), (made, None))

    def test_a_better_engine_can_answer_when_the_reference_cannot(self):
        trips = [{"id": generate.row_id(10 + i), "src": generate.row_id(1), "dst": generate.row_id(1), "toll": i} for i in range(6)]
        c = case("select hops from cheapest(Trip, toll)", rows=ROWS | {"Trip": trips})
        for steps in ("steps", "more_steps"):
            self.spoil(Checks, steps, lambda old: 300)
        self.assertEqual(Checks(None).work_out(c).code, "work_limit")
        for target in (None, "sqlite", self.LIAR + "nothing"):
            checks = Checks(target)
            self.addCleanup(checks.close)
            self.assertRegex(checks.check(c), "skipped because the reference ran out of steps", target)
        honest = checks.program.ask
        for code, expected in [("divide_by_zero", "skipped"), ("work_limit", "refused"), ("unknown_field", "The reference gives work_limit")]:
            checks.program.ask = lambda *_, code=code: {"error": {"code": code, "message": "No."}}
            with self.subTest(code):
                self.assertIn(expected, self.differs(checks, c) or checks.check(c))
        checks.program.ask = honest

    def test_the_reference_gets_more_steps_before_it_gives_up(self):
        def loops(n):       # Each order of the links is a route, and the reference tries them all.
            trips = [{"id": generate.row_id(10 + i), "src": generate.row_id(1), "dst": generate.row_id(1), "toll": i} for i in range(n)]
            return case("select hops from cheapest(Trip, toll)", rows=ROWS | {"Trip": trips})
        self.assertEqual(Checks(None).ask(loops(7)).code, "work_limit")     # So this does need more than the first try allows.
        self.assertEqual(Checks(None).work_out(loops(7)).answer.rows.first(), [[1]])
        self.assertEqual(Checks(None).work_out(loops(9)).code, "work_limit")

    def test_it_prints_what_it_could_not_check(self):
        """Each reason has a line of its own. A smaller version of a case isn't one more request, so it doesn't count."""
        made = [self.looked("d + 1", [[0, 0], [2**-40, 0], [2**-39, 0]]), self.looked("d", [[n * 2**-44, 0] for n in range(10)]),
                self.looked("d", [[3, 4], [0, 5]])]

        class Three:
            params = {}

            def __init__(self, *_, **more):
                self.left = iter(made * 8)      # The tables only change after every eighth request.

            def data(self):
                self.now = next(self.left)
                return self.now.tables, self.now.rows

            def chance(self, x):
                return False

            def request(self):
                return self.now.request
        output = io.StringIO()
        with mock.patch.object(generate, "Maker", Three), contextlib.redirect_stdout(output):
            generate.main(["--count", "24", "--against", "sqlite"])
        for line in ("24 requests, 16 agreed, 0 differed, 0 refused", "  8 skipped because too many rows are too close to say what order they come in",
                     "  8 of the ones that agreed had rows with scores only just apart, so more than one order was right",
                     "  8 of the ones that agreed had tied rows that should come oldest first, which SQL has no rule about"):
            self.assertIn(line + "\n", output.getvalue())

        def wrong(old):
            def compare(self, c, asked):
                self.notes["was compared"] += 1
                raise Different("It isn't the same.", "answer")
            return compare
        self.spoil(Checks, "compare_sql", wrong)
        output = io.StringIO()
        with mock.patch.object(generate, "Maker", Three), contextlib.redirect_stdout(output):
            generate.main(["--count", "1", "--against", "sqlite"])
        self.assertIn("  1 of the ones that agreed was compared\n", output.getvalue())

    def test_a_crash_is_made_smaller(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = generate.main(["--count", "3", "--stop-after", "1", "--against", f"{sys.executable} {Path(__file__).with_name('liar.py')} crash"])
        self.assertEqual(code, 1)
        self.assertIn("=== Found by generate.py with seed 1\n# The program stopped, with exit code", output.getvalue())
        self.assertIn("1 differed", output.getvalue())


class Mutants(unittest.TestCase):
    def test_the_list(self):
        names = [name for name, *_ in mutants.MISTAKES]
        self.assertGreaterEqual(len(names), 60)
        self.assertEqual(len(names), len(set(names)))

    def test_only_a_real_difference_counts_as_noticing(self):
        options = SimpleNamespace(timeout=10, with_generator=True, against="sqlite", count=40)
        harmless = ("nothing is wrong", "database.py", "class Database:", "class Database:  # The same.")
        self.assertEqual(mutants.try_mistake(harmless, [], options), (None, []))
        wrong = next(m for m in mutants.MISTAKES if m[0] == "where keeps rows that aren't certain")
        broken, caught = mutants.try_mistake(wrong, [], options)
        self.assertIsNone(broken)
        self.assertIn("generate.py: ", caught[0])
        with mock.patch.dict(os.environ, {"PATH": "/nowhere"}):     # No Docker, so the generator can't start.
            options.against = "postgres"
            broken, caught = mutants.try_mistake(harmless, [], options)
        self.assertIn("generate.py broke", broken)
        self.assertEqual(caught, [])

    def test_steps_in_the_right_order_pass(self):
        """If the planted steps were wrong before any swap, a question that notices a swap would prove nothing."""
        questions = [q for q in Reader(mutants.HERE).read_all()[0] if Path(q.file).name[:2] in ("07", "08", "09", "21")]
        self.assertGreater(len(questions), 100)
        options = SimpleNamespace(timeout=20, with_generator=False)
        for kind in ("plain read", "grouped read", "list"):
            with self.subTest(kind):
                right = "steps in the right order", *mutants.in_stages(kind, mutants.STEPS if kind == "grouped read" else mutants.FEWER)
                self.assertEqual(mutants.try_mistake(right, questions, options), (None, []))

    def test_a_late_reply_only_counts_if_it_stays_late(self):
        questions, _ = Reader(mutants.HERE).read_all()
        questions = [q for q in questions if q.title == "Limit and offset"]
        options = SimpleNamespace(timeout=1, with_generator=False)
        def sleepy(seconds):
            return ("replies come late", "evaluate.py", "    def read(self, plan):\n",
                    f"    def read(self, plan):\n        if plan.limit is not None:\n            __import__('time').sleep({seconds})\n")
        self.assertEqual(mutants.try_mistake(sleepy(1.5), questions, options), (None, []))
        self.assertEqual(mutants.try_mistake(sleepy(60), questions, options), (None, ["Limit and offset"]))

    def test_a_late_reply_gets_no_credit_beside_a_real_failure(self):
        questions = [SimpleNamespace(title=x) for x in ("late", "wrong", "right")]
        late, asked = "The program didn't reply within 1 seconds.", []
        def ask_all(some, program, patience=None):
            asked.append(([q.title for q in some], program.timeout))
            return [(q, *{"late": ("failed", late), "wrong": ("failed", "It's 2, not 3.")}.get(q.title, ("passed", ""))) for q in some]
        with mock.patch.object(mutants, "ask_all", ask_all):
            self.assertEqual(mutants.noticing(questions, "x", 1), [questions[1]])
            self.assertEqual(asked, [(["late", "wrong", "right"], 1)])
        def busy(some, program, patience=None):     # Late the first time, and then it gives up on the rest.
            if some[0].title == "late" and program.timeout == 1:
                return [(some[0], "failed", late)]
            return [(q, "failed", "It's 2, not 3.") if q.title == "wrong" else (q, "passed", "") for q in some]
        with mock.patch.object(mutants, "ask_all", busy):
            self.assertEqual(mutants.noticing(questions, "x", 1), [questions[1]])
            self.assertEqual(mutants.noticing([questions[0], questions[2]], "x", 1), [])

    def test_every_mistake_can_still_be_planted(self):
        reference = Path(mutants.__file__).with_name("reference")
        for name, file, old, new in mutants.MISTAKES:
            with self.subTest(name):
                self.assertEqual((reference / file).read_text().count(old), 1)
                compile((reference / file).read_text().replace(old, new), file, "exec")


if __name__ == "__main__":
    unittest.main()
