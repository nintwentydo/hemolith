"""The parts of the evaluator where a mistake would be easy. Expected answers are worked out by hand."""
import json
import random
import unittest

from conformance.reference.serve import Server
from conformance.reference.text import RESERVED

SHOP = """
create table Customer (email text unique, name text, phone text optional, boss references Customer optional inverse staff);
create table Post (title text);
create table Photo (title text);
create table Item (
  number int unique, customer references Customer inverse items, status enum('open', 'paid', 'done') default 'open',
  price decimal(2), qty int check (qty > 0), rate float optional, due date optional, at timestamp optional,
  clock time optional, data json optional, raw bytes optional, order int optional, flag boolean default false,
  about references Post | Photo optional inverse items on delete set null);
create table Tag (item references Item inverse tags on delete cascade, word text, unique (item, word));
create table Person (name text unique);
create table Knows (a references Person, b references Person, since int optional, unique (a, b),
  between a and b inverse friends);
create table Road (number int unique, start references Person inverse out, stop references Person inverse into,
  cost int check (cost >= 0), toll int, from start to stop)
"""


def row_id(n):
    return f"019b0000-0000-7000-8000-{n:012x}"


ANA, BO, CY = row_id(1), row_id(2), row_id(3)
P = {name: row_id(20 + i) for i, name in enumerate("pqrst")}


def item(n, customer, price, qty, **more):
    return {"id": row_id(100 + n), "number": n, "customer": customer, "price": price, "qty": qty,
            "status": "open", "flag": False, **more}


ROWS = {
    "Customer": [{"id": ANA, "email": "ana", "name": "Ana", "phone": "1"},
                 {"id": BO, "email": "bo", "name": "Ana", "boss": ANA}, {"id": CY, "email": "cy", "name": "Cy", "boss": ANA}],
    "Post": [{"id": row_id(10), "title": "P"}], "Photo": [{"id": row_id(10), "title": "Q"}],
    "Item": [item(1, ANA, "8.00", 2, rate=0.1, order=5, about={"table": "Post", "id": row_id(10)}),
             item(2, ANA, "9.50", 1, rate=0.2, status="paid", flag=True, about={"table": "Photo", "id": row_id(10)}),
             item(3, BO, "8.00", 4, rate=0.3, status="done", due="2026-01-31", data={"a": [1]}, raw="00ff")],
    "Tag": [{"id": row_id(200), "item": row_id(101), "word": "x"}, {"id": row_id(201), "item": row_id(101), "word": "y"}],
    "Person": [{"id": id, "name": name} for name, id in P.items()],
    "Knows": [{"id": row_id(300 + i), "a": P[a], "b": P[b], "since": i} for i, (a, b) in enumerate(["pq", "rp", "qs", "tt"])],
    "Road": [{"id": row_id(400 + n), "number": n, "start": P[a], "stop": P[b], "cost": c, "toll": 1}
             for n, a, b, c in [(1, "p", "q", 5), (2, "p", "q", 5), (3, "q", "q", 0), (4, "q", "r", 7), (5, "r", "p", 1)]],
}


