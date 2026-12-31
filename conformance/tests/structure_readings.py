"""One test for each reading about changing the structure. test_readings.py runs them with the rest."""
import json

from conformance.reference.serve import Server

BASE = """create type Status as enum ('open', 'shut');
create table Shop (n int);
create table Bin (n int);
create table Item (n int, c int, d decimal(2), f float, t text, s enum('a', 'b'), st Status, r references Shop optional inverse items,
  b references Bin optional, j json optional);
create table Knows (x references Shop, y references Shop, k int);
"""
ROW = "insert into Item set n = 1, c = 5, d = 2.50, f = 1, t = 'x', s = 'a', st = 'open'"
SHOPS = ("insert into Shop set n = 1; insert into Shop set n = 2; insert into Knows set x = one(Shop where n = 1), y = one(Shop where n = 2), k = 1; "
         "insert into Knows set x = one(Shop where n = 2), y = one(Shop where n = 1), k = 1")


class StructureReadings:
    def tries(self, code, *asks):
        """Runs some requests on a new database. All but the last have to work, and the last gives this code, or works if it's None."""
        server = Server()
        self.assertEqual(server.answer(json.dumps({"open": {"schema": BASE, "rows": {}}}).encode()), {"ok": True})
        for number, ask in enumerate(asks, 1):
            reply = server.answer(json.dumps({"ask": ask}).encode())
            self.assertEqual(reply.get("error", {}).get("code"), code if number == len(asks) else None, (ask, reply))
        return reply

    def refusal(self, *asks):
        """The code the last of some requests gives."""
        server = Server()
        server.answer(json.dumps({"open": {"schema": BASE, "rows": {}}}).encode())
        return [server.answer(json.dumps({"ask": ask}).encode()) for ask in asks][-1].get("error", {}).get("code")

    def misfits(self, code, *asks):
        return self.tries(code, *asks)["error"].get("misfits", {})

    def item(self, code, change, *more):
        return self.tries(code, ROW, f"alter table Item {change}", *more)

    def shows(self, rows, *asks):
        self.assertEqual(self.tries(None, *asks)["rows"], rows, asks)

    def test_convert_types(self):
        for change, code in {"c type decimal(1)": None, "c type float": None, "d type decimal(1)": None, "d type decimal(0)": "does_not_fit",
                             "d type int": "does_not_fit", "s type enum('b', 'a')": None, "s type enum('b')": "does_not_fit", "st type enum('open')": None,
                             "s type Status": "does_not_fit", "r type references Bin | Shop": None}.items():
            self.item(code, f"alter column {change}")
        kinds = {"c": "int", "d": "decimal(2)", "f": "float", "t": "text", "s": "enum('a', 'b')", "r": "references Shop", "j": "json"}
        works = {("c", "d"), ("c", "f"), ("d", "c"), *((kind, kind) for kind in kinds)}
        for old in kinds:
            for new, words in kinds.items():
                self.tries(None if (old, new) in works else "cannot_convert", f"alter table Item alter column {old} type {words}")

    def test_same_type(self):
        self.item(None, "alter column d type decimal(2), alter column s type enum('a', 'b'), alter column r type references Shop, alter column st type Status")
        self.item(None, "alter column c type int, alter column f type float, alter column t type text, alter column j type json")

    def test_converted_default(self):
        self.tries("does_not_fit", "alter table Item alter column d set default 1.5; alter table Item alter column d type int")
        self.shows([["7.00"]], "alter table Shop add column c int default 7, add column e int optional; insert into Shop set n = 1",
                   "alter table Shop alter column c type decimal(2); insert into Shop set n = 2; select c from Shop where n = 2")

        self.tries("choice_in_use", "alter table Item alter column s set default 'b'; alter table Item alter column s type enum('a')")
        self.tries("does_not_fit", ROW, "alter table Item drop column c, alter column d set default 1.5, alter column d type int")

    def test_one_rewrite(self):
        """Each of these changes the type and then changes it again, first to the type it has by then."""
        self.tries(None, "alter table Item alter column r type references Shop | Item")
        for column, first, second, rewrites in (
                ("c", "float", "float", True), ("c", "int", "float", False), ("d", "decimal(3)", "decimal(3)", True),
                ("r", "references Shop | Item", "references Shop | Item", True), ("s", "enum('b', 'a')", "enum('b', 'a')", True),
                ("s", "enum('c', 'a', 'b')", "enum('a')", True), ("s", "enum('a', 'b', 'c')", "enum('b', 'a')", False), ("s", "enum('b')", "enum('b', 'a')", False),
                ("st", "enum('open', 'paid')", "enum('open')", True), ("s", "Status", "Status", True)):
            self.tries("converted_twice" if rewrites else None,
                       f"alter table Item alter column {column} drop default; alter table Item alter column {column} type {first}, alter column {column} type {second}")
        several = "alter table Item alter column r type references Shop | Item"
        self.tries(None, several, "alter table Item alter column r type references Bin | Shop | Item, alter column r type references Shop")
        self.tries("converted_twice", several, "alter table Item alter column r type references Shop, alter column r type references Shop")
        self.tries("converted_twice", "alter table Item add column e int, alter column e type int")
        self.tries("converted_twice", "alter table Item alter column c type float, alter column c type json")
        self.tries(None, "alter table Item alter column s add value 'c', alter column s rename value 'a' to 'z', alter column s type enum('b', 'z')")

    def test_check_after_type(self):
        self.tries("type_mismatch", "alter table Item add check (c > n)", "alter table Item alter column c type float")
        self.tries("choice_in_check", "alter table Item add check (s = 'a')", "alter table Item alter column s type enum('b')")
        self.tries("check_failed", ROW, "alter table Item add check (s < 'b')", "alter table Item alter column s type enum('b', 'a')")
        self.tries("check_failed", "alter table Item add check (c < 5)", "alter table Item alter column c type decimal(1)", ROW)
        start = "alter table Item add check (c > 0), add check (s != 'b')", ROW, "insert into Shop set n = 1"
        for change, table in (("n type decimal(1)", "Shop"), ("s type enum('a', 'b', 'c')", "Shop"),
                              ("c type decimal(1)", "Item"), ("s type enum('c', 'a', 'b')", "Item")):
            asked = f"alter table Item alter column {change}; alter table Shop add check (n > 1); alter table Item add check (n > 1)"
            self.assertEqual(self.misfits("check_failed", *start, asked)["table"], table, change)
        # Two choices compare by their places. So a check on two fields can fail although neither had to be written again.
        row = "insert into Pair set x = 'b', y = 'a', v = 'b', w = 'a'"
        start = "create table Pair (x enum('a', 'b'), y enum('a', 'b'), v S, w S, {})"
        for check, change, code in (("x > y", "alter column x drop value 'a', alter column x rename value 'b' to 'a', alter column y drop value 'b'", "check_failed"),
                                    ("x > y", "alter column y type enum('a'), alter column x type enum('b'), alter column x rename value 'b' to 'a'", "check_failed"),
                                    ("x != y", "alter column x rename value 'a' to 'c', alter column x rename value 'b' to 'a', alter column y drop value 'b', alter column y add value 'c', "
                                               "alter column x drop value 'c', alter column x add value 'c'", "check_failed"),
                                    ("x > y", "alter column x add value 'c', alter column y add value 'c'", None),
                                    ("x > y", "alter column x rename value 'b' to 'c', alter column y rename value 'b' to 'c'", None),
                                    ("x > y", "alter column x drop value 'a', alter column y drop value 'b'", "type_mismatch")):
            self.tries(code, "create type S as enum ('a', 'b'); " + start.format(f"check ({check})"), row, f"alter table Pair {change}")
        named = "alter table Pair alter column x drop value 'a', alter column x rename value 'b' to 'a'; alter type S drop value 'b'"
        self.tries("does_not_fit", "create type S as enum ('a', 'b'); " + start.format("check (x > w)"), row, named)
        self.tries("check_failed", "create type S as enum ('a', 'b'); " + start.format("check (x > w)"), row, "update Pair set v = 'a' where true", named)
        # The rows are only asked if the answer could have changed. So this is about Pair, where the first change asked, or about Shop.
        for check, change, table in (("x > y", "alter column x drop value 'c', alter column y drop value 'c'", "Pair"), ("x > y", "alter column x add value 'd', alter column y add value 'd'", "Shop"),
                                     ("x > y", "alter column x rename value 'c' to 'd', alter column y rename value 'c' to 'd'", "Pair"),
                                     ("x > y", "alter column x type enum('a', 'b'), alter column y type enum('a', 'b')", "Pair"),
                                     ("x > y", "alter column x type enum('a', 'b', 'c', 'd'), alter column y type enum('a', 'b', 'c', 'd')", "Shop"),
                                     ("x > y", "alter column v drop value 'c'", "Shop"), ("x > y and v > w", "alter column x drop value 'c', alter column y drop value 'c'", "Pair"),
                                     ("v > w", None, "Shop"), ("x > 'a'", "alter column x drop value 'c'", "Shop")):
            made = "create table Pair (x enum('a', 'b', 'c'), y enum('a', 'b', 'c'), v enum('a', 'b', 'c'), w enum('a', 'b', 'c'), {})".format(f"check ({check})")
            if change is None:
                made, first = "create type S as enum ('a', 'b', 'c'); " + made.replace("v enum('a', 'b', 'c'), w enum('a', 'b', 'c')", "v S, w S"), "alter type S drop value 'c'"
            else:
                first = f"alter table Pair {change}"
            asked = f"{first}; alter table Shop add check (n > 1); alter table Pair add check (x = 'a')"
            self.assertEqual(self.misfits("check_failed", made, row, "insert into Shop set n = 1", asked)["table"], table, (check, change))

    def test_structure_in_turn(self):
        self.tries(None, "alter table Item add check (c > 0), drop check (c > 0), drop column c")
        self.tries("field_in_use", "alter table Item add check (c > 0), drop column c, drop check (c > 0)")
        self.tries("unknown_field", "alter table Item add unique (e), add column e int")
        for start, wrong, right, code in (
                ("select 1 as n from Shop", "alter column r drop optional, alter column r set on delete set null", "alter column r set optional", "bad_field_option"),
                ("select 1 as n from Shop", "add unique (c), add unique (c)", "drop unique (c)", "bad_rule"),
                ("select 1 as n from Shop", "add check (c > 0), add check (c > 0)", "drop check (c > 0)", "bad_rule"),
                ("select 1 as n from Shop", "add unique (j, c)", "drop unique (c, j)", "bad_rule"),
                ("alter table Bin add column o references Shop optional inverse both", "alter column r set inverse both", "alter column r drop inverse", "duplicate_name"),
                ("select 1 as n from Shop", "alter column r set inverse n", "alter column r drop inverse", "duplicate_name"),
                ("create index on Item (c)", "drop column n; create index on Item (c); alter table Item add column n int", "add column e int; drop index on Item (c)", "bad_rule")):
            self.tries(code, start, f"alter table Item {wrong}")
            self.tries(None, start, f"alter table Item {wrong}; alter table Item {right}")
            self.tries(code, start, f"alter table Item {wrong}; select n from Shop; alter table Item {right}")
        self.tries("bad_ends", "alter table Knows add from x to y, add from y to x, drop from x to y")
        self.tries("bad_rule", "alter table Shop add column m int, add named by n, add named by m, drop named by n")
        self.tries("duplicate_name", "alter table Shop add column items int")
        self.tries(None, "alter table Shop add column items int; alter table Item alter column r drop inverse")
        self.tries(None, "alter table Shop rename column n to items; alter table Item alter column r drop inverse")
        for change, code in (("add unique (c, c), drop unique (c, c)", "bad_rule"), ("alter column r type references Bin | Bin, drop column r", "duplicate_name"),
                             ("alter column s type enum('a', 'a'), drop column s", "duplicate_name"), ("add from r to r, drop from r to r", "bad_ends")):
            self.tries(code, f"alter table Item {change}")
        self.tries(None, "create table New (a references Shop, b references Shop, unique (a), between a and b); alter table New drop unique (a)")

    def test_structure_list(self):
        twice = "alter table Item alter column c type decimal(1)", "alter table Item alter column c type decimal(2)"
        self.tries("converted_twice", "; ".join(twice))
        self.tries(None, "; select n from Shop; ".join(twice))
        self.tries("converted_twice", "create table New (c int); alter table New alter column c type float")
        self.tries(None, "drop table Bin; drop table Item")
        self.tries("table_in_use", "drop table Bin; select n from Shop; drop table Item")
        for drop, make, code, *others in (
                ("drop table Bin", "create table Bin (n int)", "table_in_use", "drop column b", "alter column b type references Shop"),
                ("drop type Status", "create type Status as enum ('open', 'shut')", "type_in_use", "drop column st", "alter column st type enum('shut', 'open')")):
            for start in (drop, f"{drop}; {make}"):
                self.tries(code, start)
                for other in others:
                    self.tries(None, f"{start}; alter table Item {other}")
                    self.tries(code, f"{start}; select n from Shop; alter table Item {other}")
        link = "insert into Bin set n = 1", ROW + ", b = one(Bin where n = 1)", "drop table Bin with data; alter table Item "
        self.assertEqual(self.misfits("does_not_fit", *link[:2], link[2] + "alter column b type references Shop")["count"], 1)
        self.tries("loses_data", *link[:2], link[2] + "drop column b")
        self.shows([["open"]], ROW, "drop type Status; alter table Item alter column st type enum('shut', 'open'); select st from Item")
        for change, back in (("add unique (n)", "drop unique (n)"), ("add check (n > 5)", "drop check (n > 5)"),
                             ("alter column r drop optional", "alter column r set optional"), ("add column e int", "drop column e")):
            first, second = f"alter table Item {change}", f"alter table Item {back}"
            self.tries(None, ROW, ROW, f"{first}; {second}")
            self.assertIn(self.refusal(ROW, ROW, f"{first}; select n from Shop; {second}"), ("unique_clash", "check_failed", "does_not_fit", "not_empty"))
        self.tries("unique_clash", ROW, ROW, "alter table Item add unique (n); delete from Item where true")
        self.tries(None, ROW, ROW, "delete from Item where true; alter table Item add unique (n)")

    def test_new_field_rows(self):
        self.shows([[4]], ROW, "alter table Item add column e int optional default 4; select e from Item")
        self.shows([[4]], ROW, "alter table Item add column e int default 4, alter column e set default 5; select e from Item")
        self.tries("not_empty", ROW, "alter table Item add column e int, alter column e set default 5")
        self.shows([[None]], ROW, "alter table Item add column e int optional; select e from Item")
        self.shows([[1, 2]], ROW, ROW, "alter table Item add column e timestamp default now(); select count(distinct e) as a, count(e) as b from Item")

    def test_nothing_to_lose(self):
        """b, r and j are missing in the row, and nothing else is."""
        self.item(None, "drop column b, drop column r, drop column j")
        for change, lost in ("drop column b, drop column d, drop column c", "d"), ("drop column c, drop column b, drop column d", "c"), ("drop column b with data, drop column t", "t"):
            self.assertIn(f"something in '{lost}'", self.item("loses_data", change)["error"]["message"])
        self.item(None, "drop column b, drop column c with data")
        self.tries("loses_data", ROW.replace("'x'", "''"), "alter table Item drop column t")
        # A row that's older than the field.
        for start, code in ("e int default 7", "loses_data"), ("e int optional default 7", "loses_data"), ("e int optional", None):
            self.tries(code, ROW, f"alter table Item add column {start}", "alter table Item drop column e")
        self.tries("loses_data", ROW, "alter table Item add column e int default 7, alter column e drop default", "alter table Item drop column e")
        self.tries(None, ROW, "alter table Item add column e int optional default 7", "update Item set e = null where true; alter table Item drop column e")
        self.tries(None, ROW, "alter table Item add column e int default 7; alter table Item drop column e")
        self.tries("loses_data", ROW, "alter table Item add column e int default 7; select n from Item; alter table Item drop column e")
        self.tries("loses_data", ROW, "alter table Item drop column b; drop table Item")

    def test_drop_rules_first(self):
        for rule in ("unique (c)", "check (c > 0)", "named by c"):
            self.tries("field_in_use", f"alter table Item add {rule}, drop column c")
            self.tries(None, f"alter table Item add {rule}, drop {rule}, drop column c")
        self.tries("field_in_use", "create index on Item (n, c desc); alter table Item drop column c")
        self.tries("field_in_use", "alter table Knows add from x to y, drop column y")
        self.tries(None, "alter table Item alter column c set default 5, drop column c, drop column r")

    def test_rename_follows(self):
        self.tries("unique_clash", ROW, "alter table Item add unique (c), rename column c to e, rename to Thing", ROW.replace("Item", "Thing").replace("c =", "e ="))
        self.tries("field_in_use", "alter table Item add check (c > 0), rename column c to e")
        self.item(None, "add check (c > 0), rename column c to c, rename to Item, add check (s = 'a'), alter column s rename value 'a' to 'a'")
        self.tries(None, "alter type Status rename to Status; alter type Status rename value 'open' to 'open'")
        self.shows([[2]], SHOPS, "alter table Knows add from x to y, rename column x to a; alter table Shop rename to Store; select count(*) as n from paths(Knows, 2)")

    def test_last_one(self):
        self.tries("bad_rule", "alter table Shop drop column n")
        self.tries(None, "alter table Shop add column m int, drop column n")
        self.tries("bad_rule", "alter table Item alter column s drop value 'a', alter column s drop value 'b'")
        for start, ends in (("alter table Shop drop column n", ("alter table Shop add column m int", "drop table Item; drop table Knows; drop table Shop")),
                            ("alter type Status drop value 'open'; alter type Status drop value 'shut'",
                             ("alter type Status add value 'x'", "alter table Item drop column st; drop type Status")),
                            ("alter table Item alter column s drop value 'a', alter column s drop value 'b'",
                             ("alter table Item alter column s add value 'x'", "alter table Item alter column s type Status", "alter table Item drop column s", "drop table Item"))):
            self.tries("bad_rule", start)
            for end in ends:
                self.tries(None, f"{start}; {end}")
                self.tries("bad_rule", f"{start}; select n from Bin; {end}")

    def test_id_stays(self):
        for change in ("rename column id to x", "drop column id", "alter column id type int", "alter column id set default 1"):
            self.tries("id_fixed", f"alter table Shop {change}")

    def test_dropped_table_ids(self):
        add = "insert into Free set id = '019b0000-0000-7000-8000-0000000000aa', n = 1"
        self.tries("id_taken", "create table Free (n int)", add, "delete from Free where true", add)
        self.tries(None, "create table Free (n int)", add, "drop table Free with data; create table Free (n int); " + add)

    def test_both_ways_later(self):
        self.tries("unique_clash", SHOPS, "alter table Knows add unique (x, y)", "alter table Knows add between x and y")
        self.tries(None, SHOPS, "alter table Knows add unique (x, y)", "alter table Knows add from x to y")
        self.tries("one_end_unique", "alter table Knows add unique (x)", "alter table Knows add between x and y")
        self.tries("bad_rule", "create table New (x references Shop, y references Shop); alter table New add unique (x), add between x and y")

    def test_one_reference_end(self):
        for change in ("set optional", "type references Shop | Bin"):
            self.tries("bad_ends", f"alter table Knows add from x to y, alter column x {change}")
            self.tries("bad_ends", f"alter table Knows add from x to y, alter column x {change}; select n from Shop; alter table Knows drop from x to y")
            self.tries(None, f"alter table Knows add from x to y, alter column x {change}, drop from x to y")
            self.tries(None, f"alter table Knows add from x to y, drop from x to y, alter column x {change}")
        self.tries("bad_ends", "alter table Knows add between x and y, alter column x type references Bin")
        self.tries(None, "alter table Knows add between x and y, alter column x type references Bin, alter column y type references Bin")
        self.tries(None, "alter table Knows add from x to y, alter column x set optional, alter column x drop optional")

    def test_enum_types(self):
        self.tries(None, "alter type Status add value 'lost'", ROW.replace("open", "lost"))
        self.tries("reserved_name", "create type Date as enum ('x')")
        for ask in ("create type by as enum ('x')", "create type BY as enum ('x')", "alter type Status rename to By"):
            self.tries("reserved_name", ask)
        self.tries("type_in_use", "drop type Status")
        self.tries(None, "alter table Item drop column st; drop type Status; create type Status as enum ('x')")

    def test_words_in_checks(self):
        start = "alter table Item add column date date optional, add column on_ date optional, add check (on_ > date '2020-01-01'), add check (t != 'a')"
        for change, code in (("drop column date", "field_in_use"), ("rename column date to day", "field_in_use"), ("drop column n", None), ("alter column s drop value 'a'", "choice_in_check"),
                             ("alter column s rename value 'a' to 'z'", "choice_in_check"), ("alter column s type enum('b')", "choice_in_check"), ("alter column s drop value 'b'", None)):
            self.tries(code, start, f"alter table Item {change}")

    def test_shared_names(self):
        for ask in ("create table Status (n int)", "create type Shop as enum ('a')", "alter table Bin rename to Status", "alter type Status rename to Bin"):
            self.tries("duplicate_name", ask)
        self.tries(None, "alter type Status rename to Mood; create table Status (n int); alter table Bin rename to Free; create type Bin as enum ('a')")

    def test_own_choices(self):
        self.tries(None, "alter table Item alter column s add value 'c'")
        self.tries("bad_field_option", "alter table Item alter column st add value 'c'")
        self.tries("bad_field_option", "alter table Item alter column n add value 'c'")

    def test_new_choice_last(self):
        self.shows([["b"], ["0"]], ROW, ROW, "alter table Item alter column s add value '0', alter column s rename value 'a' to 'z'; update Item set s = 'b' where true; "
                   + ROW.replace("'a'", "'0'") + "; select distinct s from Item order by s")

    def test_rule_names(self):
        self.tries("duplicate_name", "alter table Shop add constraint r unique (n), add constraint r check (n > 0)")
        self.tries(None, "alter table Shop add constraint r unique (n); alter table Bin add constraint r unique (n)")
        self.tries(None, "alter table Item add constraint r unique (n, c), drop unique (c, n), add constraint r check (n > 0), drop check (( n>0 ))")
        for rule in ("unique (n)", "check (n > 0)"):
            start = f"alter table Shop add {rule}", f"alter table Shop add constraint r {rule}, drop {rule}"
            self.tries(None, *start, "alter table Shop drop constraint r")
            self.tries("unknown_rule", *start, f"alter table Shop drop {rule}, drop {rule}")

    def test_drop_nothing(self):
        for change in ("alter column n drop default", "alter column n drop optional", "alter column r set optional", "alter column b drop inverse"):
            self.tries(None, f"alter table Item {change}")
        for change in ("drop constraint x", "drop unique (n)", "drop check (n > 0)"):
            self.tries("unknown_rule", f"alter table Item {change}")
        self.tries("unknown_index", "drop index x")
        self.tries("unknown_type", "drop type X")
        self.tries("unknown_choice", "alter table Item alter column s drop value 'x'")

    def test_named_by_words(self):
        self.tries(None, "alter table Item add named by t, drop named by t, add named by n")
        self.tries("bad_rule", "alter table Item add named by t, add named by n")
        self.tries(None, "alter table Item add named by j")
        for ask in ("alter table Item drop named by n", "alter table Item drop named by nothing", "alter table Item add named by t, drop named by n", "alter table Item add named by id",
                    "create table New (n int, named by n, named by n)", "create table New (n int, named by n); alter table New add named by n"):
            self.tries("bad_rule", ask)
        self.tries(None, "create table New (named by j, n int, j json optional); alter table New drop named by j")

    def test_index_order(self):
        self.tries(None, "create index on Item (n, c); create index on Item (n, c desc); create index on Item (n desc, c)")
        self.tries("bad_rule", "create index on Item (n, c desc); create index on Item (n asc, c desc)")

    def test_clear_no_first(self):
        rows = [ROW.replace("c = 5", f"c = {c}") for c in (0, 5, 0)]
        for change, code, count in (("check (n / c > 1)", "check_failed", 1), ("check (n / c > 0)", "divide_by_zero", 2)):
            found = self.misfits(code, *rows, f"alter table Item add {change}")
            self.assertEqual((found["table"], found["count"], len(found["first"])), ("Item", count, count))

    def test_first_problem(self):
        two = ROW, ROW.replace("n = 1", "n = 2"), "insert into Shop set n = 1", "insert into Shop set n = 1"
        shop, item = "alter table Shop ", "alter table Item "
        unfit, empty, clash, check = "alter column r drop optional", "add column e int", "add unique (c)", "add check (n > 2)"
        for asked, code, table in ((f"{shop}add unique (n), {empty}", "not_empty", None), (f"{item}{clash}, {unfit}, {empty}", "not_empty", None),
                                   (f"{shop}add unique (n); {item}{clash}, {unfit}", "does_not_fit", "Item"),
                                   (f"{item}{check}, {clash}; {shop}add check (n > 1)", "unique_clash", "Item"),
                                   (f"{item}{clash}; {shop}add unique (n)", "unique_clash", "Item"), (f"{shop}add unique (n); {item}{clash}", "unique_clash", "Shop"),
                                   (f"{item}{check}; {shop}add check (n > 1)", "check_failed", "Item"),
                                   (f"{shop}add check (n > 1); {item}{check}", "check_failed", "Shop")):
            self.assertEqual(self.misfits(code, *two, asked).get("table"), table, asked)
        # In one `create table`, the rules beside the fields count as made first, wherever they're written.
        one, other, third = (f"019b0000-0000-7000-8000-00000000000{x}" for x in "123")
        choices = "s enum('a', 'b', 'c', 'd')"
        for fields, wanted in ((f"check (s > 'a'), {choices} check (s < 'd')", one), (f"check (s > 'a'), {choices}, check (s < 'd')", other)):
            asks = f"create table Grade ({fields}); insert into Grade set id = '{one}', s = 'b'; insert into Grade set id = '{other}', s = 'c'", "alter table Grade alter column s type enum('c', 'a', 'd', 'b')"
            self.assertEqual(self.misfits("check_failed", *asks)["first"], [wanted], fields)
        for fields, pairs in (("unique (n, m), n int unique, m int", [[one, other], [one, third]]), ("unique (n, m), n int, m int, unique (n)", [[one, other]])):
            rows = "; ".join(f"insert into Grade set id = '{id}', n = {n}, m = {m}" for id, n, m in ((other, 1, 1), (third, 1, 2)))
            asks = f"create table Grade ({fields}); insert into Grade set id = '{one}', n = 1, m = 1", f"{rows}; alter table Grade alter column n type float"
            self.assertEqual(self.misfits("unique_clash", *asks)["pairs"], pairs, fields)
        self.tries(None, *two, "alter table Item drop column n, rename to Thing; drop table Thing with data")
        self.tries("loses_data", *two, "alter table Item drop column n; select n from Shop; drop table Item with data")
        for changes, field in (("add column e int optional, add column g int, alter column e drop optional", "'g'"),
                               ("add column e int optional, alter column e drop optional, add column g int", "'e'")):
            self.assertIn(field, self.tries("not_empty", *two, item + changes)["error"]["message"])
        # One change to an enum type asks the checks of two tables. The request names neither, so the table made first comes first.
        change = "alter type X drop value 'a'; alter type X rename value 'b' to 'a'; alter type Y drop value 'b'"
        for first, second in ("Zoo", "Ant"), ("Ant", "Zoo"):
            made = "; ".join(["create type X as enum ('a', 'b'); create type Y as enum ('a', 'b')", *(f"create table {name} (n int, x X, y Y, check (x > y))" for name in (first, second)),
                              *(f"insert into {name} set n = 1, x = 'b', y = 'a'" for name in (second, first))])
            for asked, table in ((change, first), (f"alter table {second} add column m int optional; {change}", first), (f"alter table {second} add check (n > 1); {change}", second)):
                self.assertEqual(self.misfits("check_failed", made, asked)["table"], table, asked)

    def test_built_again(self):
        rows = [f"insert into Knows set id = '019b0000-0000-7000-8000-00000000000{x + 2 * y}', x = one(Shop where n = {x}), y = one(Shop where n = {y}), k = {k}" for x, y, k in ((1, 2, 1), (2, 1, 2), (1, 1, 1))]
        start = "insert into Shop set n = 1", "insert into Shop set n = 2", "alter table Knows add unique (x, y)", *rows
        pair, k = self.misfits("unique_clash", *start, "alter table Knows add between x and y"), self.misfits("unique_clash", *start, "alter table Knows add unique (k)")
        self.assertNotEqual(pair, k)
        self.assertEqual(self.misfits("unique_clash", *start, "alter table Knows add between x and y, add unique (k)"), pair)
        self.assertEqual(self.misfits("unique_clash", *start, "alter table Knows add unique (k), add between x and y"), k)
        add, convert, tidy = ROW, "alter table Item alter column {} type decimal(2)", "delete from Item where true"
        self.tries("unique_clash", "alter table Item add unique (n)", ROW, "; ".join((add, convert.format("n"), tidy)))
        self.tries(None, "alter table Item add unique (n)", ROW, "; ".join((add, convert.format("c"), tidy)))
        for column, first, type, code in (("s", None, "enum('a', 'b', 'c')", None), ("s", None, "enum('a')", None), ("s", None, "enum('b', 'a')", "unique_clash"),
                                          ("st", None, "enum('open', 'shut')", "unique_clash"), ("s", None, "enum('a', 'b')", None),
                                          ("r", "Shop | Bin", "references Bin | Shop | Item", None), ("r", "Shop | Bin", "references Shop", "unique_clash"),
                                          ("r", "Shop", "references Shop | Bin", "unique_clash")):
            start = "insert into Shop set n = 1", ROW + ", r = one(Shop where n = 1)", f"alter table Item add unique ({column})"
            if first:
                start = *start, f"alter table Item alter column r type references {first}"
            again = ROW.replace("n = 1", "n = 2") + ", r = one(Shop where n = 1)"
            self.tries(code, *start, f"{again}; alter table Item alter column {column} type {type}; delete from Item where n = 2")

    def test_names_at_the_end(self):
        for change in ("add unique (n), rename to Thing", "rename to Thing, add unique (n)", "add check (n > 5), rename to Thing", "alter column r drop optional, rename to Thing"):
            asks = ROW, ROW, f"alter table Item {change}"
            self.assertEqual(self.misfits(self.refusal(*asks), *asks)["table"], "Thing")
        # What's lost or empty has no rows to list, so the message has the names from the change to blame.
        for change, code, said in (("drop column c, rename to Thing", "loses_data", "Item has 1 rows with something in 'c'"),
                                   ("rename to Thing, drop column c", "loses_data", "Thing has 1 rows with something in 'c'"),
                                   ("add column e int, rename column e to g, rename to Thing", "not_empty", "Item has 1 rows, and 'e' would"),
                                   ("add column e int optional, rename column e to g, alter column g drop optional, rename column g to h", "not_empty", "Item has 1 rows, and 'g' would")):
            self.assertIn(said, self.tries(code, ROW, f"alter table Item {change}; create table Item (c int)" if "Thing" in change else f"alter table Item {change}")["error"]["message"])

    def test_blamed_change(self):
        """The first row has no reference and choice a. The second has a reference and choice b."""
        ids = [f"019b0000-0000-7000-8000-00000000000{n}" for n in (1, 2)]
        first, second = (ROW.replace("set n = 1", f"set id = '{id}', n = 1") for id in ids)
        start = "insert into Shop set n = 1", "insert into Bin set n = 1", first, second.replace("s = 'a'", "s = 'b', r = one(Shop where n = 1), b = one(Bin where n = 1)")
        optional, required = "alter column r set optional", "alter column r drop optional"
        for changes, blamed in (((required, "alter column s drop value 'b'"), 1), (("alter column s drop value 'b'", required), 2),
                                (("alter column s rename value 'b' to 'z'", required, "alter column s drop value 'z'"), 1),
                                (("alter column s drop value 'b'", required, "alter column s type enum('z', 'a')"), 2),
                                (("alter column s type enum('b', 'a')", required, "alter column s drop value 'b'"), 1),
                                ((required, "alter column b drop optional"), 1), ((required, "alter column b drop optional", optional, required), 1),
                                ((required, "alter column s drop value 'b'", optional, required), 2), ((required, "alter column s drop value 'b'", required), 1)):
            found = self.misfits("does_not_fit", *start, f"alter table Item {', '.join(changes)}")
            self.assertEqual(found["first"], [ids[blamed - 1]], changes)
        both = "alter table Item alter column s add value 'c', alter column s drop value 'a', alter column s {}"
        self.assertEqual(self.misfits("does_not_fit", *start, both.format("drop value 'b'"))["count"], 1)
        self.assertEqual(self.misfits("does_not_fit", *start, both.format("type enum('z', 'c')"))["count"], 1)
        self.assertEqual(self.misfits("does_not_fit", *start, "alter table Item alter column s type enum('z', 'c')")["count"], 2)

    def test_table_back(self):
        start = "insert into Shop set n = 1", ROW + ", r = one(Shop where n = 1)", "alter table Item alter column r type references Shop | Bin | Item"
        lose, change = "alter table Item alter column r type references Bin | Item", "alter table Item alter column r type references "
        self.tries("does_not_fit", *start, lose)
        self.shows([[1]], *start, f"{lose}; {change}Item | Shop", f"{change}Shop; select r.n as n from Item")
        self.shows([[1]], *start, f"{lose}; alter table Shop rename to Store; {change}Store | Bin", f"{change}Store; select r.n as n from Item")
        self.tries("does_not_fit", *start, f"{lose}; {change}Shop | Bin; {lose}")

    def test_dropped_choice(self):
        self.item(None, "alter column s drop value 'b', alter column s add value 'b'")
        self.item("does_not_fit", "alter column s drop value 'a', alter column s add value 'a'")
        self.item("does_not_fit", "alter column s type enum('b'), alter column s add value 'a'")
        self.item("does_not_fit", "alter column s drop value 'a', alter column s type enum('b', 'a')")
        self.item("does_not_fit", "alter column s drop value 'a', alter column s rename value 'b' to 'a'")
        self.item("does_not_fit", "alter column s drop value 'a', alter column s rename value 'b' to 'a', alter column s type enum('a', 'c')")