class Case(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.assertEqual(self.send({"open": {"schema": SHOP, "rows": ROWS}}), {"ok": True})

    def send(self, message):
        return self.server.answer(json.dumps(message).encode())

    def dump(self):
        return json.dumps(self.send({"dump": True}), sort_keys=True)

    def ask(self, text, **params):
        return self.send({"ask": text, "params": params})

    def gives(self, text, rows, types=None, **params):
        reply = self.ask(text, **params)
        self.assertEqual(json.dumps(reply.get("rows")), json.dumps(rows), (text, reply))
        if types:
            self.assertEqual([t for _, t in reply["columns"]], types, text)

    def refuses(self, code, *texts, **params):
        for text in texts:
            with self.subTest(text[:200]):
                before = self.dump()
                reply = self.ask(text, **params)
                self.assertEqual(reply.get("error", {}).get("code"), code, reply)
                self.assertTrue(reply["error"]["message"])
                self.assertEqual(before, self.dump())


class Names(Case):
    def test_own_fields_beat_everything_outside(self):
        # `name` inside means the friend's. An alias called `word` loses to Tag's own field.
        self.gives("select number from Item as word where exists(tags where word = 'x')", [[1]])
        self.gives("select name from Customer as c where exists(staff where boss = c) order by name", [["Ana"]])
        self.refuses("unknown_field", "select email from Customer where exists(items where email = 'ana')")
        self.refuses("duplicate_name", "select number from Item as price", "select number, number from Item",
                     "select number from Item as i where exists(tags as i where word = 'x')")

    def test_headings(self):
        reply = self.ask("select customer.name, (qty), qty  +  1, one(Post).title, $n from Item limit 1", n=1)
        self.assertEqual([h for h, _ in reply["columns"]], ["name", "(qty)", "qty  +  1", "title", "$n"])
        self.gives("select number, 0 - number as price from Item order by price", [[3, -3], [2, -2], [1, -1]])
        self.gives("select customer.email as customer, count(*) as n from Item group by customer order by customer.name, n",
                   [["bo", 1], ["ana", 2]])
        self.gives("select customer.email, sum(qty) as qty from Item group by customer order by sum(qty)",
                   [["ana", 3], ["bo", 4]])
        self.refuses("unknown_field", "select qty as amount from Item where amount > 1",
                     "select qty as amount from Item group by amount",
                     "select qty as amount from Item group by qty having amount > 1")

    def test_order_can_be_a_name(self):
        self.gives("select order from Item order by order, number", [[5], [None], [None]])
        self.refuses("reserved_name", "select number as having from Item", "create table All (a int)", "create table T (references int)")
        self.refuses("syntax", "create table T (from text)", "create table T (a int, unique int)", "create table T (a int, constraint x unique (a))")

    def test_two_way_ends_cannot_be_read(self):
        self.refuses("unsupported", "select a.name from Knows", "select since from Knows where b is null",
                     "select first.a.name from paths(Knows, 1)", "update Knows set a = b where true")
        self.refuses("unsupported", "select about.title from Item", "select now() as n from Item",
                     "select number from Item where exists(reachable(Road))")


class Values(Case):
    def test_a_number_that_cannot_be_kept_says_why_in_its_own_words(self):
        for text, word in [("1e400", "float"), ("1e-400", "float"), ("0.12345678901234567890123456789", "28 digits")]:
            error = self.ask(f"select {text} as x from Item")["error"]
            self.assertEqual((error["code"], word in error["message"]), ("bad_value", True), error)

    def test_missing_values_in_each_connective(self):
        for text, value in [("$x and false", False), ("$x and true", None), ("$x or true", True),
                            ("$x or false", None), ("not $x", None), ("null + 1", None), ("(order > 1) is null", True),
                            ("not (order > 1)", None), ("order != 1", None), ("order is not null", False)]:
            with self.subTest(text):
                self.gives(f"select {text} as x from Item where number = 2", [[value]], x=None)
        self.refuses("type_mismatch", "select number from Item where null", "select number from Item where null or true",
                     "select not null as x from Item")
        self.gives("select number from Item where order != $x or order = $x", [], x=None)
        self.refuses("use_is_null", "select number from Item where order = null", "select number from Item where (null) != order",
                     "select number from Item where order < null")

    def test_left_to_right(self):
        self.gives("select number from Item where false and 1 / 0 = 1", [])
        self.gives("select number from Item where (true or 1 / 0 = 1) and number = 1", [[1]])
        self.refuses("divide_by_zero", "select number from Item where 1 / 0 = 1 and false",
                     "select number from Item where $x and 1 / 0 = 1", x=None)

    def test_exact_numbers(self):
        self.gives("select 7 / 2 as a, 6 / 3 as b, price * 1.5 as c, price + 1.125 as d, -price as e from Item where number = 2",
                   [["3.5", "2", "14.250", "10.625", "-9.50"]], ["decimal", "decimal", "decimal(3)", "decimal(3)", "decimal(2)"])
        self.gives("select sum(price), avg(price), min(price), sum(price * qty) from Item where number != 3",
                   [["17.50", "8.75", "8.00", "25.50"]], ["decimal(2)", "decimal", "decimal(2)", "decimal(2)"])
        self.refuses("inexact", "select 1 / 3 as x from Item", "select avg(qty) from Item",
                     "select 1 / 536870912 as x from Item")
        self.refuses("number_overflow", "select 9223372036854775807 + qty as x from Item",
                     "select -(-9223372036854775807 - 1) as x from Item",
                     "select 999999999999999999999999999.9 * 8 as x from Item",
                     "select sum(9223372036854775807) from Item", "select rate + $x * 10 as x from Item", x=1.7e308)
        self.gives("select sum(9223372036854775807 * (2 - number)) as x from Item", [[0]])
        self.gives("select 9007199254740991 as a, 9007199254740992 as b from Post", [[9007199254740991, "9007199254740992"]])
        self.refuses("bad_value", "select 9223372036854775808 as x from Item", "select -9223372036854775809 as x from Item",
                     "select 1." + "0" * 29 + " as x from Item", "select " + "9" * 5000 + " as x from Item",
                     "select " + "9" * 5000 + ".5 as x from Item")

    def test_floats_stay_apart(self):
        # 0.1 + 0.2 + 0.3 is 0.6 when it's rounded once, and 0.6000000000000001 when it's rounded twice.
        self.gives("select sum(rate) from Item", [[0.6]], ["float"])
        self.gives("select number from Item where rate = 0.1", [[1]])
        self.gives("select rate * 0 - 0 as x from Item where number = 1", [[0.0]])
        self.gives("select -(rate * 0) as x, sum(rate) as y from Item where number = 9 group by rate", [])
        self.gives("select -(rate * 0) as x from Item where number = 1", [[0.0]])
        self.gives("select sum(rate) as x from Item where false", [[0.0]])
        self.refuses("type_mismatch", "select rate + qty as x from Item", "select number from Item where rate > price",
                     "select number from Item where qty > $x", "update Item set price = $x where true", x=1.5)

    def test_text_takes_the_type_it_meets(self):
        self.gives("select number from Item where due = '2026-01-31' and raw = '00FF' and status = 'done' and customer = $c", [[3]], c=BO.upper())
        self.gives("select number from Item where qty = $n or price = $p", [[1], [2]], n="2", p="9.500")
        self.refuses("bad_value", "select number from Item where due = '2026-02-30'", "select number from Item where status = 'opne'",
                     "select number from Item where customer = 'Ana'", "select number from Item where at = '2026-01-01T00:00:00'",
                     "select number from Item where clock = '9:30:00'", "select number from Item where qty = $n",
                     "update Item set price = 1.255 where false", n="lots")
        self.refuses("type_mismatch", "select number from Item where qty = '2'", "select number from Item where due = customer.name",
                     "select number from Item where data = '{}'", "select number from Item where customer = about")

    def test_times(self):
        self.ask("update Item set at = $t, clock = '09:30:00.500' where number = 1", t="2026-01-01T09:30:00.25+10:30")
        self.gives("select at, clock from Item where number = 1", [["2025-12-31T23:00:00.25Z", "09:30:00.5"]])
        self.refuses("bad_value", "update Item set at = $t where true", t="0001-01-01T00:00:00+01:00")
        self.refuses("bad_value", "update Item set at = '2026-01-01T00:00:00.1234567Z' where true")
        for zone in ("+16:00", "-16:00", "+24:00", "+25:00", "+00:60", "+99:99"):
            self.refuses("bad_value", "update Item set at = $t where true", t=f"2026-01-01T00:00:00{zone}")
        self.assertEqual(self.ask("update Item set at = $t where number = 1", t="2026-01-01T00:00:00-15:59"), {"changed": 1})
        self.gives("select at from Item where number = 1", [["2026-01-01T15:59:00Z"]])

    def test_enums_sort_as_declared_and_text_by_code_point(self):
        self.gives("select status from Item order by status desc", [["done"], ["paid"], ["open"]])
        self.gives("select max(status), min(flag) from Item where status < 'done'", [["paid", False]])
        for name in ("\U0001f600", "\uffff", "a", "Z", "e\u0301", "\u00e9", "a\u0000"):
            self.ask("insert into Post set title = $t", t=name)
        self.gives("select title from Post order by title", [[x] for x in ["P", "Z", "a", "a\0", "e\u0301", "\u00e9", "\uffff", "\U0001f600"]])


class Totals(Case):
    def test_empty_and_missing(self):
        self.gives("select sum(qty), sum(price), avg(qty), min(qty), count(*), count(qty) from Item where false",
                   [[0, "0.00", None, None, 0, 0]])
        self.gives("select sum(order), sum(order + 1) from Item where number > 1", [[None, None]])
        self.gives("select sum(order), count(order), count(*) from Item", [[5, 1, 3]])
        self.gives("select qty from Item where false group by qty", [])

    def test_groups(self):
        self.gives("select customer.name, sum(qty) as n from Item group by customer order by n", [["Ana", 3], ["Ana", 4]])
        self.gives("select order, count(*) as n from Item group by order order by order", [[5, 1], [None, 2]])
        self.gives("select qty + 1 as a, qty + 1 + count(*) as b from Item group by qty + 1 order by a", [[2, 3], [3, 4], [5, 6]])
        self.gives("select s.number, count(Tag where item = s) as n from Item as s where number = 1 group by s", [[1, 2]])
        self.refuses("not_fixed", "select number, count(*) from Item", "select qty + 2 as x from Item group by qty + 1",
                     "select customer.name, count(tags) as n from Item group by customer",
                     "select count(*), count(Tag where item = s) as n from Item as s",
                     "select customer.name from Item group by customer order by number")
        self.refuses("bad_sort", "select qty from Item order by 1", "select count(*) from Item group by 1",
                     "select qty from Item order by $x", x=1)

    def test_having(self):
        self.gives("select customer.email, sum(qty) as n from Item group by customer having sum(qty) > 3", [["bo", 4]])
        # The group having drops would divide by zero if its columns were worked out.
        self.gives("select 12 / (sum(qty) - 3) as x from Item group by customer having sum(qty) != 3", [["12"]])
        self.refuses("having_needs_group", "select number from Item having number > 1")
        self.refuses("misplaced_total", "select number from Item where sum(qty) > 1", "select sum(sum(qty)) from Item",
                     "select list(sum(qty) from items) as x from Customer", "update Item set qty = sum(qty) where true")

    def test_limit_comes_after_columns(self):
        self.refuses("divide_by_zero", "select 1 / (number - 3) as x from Item order by number limit 1")

    def test_repeats(self):
        self.refuses("repeats", "select sum(customer.boss.id) from Item".replace("customer.boss.id", "item.qty").replace("Item", "Tag"),
                     "select sum(item.qty * 2) from Tag", "select sum(sum(i.qty from tags)) from Item as i",
                     "select sum(sum(qty from item.customer.items)) from Tag")
        self.gives("select sum(all item.qty) from Tag", [[4]])
        self.gives("select sum(sum(qty * price from items)) from Customer", [["57.50"]])
        self.refuses("distinct_total", "select sum(distinct qty) from Item")
        self.refuses("count_row", "select count(customer) from Item")
        self.gives("select count(distinct customer), count(distinct customer.name) from Item", [[2, 1]])

    def test_lists(self):
        self.gives("select email, list(number, status from items order by number desc limit 1) as x from Customer order by email",
                   [["ana", [[2, "paid"]]], ["bo", [[3, "done"]]], ["cy", []]], ["text", "list(int, enum)"])
        self.gives("select list(distinct price from Item order by price desc limit 2) as x from Post", [[["9.50", "8.00"]]])
        self.refuses("distinct_order", "select list(distinct price from Item order by qty) as x from Post",
                     "select distinct price from Item order by qty")
        self.refuses("syntax", "select sum(qty from items limit 1) from Customer", "select list(qty) from Item",
                     "select number from Item limit number", "select number from Item where exists(tags limit 1)")
        self.refuses("type_mismatch", "select distinct list(word from tags) as x from Item",
                     "select number from Item where list(word from tags) = list(word from tags)",
                     "select number from Item where exists(customer)", "select distinct data from Item")
        self.refuses("bad_count", "select number from Item limit -1", "select number from Item limit 1.5",
                     "select number from Item limit $n", "select hops from paths(Road, 0)", n=None)
        self.gives("select number from Item order by number desc limit 1 offset 1", [[2]])

    def test_many_and_whole_rows(self):
        self.refuses("many_rows", "select items.number from Customer", "select items from Customer",
                     "select email from Customer where items", "select customer.items from Item")
        self.refuses("whole_row", "select customer from Item", "select number from Item order by customer",
                     "select max(customer) from Item", "select number from Item where customer < customer.boss")
        self.refuses("same_both_sides", "select number from Item where customer = customer",
                     "select number from Item as i where i.qty = qty",
                     "select number from Item where exists(Tag as t where t.item = item)")


class OnlyOne(Case):
    def test_one_is_looked_up_first(self):
        self.refuses("not_one", "select number from Item where false and customer = one(Customer where email = 'zed')",
                     "update Item set customer = one(Customer where name = 'Ana') where false",
                     "select one(Customer where email = 'zed').name from Tag where word = 'none'")
        self.gives("select number from Item where false and exists(customer.items where number = one(customer.staff).email.x)".replace(
            "number = one(customer.staff).email.x", "customer = one(customer.staff)"), [])
        self.refuses("not_one", "update one Item set qty = 1 where price = 8.00", "delete one from Item where number = 9")


class Routes(Case):
    def test_links_are_used_once(self):
        ask = "select list(number from edges) as x from {} where start.name = 'p' and end.name = 'r' order by first.number, hops"
        self.gives(ask.format("shortest(Road)"), [[[1, 4]], [[2, 4]]])
        self.gives(ask.format("cheapest(Road, cost)"), [[[1, 4]], [[1, 3, 4]], [[2, 4]], [[2, 3, 4]]])
        self.gives(ask.format("paths(Road, 5)"), [])        # 1, 4, 5, 2, 4 would use road 4 twice.
        self.gives("select hops, list(name from nodes) as x from paths(Road, 6)", [])
        self.gives("select end.name, hops from reachable(Road) where start.name = 'p' order by name", [["p", 3], ["q", 1], ["r", 2]])

    def test_two_way(self):
        self.gives("select name, count(friends) as n, count(distinct friends) as d from Person order by name",
                   [["p", 2, 2], ["q", 2, 2], ["r", 1, 1], ["s", 1, 1], ["t", 1, 1]])
        self.gives("select end.name from paths(Knows, 2) where start.name = 'p' order by name", [["s"]])
        self.gives("select hops from paths(Knows, 1) where start.name = 't'", [[1]])
        self.refuses("unique_clash", f"insert into Knows set a = '{P['q']}', b = '{P['p']}'")

    def test_refusals(self):
        self.refuses("bad_ends", "select hops from reachable(Item)")
        self.refuses("bad_cost", "select hops from cheapest(Road, toll)")
        self.refuses("unknown_field", "select nodes from reachable(Road)", "select hops from cheapest(Road, price)")
        self.refuses("unknown_function", "select hops from walks(Road)", "select lower(name) from Person")

    def test_work_limit(self):
        self.server.db.most_work = 20
        self.refuses("work_limit", "select count(*) from paths(Road, 4)")


class Changes(Case):
    def test_old_state(self):
        self.assertEqual(self.ask("update Item set qty = number, number = qty + 10 where qty > 1"), {"changed": 2})
        self.gives("select number, qty from Item order by number", [[2, 1], [12, 1], [14, 3]])

    def test_rules_at_the_end(self):
        self.assertEqual(self.ask("update Item set number = 2 where number = 1; update Item set number = 1 where number = 2 and qty = 1"),
                         {"changed": 2})
        self.refuses("unique_clash", "update Item set number = 2 where number = 1")
        self.refuses("check_failed", "update Item set qty = 0 where number = 1; update Item set qty = 1 where number = 1")
        self.refuses("needs_value", "insert into Post set title = null", "update Post set title = null where true",
                     "insert into Item set number = 4")
        self.refuses("missing_row", f"insert into Tag set item = '{row_id(999)}', word = 'z'")
        self.refuses("id_fixed", f"update Post set id = '{row_id(999)}' where true")

    def test_delete_rules(self):
        self.assertEqual(self.ask("delete from Item where number = 1"), {"changed": 1})
        self.gives("select count(*) from Tag", [[0]])
        self.assertEqual(self.ask("delete from Photo where true"), {"changed": 1})
        self.gives("select count(*), count(distinct about) from Item", [[2, 0]])
        before = self.dump()
        reply = self.ask("delete from Customer where email = 'ana'")
        self.assertEqual(reply["error"]["blockers"], [{"table": "Customer", "field": "boss", "count": 2},
                                                      {"table": "Item", "field": "customer", "count": 1}])
        self.assertEqual(before, self.dump())
        self.refuses("delete_blocked", "delete from Customer where true; select email from Customer")
        self.assertEqual(self.ask("delete from Customer where true; delete from Item where true"), {"changed": 5})

    def test_used_ids(self):
        new = row_id(999)
        self.refuses("id_taken", f"insert into Post set id = '{row_id(10)}', title = 'x'",
                     f"insert into Post set id = '{new}', title = 'x'; delete from Post where id = '{new}'; insert into Post set id = '{new}', title = 'x'")
        # The refusal above mustn't leave the ID marked as used.
        self.assertEqual(self.ask(f"insert into Post set id = '{new}', title = 'x'; delete from Post where id = '{new}'"), {"changed": 2})
        self.refuses("id_taken", f"insert into Post set id = '{new}', title = 'x'")
        self.refuses("bad_value", "insert into Post set id = '00000000-0000-4000-8000-000000000000', title = 'x'")

    def test_a_failure_leaves_no_table(self):
        self.refuses("not_one", "create table Extra (n int); delete one from Extra where true")
        self.assertEqual(self.ask("create table Extra (n int, on references Post inverse extras)"), {"changed": 0})
        self.gives("select count(extras) as n from Post", [[0]])

    def test_whole_request_first(self):
        self.refuses("unknown_field", "delete one from Post where title = 'none'; select nonsense from Post")
        self.refuses("syntax", "select nonsense from Post; selec")


class Declaring(Case):
    def test_rules_that_cannot_work(self):
        for code, body in [
            ("bad_rule", "a decimal(29)"), ("bad_rule", "a int default 'x'"), ("bad_rule", "a decimal(2) default 1.255"),
            ("bad_rule", "a date default now()"), ("bad_field_option", "a references Post on delete set null"),
            ("bad_rule", "a references Post, check (a.title = 'x')"), ("bad_rule", "a int, check (exists(Post))"),
            ("bad_rule", "a json unique"), ("bad_rule", "a int check (a > $x)"),
            ("bad_rule", "a references Post, b references Post, unique (a), between a and b"),
            ("type_mismatch", "a int check (a + 1)"), ("unknown_field", "a int, unique (a, b)"),
            ("bad_ends", "a references Post, from a to a"), ("bad_ends", "a references Post, b int, from a to b"),
            ("bad_ends", "a references Post, b references Post optional, from a to b"),
            ("bad_ends", "a references Post, b references Photo, between a and b"),
            ("bad_ends", "a references Post | Photo, b references Post, from a to b"),
            ("duplicate_name", "id int"), ("duplicate_name", "a int, a text"), ("duplicate_name", "a references Post inverse title"),
            ("duplicate_name", "a references Post inverse items"), ("duplicate_name", "a enum('x', 'x')"),
            ("unknown_table", "a references Nothing"), ("syntax", "a integer"), ("syntax", "a decimal"), ("bad_field_option", "a int unique unique"),
            ("bad_field_option", "a int on delete cascade"), ("bad_field_option", "a int check (a > 1) check (a < 9)"), ("syntax", ""), ("syntax", "a enum()"),
        ]:
            self.refuses(code, f"create table T ({body})")

    def test_tables_that_need_each_other(self):
        self.assertEqual(self.ask("create table A (b references B inverse many); create table B (a references A optional inverse all_of)"), {"changed": 0})
        self.gives("select count(many) as n from B", [])

    def test_starting_values(self):
        self.ask("create table T (n int, a int default -5, b decimal(2) default 1.5, c float default 1, d timestamp default now(), e timestamp default now(), f json default '[1]')")
        self.ask("insert into T set n = 1; insert into T set n = 2, a = 7")
        self.gives("select a, b, c, f from T order by n", [[-5, "1.50", 1.0, [1]], [7, "1.50", 1.0, [1]]])
        self.gives("select count(*) from T where d = e", [[2]])
        self.gives("select count(distinct d) from T", [[1]])


class SmallRules(Case):
    """One short check for each rule that nothing above looks at."""

    def test_precedence_and_quotes(self):
        self.gives("select number from Item where true or false and false order by number", [[1], [2], [3]])
        self.gives("select 2 + 3 * 4 - 10 / 5 as x, COUNT(*) as n from Post", [["12", 1]])
        self.gives("select 'it''s' as x from Post", [["it's"]])
        self.gives("select number from Item where not number = 1 and not not number < 3", [[2]])
        self.refuses("syntax", "select number from Item where 1 < number < 3", "select number from Item where flag = not flag")
        self.refuses("needs_where", "delete from Item", "update Item set qty = 1; select number from Item")
        self.gives("select -9223372036854775808 as x from Post", [["-9223372036854775808"]])
        self.refuses("bad_value", "update Item set data = 'null' where true")

    def test_text_beside_a_float(self):
        for value in ("5", "hello", ""):
            self.refuses("type_mismatch", "select rate + $x as a from Item", "select 1 - $x + rate as a from Item", x=value)

    def test_a_number_that_never_fits_is_said_plainly(self):
        reply = Server().answer(b'{"open": {"schema": "create table T (f float)", "rows": {"T": [{"id": "%s", "f": 1%s}]}}}'
                                % (row_id(1).encode(), b"0" * 400))
        self.assertEqual(reply["error"]["code"], "bad_value")
        self.assertIn("too big", reply["error"]["message"])
        self.assertNotIn("Unkept", reply["error"]["message"])

    def test_leading_zeros(self):
        # Python won't read more than 4,300 digits, so these used to crash.
        zeros = "0" * 5000
        self.gives("select number from Item where number = $n and price = $p limit $n", [[1]], n=zeros + "1", p=zeros + "8.00")
        self.gives("select count(*) as n from paths(Road, $n)", [[5]], n=zeros + "1")
        self.refuses("syntax", *(f"select {n} as a from Post" for n in (zeros, zeros + "1", f"-{zeros}1", f"{zeros}1.50")), f"select title from Post limit {zeros}1",
                     f"select count(*) as n from paths(Road, {zeros}1)", f"create table Z (d decimal({zeros}1))", f"create table Z (n int default {zeros}2)")
        self.refuses("bad_value", f"select {'1' * 5000} as a from Post", f"select 0.{zeros} as a from Post")
        self.refuses("bad_count", "select title from Post limit $n", n="1" * 5000)
        self.assertEqual(self.send({"open": {"schema": "create table T (n int, d decimal(1))",
                                             "rows": {"T": [{"id": row_id(1), "n": zeros + "7", "d": f"-{zeros}1.5"}]}}}), {"ok": True})
        self.gives("select n, d from T", [[7, "-1.5"]])

    def test_params_have_to_be_an_object(self):
        for given, fine in [("{}", True), ("null", True), ("[]", False), ("false", False), ("0", False), ("0.0", False), ('""', False), ('"x"', False), ("[1]", False)]:
            reply = self.server.answer(b'{"ask": "select title from Post", "params": %s}' % given.encode())
            self.assertEqual(reply.get("error", {}).get("code"), None if fine else "syntax", given)
        self.assertEqual(self.server.answer(b'{"ask": "select title from Post"}')["rows"], [["P"]])

    def test_a_float_and_a_text_parameter(self):
        for text in ("select rate + $n as a from Item", "select $n * rate as a from Item"):
            error = self.ask(text, n="1")["error"]
            self.assertEqual(error["code"], "type_mismatch")
            self.assertIn("$n is text", error["message"])
            self.assertIn("no quotes", error["message"])
        self.refuses("type_mismatch", "select rate + $n as a from Item", n="ten")

    def test_uncertain_conditions(self):
        self.gives("select count(items where order != 1) as n from Customer where email = 'ana'", [[1]])
        self.gives("select customer.email from Item group by customer having max(order) != 1", [["ana"]])
        self.assertEqual(self.ask("create table C (n int optional check (n > 1)); insert into C set n = null"), {"changed": 1})

    def test_totals_on_the_way(self):
        self.ask("create table N (o int, n int optional, f float optional)")
        for i, (n, f) in enumerate([(2**62, 0.1), (2**62, 0.2), (-5, 0.3), (None, None)]):
            self.assertEqual(self.ask("insert into N set o = $i, n = $n, f = $f", i=i, n=n, f=f), {"changed": 1})
        self.gives("select sum(n), sum(f), avg(f) from N", [[str(2**63 - 5), 0.6, 0.2]])
        self.gives("select avg(o), avg(n) from N where o > 1", [["2.5", "-5"]])
        self.gives("select o from N where o > 1 order by n desc", [[2], [3]])
        self.gives("select n is null as x from N where o > 1 order by n", [[False], [True]])

    def test_repeats_and_limits(self):
        self.gives("select distinct order > 9 as x from Item order by x", [[False], [None]])
        self.gives("select distinct price from Item order by price", [["8.00"], ["9.50"]])
        self.gives("select list(distinct customer.name from Item) as x from Post", [[["Ana"]]])
        self.refuses("divide_by_zero", "select 1 / (number - 3) as x from Item limit 1")
        self.gives("select list(word from tags) as x from Item where number = 2", [[[]]])

    def test_more_routes(self):
        self.gives("select list(since from edges) as x from paths(Knows, 2) where start.name = 'r'", [[[1, 0]]])
        self.gives("select list(since from edges) as x from shortest(Knows) where start.name = 's' and end.name = 'r'", [[[2, 0, 1]]])
        self.refuses("bad_ends", "create table Seen (who references Person, road references Road, from who to road); "
                     "select hops from reachable(Seen)")
        self.refuses("bad_cost", "create table Way (a references Person, b references Person, c int optional check (c >= 0), "
                     "from a to b); select hops from cheapest(Way, c)")

    def test_costs_at_the_end_of_int(self):
        self.ask("update Road set cost = $m where number = 1 or number = 5", m=2**63 - 1)
        # q to r to p costs more than an int holds, and it's the only way from q to p.
        self.refuses("number_overflow", "select hops from cheapest(Road, cost)")
        self.ask("update Road set cost = 1 where number = 5")
        # Road 1 and then 4 costs too much for an int, but road 2 is cheaper, so that doesn't matter.
        self.gives("select list(number from edges) as x from cheapest(Road, cost) where start.name = 'p' and end.name = 'r' order by hops",
                   [[[2, 4]], [[2, 3, 4]]])

    def test_more_changes(self):
        self.gives("update Item set qty = one(Item as i where i.number = 1).qty + 1 where true; select sum(qty) from Item", [[9]])
        self.gives("update Item set qty = sum(qty from Item) where true; select distinct qty from Item", [[9]])
        self.assertEqual(self.ask("select number from Item; update Item set qty = 1 where number = 1"), {"changed": 1})
        self.ask("create table Leaf (tag references Tag on delete cascade)")
        self.ask("insert into Leaf set tag = one(Tag where word = 'x')")
        self.assertEqual(self.ask("delete from Item where number = 1"), {"changed": 1})
        self.gives("select count(*) from Leaf", [[0]])
        self.ask("create table Pin (post references Post optional on delete set null, n int optional, check (post is not null or n > 0), unique (post, n))")
        self.ask("insert into Pin set post = one(Post), n = 0")
        self.refuses("check_failed", "delete from Post where true")
        self.assertEqual(self.ask("insert into Pin set post = one(Post); insert into Pin set post = one(Post)"), {"changed": 2})
        self.ask("create table D (n int optional default 5)")
        self.gives("insert into D set n = null; insert into D set n = 1; select n from D order by n", [[1], [None]])


class Hostile(Case):
    def test_nesting(self):
        for open, close in [("(", ")"), ("not ", ""), ("- ", ""), ("exists(tags where ", ")"), ("sum(", " from Item)"), ("", " + 1")]:
            inner = "true" if open[:1] in ("n", "e") else "1"
            for n in (129, 3000, 20_000):
                text = f"select {open * n}{inner}{close * n} as x from Item"
                self.assertEqual(self.ask(text)["error"]["code"], "too_deep", open)
        self.gives("select " + "(" * 128 + "1" + ")" * 128 + " as x from Post", [[1]])
        self.gives("select title from Post where " + "not " * 126 + "true", [["P"]])
        self.gives("select " + "1 + " * 127 + "1 as x from Post", [[128]])
        self.gives("select title from Post where " + "title = 'x' or " * 20000 + "title = 'P'", [["P"]])

    def test_bad_lines(self):
        for raw in [b"", b"\xff\xfe", b"[]", b"{", b'{"ask": 1}', b'{"ask": "select 1", "params": [1]}', b"[" * 100000,
                    b'{"ask": "select \\ud800 from Item"}', b'{"open": {"rows": {"X": 1}}}', b"null", b'{"ask": "' + b"(" * 200000 + b'"}',
                    b'{"ask": "select $x as x from Post", "params": {"x": ' + b"9" * 50000 + b"}}",
                    b'{"ask": "select $x as x from Post", "params": {"x": 1e999}}',
                    b'{"ask": "select $x as x from Post", "params": {"x": NaN}}',
                    b'{"ask": "select $x as x from Post", "params": {"x": "\\udc00"}}',
                    b'{"ask": "select $x as x from Post", "params": {"x": ' + b"[" * 500 + b"]" * 500 + b"}}",
                    b'{"ask": "select title from Post limit $x", "params": {"x": "' + b"9" * 50000 + b'"}}']:
            with self.subTest(raw[:60]):
                self.assertIn("error", self.server.answer(raw))

    def test_mangled_requests_never_crash(self):
        """Swaps, drops and adds words in requests that work. A refusal has to leave everything alone."""
        good = """select number, customer.name as c, count(tags) from Item where qty > 1 and not (order is null) order by c desc, number limit 2
            select customer.name, sum(qty) as n, max(price) from Item group by customer having count(*) > 1 order by n
            select distinct status, qty * price + 1.5 as x from Item where due = '2026-01-31' or rate < 2
            select list(number, status from items order by number limit $n) as x from Customer as c where exists(items where customer = c)
            select list(name from nodes), sum(cost from edges) from cheapest(Road, cost) where start.name = 'p' order by first.number
            select end.name, hops from paths(Knows, 2) where start = one(Person where name = 'p')
            update one Item set qty = qty + $n, customer = one(Customer where email = 'bo') where number = 1; select sum(qty) from Item
            delete from Photo where title = 'Q'; delete one from Item where number = 2
            insert into Item set number = 4, customer = one(Customer where email = $t), price = 2.50, qty = 1, due = '2026-01-01'
            create table T (a int unique default 1 check (a > 0), b references Post inverse ts on delete cascade, unique (a, b))"""
        good = [line.split() for line in good.replace("(", "( ").replace(")", " )").replace(",", " ,").splitlines()]
        words = [w for line in good for w in line] + ["null", "avg(", "all", "$z", "0", "/", "-", "about", "data", "a", "id", ".", "=", "tags"]
        rng = random.Random(1)

        def kind(word):
            """Most swaps are like for like, so the request still parses and gets as far as names, types and rows."""
            if word.endswith("("):
                return "function"
            if word[0] in "'$0123456789":
                return "value"
            return "name" if word.replace(".", "").isidentifier() and word.lower() not in RESERVED else word

        before, seen = self.dump(), {}
        for _ in range(8000):
            text = list(rng.choice(good))
            for _ in range(rng.choice([1, 1, 1, 2, 3])):
                at = rng.randrange(len(text))
                if rng.random() < 0.1:
                    text[at:at + rng.choice([0, 1, 1])] = [rng.choice(words)] * rng.choice([0, 1, 1, 1])
                    text = text or ["select"]
                else:
                    text[at] = rng.choice([w for w in words if kind(w) == kind(text[at])] or [text[at]])
            reply = self.ask(" ".join(text), n=1, t="bo", z=None)
            code = reply.get("error", {}).get("code", "worked")
            seen[code] = seen.get(code, 0) + 1
            if code != "worked":
                self.assertEqual(before, self.dump(), " ".join(text))
            elif "columns" not in reply or reply["changed"]:
                self.setUp()
                before = self.dump()
        self.assertGreater(len(seen), 25, seen)
        self.assertGreater(seen["worked"], 1000)


if __name__ == "__main__":
    unittest.main()
