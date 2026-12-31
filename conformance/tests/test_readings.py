"""One test for each name in readings.md, in the same order, so the page and the reference can't drift apart."""
import itertools
import json
import math
import unittest

from conformance.reader import known_readings
from conformance.reference.serve import Server
from conformance.tests.structure_readings import StructureReadings
from conformance.tests.test_language import ANA, BO, CY, Case, row_id

LEFT = "create table A (n int);\n"


class Readings(StructureReadings, Case):
    def table(self, code, *schemas):
        for schema in schemas:
            with self.subTest(schema):
                reply = Server().answer(json.dumps({"open": {"schema": schema, "rows": {}}}).encode())
                self.assertEqual(reply.get("error", {}).get("code"), code, reply)

    def works(self, text, changed=None, **params):
        reply = self.ask(text, **params)
        self.assertNotIn("error", reply, text)
        if changed is not None:
            self.assertEqual(reply["changed"], changed, text)

    # Reading the text

    def test_whole_request_first(self):
        self.refuses("unknown_field", "update Item set qty = 0 where true; select nothing from Item")
        self.refuses("syntax", "select nothing from Item; select number from Item limit")

    def test_any_one_error(self):
        self.refuses("unknown_field", "select 1 / 0 as a, nothing from Item", "select nothing, 1 / 0 as a from Item")

    def test_plain_names(self):
        self.table(None, "create table _a1 (_b int, B9 text)")
        self.table("syntax", "create table Café (n int)", "create table A (é int)", "create table 1a (n int)", "create table A (a-b int)")

    def test_reserved(self):
        starts = ("from", "between", "unique", "check", "constraint")       # These start a rule or the ends of a table.
        words = ("select from where having and or not is null true false as distinct all between unique check constraint "
                 "references").split()
        self.assertEqual(len(words), 19)
        for word in [*words, *(w.upper() for w in words)]:
            self.table("syntax" if word.lower() in starts else "reserved_name", f"create table A ({word} int)")
            self.table("reserved_name", f"create table {word} (n int)", f"create table A (n int, up references A optional inverse {word})",
                       f"create table A (n int); create index {word} on A (n)")
            self.refuses("reserved_name", f"select number from Item as {word}", f"select number as {word} from Item")
        for word in "group order by limit offset asc desc one set index update insert into delete create table on to count list exists date paths".split():
            self.works(f"create table {word} ({word} int, up references {word} optional inverse {word}s, unique ({word}, up)); create index {word} on {word} ({word})")
            self.works(f"insert into {word} set {word} = 1; insert into {word} set {word} = 2, up = one({word} where {word} = 1)", 2)
            self.works(f"update {word} set {word} = 3 where {word} = 2; update one {word} set {word} = 4 where {word} = 3", 2)
            self.gives(f"select {word}, up.{word} as {word}2, count({word}s) as n from {word} as {word}1 where {word} is not null group by {word}1 "
                       f"order by {word} desc", [[4, 1, 0], [1, None, 1]])
            self.gives(f"select {word} from {word} order by {word} asc limit 1 offset 1", [[4]])
            self.gives(f"select list({word} from {word}s order by {word} desc limit 1) as {word}, count({word}s as a where a.{word} = 4) as n from {word} where {word} = 1", [[[4], 1]])
            self.gives(f"select {word}, count(*) as n from {word} group by {word} having {word} > 1 order by {word} limit 5", [[4, 1]])
            self.works(f"delete one from {word} where {word} = 4", 1)

    def test_name_length(self):
        fine, long = "n" * 63, "n" * 64
        self.table(None, f"create table {fine} ({fine} int, up references {fine} optional inverse u{fine[1:]}); create index {fine} on {fine} ({fine})")
        self.gives(f"select {fine}.number as {fine} from Item as {fine} where ${fine} = {fine}.number", [[1]], **{fine: 1})
        self.table("long_name", f"create table {long} (n int)", f"create table A ({long} int)", f"create table A (up references A optional inverse {long})",
                   f"create table A (n int); create index {long} on A (n)")
        self.refuses("long_name", f"select number as {long} from Item", f"select number from Item as {long}", f"select {long} from Item")
        self.refuses("long_name", f"select number from Item where number = ${long}", **{long: 1})

    def test_builtin_case(self):
        self.table(None, "CREATE TABLE A (b INT, c Decimal(2), d ENUM('x'), at TimeStamp DEFAULT NOW())")
        self.gives("SELECT COUNT(*) AS n, Sum(qty) AS q FROM Item", [[3, 7]])
        self.gives("select count(*) as n from PATHS(Road, 1)", [[5]])
        self.refuses("unknown_table", "select number from item")
        self.refuses("unknown_field", "select Number from Item")

    def test_not_equal(self):
        self.gives("select number from Item where number != 1 order by number", [[2], [3]])
        self.refuses("syntax", "select number from Item where number <> 1", "select number from Item where number == 1",
                     "select number from Item where number = = 1")

    def test_no_chains(self):
        self.refuses("syntax", "select number from Item where 1 < number < 5", "select number from Item where flag = flag is null")
        self.gives("select number from Item where (order = 5) is null order by number", [[2], [3]])

    def test_smallest_int(self):
        self.gives("select -9223372036854775808 as a from Item limit 1", [["-9223372036854775808"]], ["int"])
        self.gives("select - 9223372036854775808 as a from Item limit 1", [["-9223372036854775808"]], ["int"])
        self.refuses("bad_value", "select 9223372036854775808 as a from Item", "select -9223372036854775809 as a from Item")
        self.works("create table Low (t text, n int default - 5, d decimal(2) default - 1.50, "
                   "f float default -0.5, m int default -9223372036854775808)")
        self.works("insert into Low set t = 'x'", 1)
        self.gives("select n, d, f, m from Low", [[-5, "-1.50", -0.5, "-9223372036854775808"]])

    def test_number_forms(self):
        self.gives("select 12 as a, 12.50 as b, 1.5E3 as c, -2e-1 as d, 0e5 as e, 1e03 as f from Item limit 1", [[12, "12.50", 1500.0, -0.2, 0.0, 1000.0]],
                   ["int", "decimal(2)", "float", "float", "float", "float"])
        self.refuses("syntax", *(f"select {n} as a from Item" for n in (".5", "5.", "1e", "1e+", "0x1", "007", "00", "00.5", "-007", "01e3")),
                     "select number from Item limit 03", "select hops from paths(Road, 01)")
        self.refuses("bad_value", *(f"select {n} as a from Item" for n in ("1e400", "-1e400", "1e-400")))
        self.gives("select number from Item where rate = 1e-1", [[1]])
        self.refuses("type_mismatch", "select number from Item where qty = 1e0", "select price + 1e0 as a from Item")

    def test_literal_digits(self):
        self.gives(f"select 0.{'0' * 27}1 as a, 1.{'0' * 27} as b, -{'9' * 27}.9 as c from Item limit 1", [[f"0.{'0' * 27}1", f"1.{'0' * 27}", f"-{'9' * 27}.9"]])
        self.refuses("bad_value", *(f"select {n} as a from Item" for n in (f"1.{'0' * 28}", f"0.{'0' * 28}1", f"0.{'0' * 29}", f"1{'0' * 27}.5", f"1{'0' * 28}.0")))
        self.gives("select $n + 0.0 as a from Item limit 1", [["1" + "0" * 27 + ".5"]], n="1" + "0" * 27 + ".5")

    def test_typed_literals(self):
        self.gives("select date '2026-12-31' as a, TIME '09:30:00' as b, timestamp '2026-12-31T09:30:00Z' as c, bytes '00FF' as d, json '[1]' as e, "
                   f"uuid '{ANA.upper()}' as f from Item limit 1", [["2026-12-31", "09:30:00", "2026-12-31T09:30:00Z", "00ff", [1], ANA]],
                   ["date", "time", "timestamp", "bytes", "json", "id"])
        self.gives(f"select number from Item where due = date '2026-01-31' and raw = bytes '00ff' and customer = uuid '{BO}' and customer.id = uuid '{BO}'", [[3]])
        self.refuses("bad_value", *(f"select {w} 'x' as a from Item" for w in ("date", "time", "timestamp", "bytes", "json", "uuid")), "select json 'null' as a from Item")
        self.refuses("type_mismatch", "select due = time '09:30:00' as a from Item", "select status = date '2026-01-01' as a from Item",
                     f"select number from Item where about = uuid '{ANA}'", f"select number from Item where status = uuid '{ANA}'")
        self.refuses("syntax", *(f"select {w} 'x' as a from Item" for w in ("text", "int", "decimal", "float", "boolean", "id", "enum")), "select date $n as a from Item")

    def test_dot_follows(self):
        self.gives("select (customer).name as a, ((customer)).name as b, (one(Item where number = 1)).number as c from Item where number = 1", [["Ana", "Ana", 1]])
        self.refuses("unknown_field", "select number.name as a from Item", "select (number).name as a from Item", "select number.name.more as a from Item")
        self.refuses("syntax", *(f"select {x}.name as a from Item" for x in (
            "1.5", "1", "1 ", "1e3", "-1", "(1)", "'x'", "date '2026-01-01'", "true", "null", "(number + 1)", "(-number)", "(not flag)", "(number is null)",
            "count(*)", "(max(number))", "list(name from Customer)", "exists(Customer)", "now()")))
        self.refuses("syntax", "select $n.name as a from Item", n=1)

    def test_small_table_names(self):
        self.gives("select count((Item)) as a, count(one(Customer where email = 'ana').items) as b, count((Item) where number = 1) as c from Customer where email = 'cy'", [[3, 2, 1]])
        self.refuses("syntax", *(f"select {x} as a from Item" for x in (
            "exists((Item))", "exists((customer).items)", "exists('Item')", "exists(1)", "exists(true)", "one((Item)).number", "list(number from (Item))",
            "sum(number from 'Item')", "count(1 where true)", "count(one(Customer where email = 'ana').items where true)")))
        self.refuses("unknown_function", *(f"select {x} as a from Item" for x in (
            "exists(one(Customer).items)", "exists(count(Item))", "list(number from one(Customer).items)", "exists(now())", "exists(nothing(Item))")))
        self.refuses("unknown_table", "select exists(nothing) as a from Item", "select list(number from nothing) as a from Item")
        self.refuses("type_mismatch", "select exists(number) as a from Item")

    def test_syntax_or_unsupported(self):
        self.refuses("syntax", "select number from Item where number in (1)", "select number from Item where status like 'o'",
                     "select number from Item join Tag", "select * from Item")
        self.refuses("unsupported", "select about.title from Item", "select now() as a from Item")

    def test_deep_nesting(self):
        def edge(deep, most, **params):
            """The most that works, and one more."""
            self.works(deep(most), **params)
            self.refuses("too_deep", deep(most + 1), deep(20 * most), **params)
        edge(lambda n: f"select number from Item where {'(' * n}true{')' * n}", 128)
        for sign in "+-*/":
            edge(lambda n: f"select number {sign} {f' {sign} '.join(['1'] * (n - 1))} as a from Item", 128)
        edge(lambda n: f"select {'- ' * n}number as a from Item", 127)
        edge(lambda n: f"select {'- ' * n}1 as a from Item", 128)       # The last minus is part of the 1.
        edge(lambda n: f"select number from Item where {'not ' * n}flag", 127)
        edge(lambda n: f"select number from Item where {'not ' * n}number = 1", 126)
        edge(lambda n: f"select number from Item where {'(not ' * n}flag{')' * n}", 64)
        edge(lambda n: f"select number from Item where ({' + '.join(['1'] * n)}) is null", 127)
        edge(lambda n: f"select number from Item where exists(Post where {' + '.join(['1'] * n)} = 1)", 126)
        edge(lambda n: f"select sum({' + '.join(['1'] * n)}) as a from Item", 127)
        edge(lambda n: f"select list(title from Post order by {'- ' * n}one(Item where number = 1).number) as a from Item", 124)
        for word in ("and", "or"):      # A long run is one level. Each change from one to the other is another.
            self.works(f"select number from Item where {f' {word} '.join(['flag'] * 9000)}")
        edge(lambda n: f"select number from Item where {'(' * n}flag{''.join(f' {w} flag)' for w in (['and', 'or'] * n)[:n])}", 127)
        # Dots add nothing, however many there are.
        self.gives(f"select {'boss.' * 1000}name from Customer", [[None]] * 3)

    # Tables

    def test_delete_words(self):
        self.table(None, *(f"create table A (up references A optional{rule})" for rule in
                           ("", " on delete restrict", " on delete cascade", " on delete set null")))
        self.table("syntax", "create table A (up references A optional on delete no action)")
        self.table("bad_field_option", LEFT + "create table B (a references A on delete set null)")
        self.refuses("delete_blocked", "delete from Customer where email = 'bo'")

    def test_default_words(self):
        self.table(None, "create table A (a timestamp default now(), b int default -1, c text default 'x', d boolean default true)")
        self.table("syntax", "create table A (a int default 1 + 1)")
        self.table("bad_rule", "create table A (a date default now())")
        self.refuses("unsupported", "select now() as a from Item", "update Item set at = now() where true")
        self.works("create table Seen (at timestamp default now(), n int)")
        self.works("insert into Seen set n = 1; insert into Seen set n = 2", 2)
        self.gives("select count(distinct at) as a, count(at) as b from Seen", [[1, 2]])

    def test_type_words(self):
        self.table(None, "create table A (a text, b boolean, c bytes, d json, e int, f float, g date, h time, i timestamp, "
                         "j decimal(0), k decimal(28), l enum('open', 'paid'))")
        self.table("syntax", "create table A (a decimal)", "create table A (a varchar)", "create table A (a integer)", "create table A (a enum)")
        self.table("bad_rule", "create table A (a decimal(29))")

    def test_table_rules(self):
        self.table(None, "create table A (a int, unique (a, b), b int, check (a < b))",
                   LEFT + "create table B (a references A, from a to b, b references A)",
                   LEFT + "create table B (a references A, between a and b, b references A)")
        self.table("bad_ends", LEFT + "create table B (a references A, b references A, from a to b, between a and b)")
        self.table("bad_rule", "create table A (a int unique, unique (a))", "create table A (a int, b int, unique (a, b), unique (b, a))",
                   "create table A (a int check (a > 1), check ((a>1)))", "create table A (a int, unique (id))", "create table A (a int, unique (a, id))")
        self.table(None, "create table A (a int unique, b int, unique (a, b), check (a > 1), check (1 < a))",
                   "create table A (a decimal(2), check (a > 1.0), check (a > 1.00))", "create table A (a date, check (a > date '2020-01-01'), check (a > '2020-01-01'))",
                   "create table A (a bytes, check (a = 'ab'), check (a = 'AB'))", "create table A (a decimal(2), check (a > -0), check (a > -0.0), check (a > -0.00), check (a > -1), check (a > 1))")
        # A zero is the only number where the minus changes nothing.
        self.table("bad_rule", "create table A (a int, check (a > 0), check (a > -0))", "create table A (a decimal(1), check (a > -0.0), check (a > 0.0))",
                   "create table A (a float, check (a > 0e0), check (a > -0e0))", "create table A (a float, check (a > -0.0E5), check (a > 0.0E5))")

    def test_index_words(self):
        table = "create table A (a int, b int, c json); create table B (a int); "
        self.table(None, table + "create index on A (a); create index on A (a, b); create index on A (b, a); create index on B (a); CREATE INDEX x ON A (b)")
        self.table("duplicate_name", table + "create index x on A (a); create index x on B (a)")
        self.table("bad_rule", table + "create index on A (a); create index x on A (a)", table + "create index on A (a, a)", table + "create index on A (c)",
                   table + "create index on A (id)")
        self.table("syntax", "create table A (a int, index (a))", table + "create index A (a)", table + "create index on A")
        self.table("unknown_table", "create index on A (a); create table A (a int)")
        self.table("unknown_field", table + "create index on A (d)")
        self.works("create index on Item (qty); insert into Item set number = 9, customer = one(Customer where email = 'cy'), price = 1, qty = 1", 1)
        self.refuses("bad_rule", "create index on Item (qty)")

    def test_choice_length(self):
        self.table(None, f"create table A (a enum('{'é' * 127}x', ''))")
        self.table("bad_rule", f"create table A (a enum('{'é' * 128}'))", "create table A (a enum('a\nb'))",
                   *(f"create table A (a enum('a{chr(n)}b'))" for n in (*range(32), *range(127, 160))))
        self.table(None, *(f"create table A (a enum('a{c}b'))" for c in " ~\xa0\xad\u2028"))

    def test_later_tables(self):
        self.works("create table Hen (first_egg references Egg optional inverse layer, n int); create table Egg (hen references Hen optional inverse eggs)")
        self.works("insert into Hen set n = 1; insert into Egg set hen = one(Hen); update Hen set first_egg = one(Egg) where true", 3)
        self.gives("select count(eggs) as a, first_egg.hen.n as b from Hen", [[1, 1]])
        self.gives("select count(layer) as a from Egg", [[1]])
        self.refuses("unknown_table", "create table A (b references B optional)", "create table A (b references B optional); select number from Item")
        start = "create table A (n int, b references B optional inverse bs); "
        self.refuses("unknown_table", start + "drop table A", start + "alter table A drop column b", start + "alter table A drop column b; create table C (n int)")
        self.refuses("table_in_use", start + "create table B (n int); drop table B", start + "create table B (n int); drop table B; create table B (n int)")
        # Only a new table can take a name that a reference waits for, and an enum type mustn't have it already.
        self.refuses("duplicate_name", start + "alter table Tag rename to B", start + "alter table A rename to B", start + "create type B as enum ('x')",
                     start + "create type S as enum ('x'); alter type S rename to B", start + "drop table A; create type B as enum ('x')")
        self.refuses("unknown_table", "create type B as enum ('x'); " + start, "create type B as enum ('x'); " + start + "drop type B; create table B (n int)")
        # A new type for a field can't wait.
        self.refuses("unknown_table", *(f"alter table Tag alter column item type references {tables}; create table B (n int)" for tables in ("B", "Item | B")))
        for text in (start + "drop table A; create table B (n int)", start + "alter table A drop column b; create table B (bs int)",
                     start + "create table B (n int); alter table B rename to C; create table B (bs int)", start + "create table B (n int); alter table B rename to C; create type B as enum ('x')",
                     "create type B as enum ('x'); drop type B; " + start + "create table B (n int)",
                     "create table A (c references Tag); alter table A add column b references B optional; create table B (n int)",
                     "create table B (n int); alter table Tag alter column item type references Item | B"):
            with self.subTest(text):
                self.setUp()
                self.works(text)

    def test_row_id(self):
        self.gives(f"select id from Customer where id != '{ANA}' order by id desc", [[CY], [BO]])
        self.works(f"insert into Post set id = '{row_id(900)}', title = 'n'", 1)
        self.gives(f"select title from Post where id = '{row_id(900)}'", [["n"]])
        self.refuses("id_fixed", f"update Post set id = '{row_id(901)}' where true")

    def test_own_id(self):
        self.refuses("bad_value", "insert into Post set id = '6f1c0000-0000-4000-8000-000000000001', title = 'n'")
        self.works("delete from Photo where true", 1)
        self.refuses("id_taken", f"insert into Photo set id = '{row_id(10)}', title = 'again'")
        self.refuses("id_taken", f"insert into Post set id = '{row_id(10)}', title = 'again'")
        self.refuses("needs_value", "insert into Post set id = null, title = 'n'")
        self.refuses("needs_value", "insert into Post set id = $id, title = 'n'", id=None)

    def test_ends_rules(self):
        self.table("bad_ends", LEFT + "create table B (a references A, from a to a)",
                   LEFT + "create table B (a references A optional, b references A, from a to b)",
                   LEFT + "create table B (a references A, b int, from a to b)",
                   LEFT + "create table C (n int);\ncreate table B (a references A | C, b references A, from a to b)")
        self.table(None, LEFT + "create table C (n int);\ncreate table B (a references A, b references C, from a to b)")

    def test_two_way(self):
        self.table("bad_ends", LEFT + "create table C (n int);\ncreate table B (a references A, b references C, between a and b)")
        self.gives("select name, list(name from friends order by name) as f from Person order by name",
                   [["p", ["q", "r"]], ["q", ["p", "s"]], ["r", ["p"]], ["s", ["q"]], ["t", ["t"]]])
        # Once per link, so two links to one person give that person twice.
        self.works("create table Met (a references Person, b references Person, between a and b inverse met)")
        self.works("insert into Met set a = one(Person where name = 'p'), b = one(Person where name = 'q'); "
                   "insert into Met set a = one(Person where name = 'q'), b = one(Person where name = 'p')", 2)
        self.gives("select list(name from met) as f from Person where name = 'p'", [[["q", "q"]]])

    def test_two_way_ends(self):
        self.refuses("unsupported", "select a.name from Knows", "select since from Knows where b = one(Person where name = 'p')",
                     "delete from Knows where a = one(Person where name = 'p')")
        self.table(None, LEFT + "create table B (a references A, b references A, check (a != b), between a and b)")
        self.works("update Knows set a = one(Person where name = 'r') where since = 0", 1)
        self.gives("select first.since from paths(Knows, 1) where start.name = 't'", [[3]])

    def test_two_way_unique(self):
        self.refuses("unique_clash", "insert into Knows set a = one(Person where name = 'q'), b = one(Person where name = 'p')")
        self.table("bad_rule", LEFT + "create table B (a references A unique, b references A, between a and b)",
                   LEFT + "create table B (a references A, b references A, n int, unique (a, n), between a and b)")

    def test_check_own_row(self):
        self.table("bad_rule", LEFT + "create table B (a references A, check (a.n > 1))",
                   LEFT + "create table B (n int, check (exists(A)))", LEFT + "create table B (n int check (n > count(A)))")
        self.table(None, "create table B (n int, m int, check (n > m))")

    def test_several_tables(self):
        self.gives("select number from Item where about is null", [[3]])
        self.gives("select number from Item where about = one(Post)", [[1]])
        self.gives("select count(distinct about) as n from Item", [[2]])
        self.gives("select count(*) as n from Item group by about order by n", [[1], [1], [1]])
        self.works("update Item set about = one(Photo) where number = 1", 1)
        self.refuses("unsupported", "select about.title from Item", "select number from Item where about.title = 'P'")
        post, photo = [{"table": name, "id": self.ask(f"select id from {name}")["rows"][0][0]} for name in ("Post", "Photo")]
        self.gives("select about.id from Item order by number", [[photo], [photo], [None]])
        self.gives("select about.id, count(*) as n from Item where about.id is not null group by about.id", [[photo, 2]])
        self.gives("select distinct about.id from Item where about.id = one(Photo).id", [[photo]])
        self.gives("select number from Item where about.id != one(Post).id order by number", [[1], [2]])
        self.gives("select number from Item where about.id = $p", [], p=post)
        self.refuses("type_mismatch", "select number from Item order by about.id", "select max(about.id) as m from Item",
                     "select number from Item where about.id < one(Post).id", "select number from Item where about.id = uuid '" + post["id"] + "'")

    def test_reference_parameter(self):
        post, bo = {"table": "Post", "id": self.ask("select id from Post")["rows"][0][0]}, {"table": "Customer", "id": BO}
        self.gives("select number from Item where about = $p", [[1]], p=post)
        self.gives("select number from Item where customer = $c and customer.id = $c", [[3]], c=bo)
        self.gives("select number from Item where about = $p", [[2]], p={**post, "table": "Photo"})      # The photo has the same ID.
        self.works("update Item set about = $p where number = 3", 1, p=post)
        self.works("update Item set data = $p where number = 3", 1, p=post)
        self.gives("select data from Item where number = 3", [[post]])
        self.refuses("type_mismatch", "select number from Item where about = $p", p=bo)
        self.refuses("type_mismatch", "select number from Item where customer = $p", "update Item set customer = $p where true",
                     "select number from Item where customer.id < $p", p=post)
        self.refuses("type_mismatch", "select number from Item where about = $p", p={**post, "more": 1})
        self.refuses("unknown_table", "select number from Item where about = $p", "select number from Item where customer.id = $p",
                     p={**post, "table": "Nothing"})
        self.refuses("bad_value", "select number from Item where about = $p", p={**post, "id": "x"})
        self.refuses("missing_row", "update Item set about = $p where true", p={**post, "id": row_id(999)})
        # With nothing beside it that asks for a row, it's still one. It doesn't have to be there.
        gone, nothing, bad = {**post, "id": row_id(999)}, {**post, "table": "Nothing"}, {**post, "id": "x"}
        self.gives("select $p as x, count($p) as n, count(distinct $p) as d from Post", [[gone, 1, 1]], p=gone)
        self.gives("select list($p from Post) as l from Photo", [[[post]]], p=post)
        self.gives("select count(*) as n from Item where $p is not null", [[3]], p=gone)
        self.gives("select count(*) as n from Item where $p = $q", [[0]], p=post, q=None)
        for text in ["select $p as x from Post", "select number from Item where $p is null", "select count($p) as n from Item"]:
            self.refuses("unknown_table", text, p=nothing)
            self.refuses("bad_value", text, p=bad)
        self.refuses("type_mismatch", "select number from Item where $p = $q", p=post, q=post)
        self.refuses("type_mismatch", "select $p + 1 as x from Post", "select max($p) as x from Post", "select number from Item where data = $p", "select number from Item where $p", p=post)
        self.refuses("bad_count", "select number from Item limit $p", p=nothing)
        for value in (nothing, bad):
            self.works("update Item set data = $p where number = 3", 1, p=value)
            self.gives("select data from Item where number = 3", [[value]])
        self.refuses("unknown_table", "update Item set data = $p, about = $p where number = 3", p=nothing)

    # Values

    def test_text_takes_type(self):
        self.gives("select number from Item where due = '2026-01-31' and status = 'done' and raw = '00FF'", [[3]])
        self.gives("select number from Item where due = $d and customer = $c", [[3]], d="2026-01-31", c=BO)
        self.works("update Item set data = '[1]' where number = 1", 1)
        self.gives("select data from Item where number = 1", [[[1]]])
        self.refuses("type_mismatch", "select number from Item where status = customer.name", "select number from Item where due = customer.name")
        self.refuses("bad_value", "select number from Item where due = '2026-02-30'", "select number from Item where status = 'lost'",
                     "select id from Customer where id = 'x' and false")

    def test_text_numbers(self):
        self.gives("select number from Item where qty = $a and price = $b", [[2]], a="1", b="9.50")
        self.refuses("type_mismatch", "select number from Item where qty = '1'", "select number from Item where price = '9.50'")

    def test_float_apart(self):
        self.gives("select number from Item where rate > 0.15 and rate + 1 < $n order by number", [[2]], n=1.25)
        self.refuses("type_mismatch", "select rate + qty as a from Item", "select number from Item where rate < price")

    def test_float_finite(self):
        self.refuses("number_overflow", "select $x * 10 as a from Item", "select sum($x) as a from Item", "update Item set rate = $x * -10 where true",
                     "select sum(all $x from Item) as a from Post", x=1e308)
        self.refuses("divide_by_zero", "select rate / 0 as a from Item")
        self.works("update Item set rate = $x where number = 1; update Item set rate = rate * -0.0 where number = 2", 2, x=-0.0)
        self.gives("select rate, $x as a from Item where number < 3", [[0.0, 0.0], [0.0, 0.0]], ["float", "float"], x=-0.0)

    def test_decimal_size(self):
        big = 2**96 - 1
        most = f"{str(big)[:-2]}.{str(big)[-2:]}"
        self.gives("select $n + 0.00 as a from Item limit 1", [[most]], ["decimal(2)"], n=most)
        self.refuses("number_overflow", "select $n + 0.01 as a from Item", n=most)

    def test_decimal_places(self):
        self.gives("select 1.5 + 1.25 as a, 1.25 - 1 as b, 1.5 * 1.25 as c, 5.00 / 2 as d from Item limit 1",
                   [["2.75", "0.25", "1.875", "2.5"]], ["decimal(2)", "decimal(2)", "decimal(3)", "decimal"])
        self.gives("select sum(price) as a, min(price) as b, max(price) as c, avg(price) as d from Item where number < 3",
                   [["17.50", "8.00", "9.50", "8.75"]], ["decimal(2)", "decimal(2)", "decimal(2)", "decimal"])

    def test_fits_by_value(self):
        self.works("update Item set price = 1.250 where number = 1", 1)
        self.gives("select price from Item where number = 1", [["1.25"]])
        self.refuses("bad_value", "update Item set price = 1.255 where number = 1")
        self.works("update Item set price = 3 where number = 1", 1)
        self.refuses("type_mismatch", "update Item set qty = 3.0 where number = 1")

    def test_exact_division(self):
        self.gives("select 7 / 2 as a, 6 / 2 as b from Item limit 1", [["3.5", "3"]], ["decimal", "decimal"])
        self.refuses("inexact", "select 1 / 3 as a from Item", "select avg(qty) as a from Item")

    def test_float_total(self):
        # The exact total of the three nearest floats rounds to 0.6. Adding them in order gives 0.6000000000000001.
        self.gives("select sum(rate) as a from Item", [[0.6]], ["float"])

    def test_sum_end_only(self):
        self.works("update Item set order = 9223372036854775807 where number < 3; update Item set order = -9223372036854775807 where number = 3", 3)
        self.gives("select sum(order) as a from Item", [["9223372036854775807"]])
        self.refuses("number_overflow", "select sum(order) as a from Item where number < 3")

    def test_json_opaque(self):
        self.gives("select data from Item where data is not null", [[{"a": [1]}]])
        self.refuses("type_mismatch", "select number from Item where data = '[1]'", "select number from Item order by data",
                     "select count(*) as n from Item group by data", "select distinct data from Item")
        self.table("bad_rule", "create table A (a json unique)")
        self.refuses("bad_value", "update Item set data = 'null' where number = 1")

    def test_json_exact(self):
        for text in ('{"a": 1, "a": 1}', '[{"b": {"a": 1, "a": 2}}]', "[9223372036854775808]", "[0.12345678901234567890]",
                     "[1e400]", "[1e-400]", "[1e-99999999999999999999]"):
            self.refuses("bad_value", f"update Item set data = '{text}' where number = 1")
            line = '{"ask": "update Item set data = $x where number = 1", "params": {"x": %s}}' % text
            self.assertEqual(self.server.answer(line.encode())["error"]["code"], "bad_value", text)
        self.works("update Item set data = '[9223372036854775807, 0.1, 1.50, 1e2]' where number = 1", 1)
        self.gives("select data from Item where number = 1", [[[9223372036854775807, 0.1, 1.5, 100.0]]])

    def test_bytes_hex(self):
        self.works("update Item set raw = 'AB0f' where number = 1", 1)
        self.gives("select raw from Item where number = 1", [["ab0f"]])
        self.refuses("bad_value", "update Item set raw = 'abc' where number = 1", "update Item set raw = 'zz' where number = 1")

    def test_time_digits(self):
        self.works("update Item set clock = '09:30:00.123456', at = '2026-01-31T09:30:00.123456Z' where number = 1", 1)
        self.gives("select clock, at from Item where number = 1", [["09:30:00.123456", "2026-01-31T09:30:00.123456Z"]])
        self.refuses("bad_value", "update Item set clock = '09:30:00.1234567' where number = 1",
                     "update Item set at = '2026-01-31T09:30:00.1234567Z' where number = 1")

    def test_time_zone(self):
        for zone, kept in [("+15:59", "2026-12-30T17:31:00Z"), ("-15:59", "2027-01-01T01:29:00Z"), ("+00:00", "2026-12-31T09:30:00Z")]:
            self.works(f"update Item set at = '2026-12-31T09:30:00{zone}' where number = 1", 1)
            self.gives("select at from Item where number = 1", [[kept]])
        self.refuses("bad_value", *(f"update Item set at = '{at}' where number = 1" for at in (
            "2026-12-31T09:30:00+16:00", "2026-12-31T09:30:00-16:00", "2026-12-31 09:30:00Z", "2026-12-31 09:30:00+10:00")))

    def test_sortable(self):
        for n, title in enumerate(["\uffff", "\U0001f600", "a", "B", "e\u0301", "\u00e9"]):
            self.works(f"insert into Post set id = '{row_id(910 + n)}', title = $t", 1, t=title)
        self.gives("select title from Post order by title", [["B"], ["P"], ["a"], ["e\u0301"], ["\u00e9"], ["\uffff"], ["\U0001f600"]])
        self.gives("select max(title) as a, min(title) as b from Post", [["\U0001f600", "B"]])
        self.gives("select number, status from Item where status < 'done' order by status desc", [[2, "paid"], [1, "open"]])
        self.gives("select max(status) as a, min(flag) as b, max(flag) as c from Item", [["done", False, True]])
        self.gives("select number from Item order by flag desc, number", [[2], [1], [3]])

    def test_enum_apart(self):
        self.works("create table Job (a enum('open', 'paid', 'done'), b enum('open', 'paid'), c enum('paid', 'open', 'done'))")
        self.works("insert into Job set a = 'paid', b = 'paid', c = 'paid'", 1)
        self.gives("select list(number from Item where status = j.a) as x from Job as j", [[[2]]])
        self.refuses("type_mismatch", "select a from Job where a = b", "select a from Job where c != a", "select a from Job where a < c",
                     "update Job set b = a where true", "select number from Item as i where exists(Job as j where j.b = i.status)")

    # Conditions

    def test_left_to_right(self):
        self.gives("select number from Item where number != 1 and 6 / (number - 1) > 3", [[2]])
        self.gives("select number from Item where number = 1 or 6 / (number - 1) > 3 order by number", [[1], [2]])
        self.refuses("divide_by_zero", "select number from Item where 6 / (number - 1) > 3 and number != 1")

    def test_null_parameter(self):
        self.gives("select number from Item where order = $n", [], n=None)
        self.gives("select number from Item where order != $n", [], n=None)
        self.refuses("use_is_null", "select number from Item where order = null", "select number from Item where null != order")

    def test_same_both_sides(self):
        self.refuses("same_both_sides", "select number from Item where customer = customer", "select number from Item as i where i.qty < qty",
                     "select number from Item where exists(tags where item = item)")

    def test_own_names_first(self):
        self.gives("select number from Item as word where exists(tags where word = 'x')", [[1]])
        self.gives("select name from Customer where exists(items) order by email", [["Ana"], ["Ana"]])
        self.works("create table items (n int)")
        self.gives("select name from Customer where exists(items) order by email", [["Ana"], ["Ana"]])

    def test_alias_names(self):
        # Item has a field `qty` and a way back `tags`. Two small tables beside each other can share a name.
        self.refuses("duplicate_name", "select number from Item as qty", "select number from Item as tags", "select number from Item as id",
                     "select hops from paths(Road, 1) as hops", "select number from Item as i where exists(Tag as i)",
                     "select number from Item as i where exists(Tag as x where exists(Post as i))",
                     "select count(* from Tag as word) as n from Item")
        self.gives("select count(* from Tag as x) as a, count(* from Post as x) as b from Photo as p", [[2, 1]])

    def test_one_looks_first(self):
        self.refuses("not_one", "select one(Item where number = 9).qty as a from Item where false",
                     "update Item set qty = one(Item where number > 0).qty where false")
        self.gives("select one(Customer as c where c = i.customer.boss).name as a from Item as i where i.customer.boss is not null", [["Ana"]])

    # Totals, groups and lists

    def test_other_totals(self):
        self.gives("select sum(qty) as a, min(qty) as b, max(qty) as c, avg(qty) as d from Item where false", [[0, None, None, None]])
        self.gives("select min(qty) as b, max(qty) as c, avg(qty) as d from Item where number < 3", [[1, 2, "1.5"]])

    def test_dotted_total(self):
        self.refuses("repeats", "select sum(item.qty) as a from Tag", "select avg(item.qty) as a from Tag",
                     "select sum(item.qty from Tag) as a from Post")
        self.gives("select sum(all item.qty) as a, max(item.qty) as b from Tag", [[4, 2]])
        self.table(None, one := LEFT + "create table B (a references A unique)")
        server = Server()
        server.answer(json.dumps({"open": {"schema": one, "rows": {}}}).encode())
        self.assertEqual(server.answer(b'{"ask": "select sum(a.n) as s from B", "params": {}}')["error"]["code"], "repeats")

    def test_count_reference(self):
        self.refuses("count_row", "select count(customer) as a from Item")
        self.gives("select count(distinct customer) as a, count(*) as b from Item", [[2, 3]])

    def test_count_table(self):
        self.gives("select count(items where qty > 1) as a, count(* from items where qty > 1) as b, count(items) as c from Customer order by email",
                   [[1, 1, 2], [1, 1, 1], [0, 0, 0]])
        self.works("create table Met (a references Person, b references Person, between a and b inverse met)")
        for a, b in ("pq", "qp", "pr"):
            self.works(f"insert into Met set a = one(Person where name = '{a}'), b = one(Person where name = '{b}')", 1)
        # p met q twice and r once.
        self.gives("select count(met) as a, count(distinct met) as b, count(distinct met as m where m.name = 'q') as c, count(distinct Met) as d "
                   "from Person where name = 'p'", [[3, 2, 1, 3]])
        self.refuses("syntax", "select count(* where true) as a from Item", "select count(* as x) as a from Item", "select count(distinct *) as a from Item")

    def test_missing_group(self):
        self.gives("select order, count(*) as n from Item group by order order by order", [[5, 1], [None, 2]])
        self.gives("select distinct order from Item order by order", [[5], [None]])

    def test_extra_brackets(self):
        """The same request with and without them, for sums that treat a float, a big number or text in their own way."""
        parts = ["number", "rate", "2", "0.5", "null", "$big", "9223372036854775807", "9007199254740993"]
        for signs in ("+-", "*/"):
            for a, b, c in itertools.product(parts, repeat=3):
                for x, y in itertools.product(signs, repeat=2):
                    plain, more = (self.ask(f"select {start} {y} {c} as a from Item order by number", big="9223372036854775808")
                                   for start in (f"{a} {x} {b}", f"({a} {x} {b})"))
                    self.assertEqual(plain.get("rows") or plain["error"]["code"], more.get("rows") or more["error"]["code"], (a, x, b, y, c))
        self.gives("select 10 - (3 - 2) as a, (10 - 3) - 2 as b, 2 * (3 + 1) as c from Item limit 1", [[9, 5, 8]])
        self.gives("select (flag or number = 1) and number < 2 as a, flag or number = 1 and number < 2 as b from Item where number = 2", [[False, True]])
        self.works("select flag and (number = 1 and 1 / 0 = 0) as a from Item group by flag and number = 1")

    def test_group_expression(self):
        self.gives("select qty > 1 as big, count(*) as n from Item group by qty > 1 order by big", [[False, 1], [True, 2]])
        self.refuses("not_fixed", "select qty > 2 as big from Item group by qty > 1")
        same = {"y": 1, "z": 1}
        self.gives("select qty > $z as big, count(*) as n from Item group by qty > $z order by big", [[False, 1], [True, 2]], **same)
        self.refuses("not_fixed", "select qty > 1 as big from Item group by qty > $z", "select qty > $z as big from Item group by qty > 1",
                     "select qty > $y as big from Item group by qty > $z", **same)

    def test_having_needs_group(self):
        self.refuses("having_needs_group", "select number from Item having number > 1")
        self.gives("select count(*) as n from Item having count(*) > 5", [])
        self.gives("select customer.email from Item group by customer having count(*) > 1", [["ana"]])

    def test_having_first(self):
        self.gives("select 1 / (count(*) - 1) as a from Item group by customer having count(*) > 1", [["1"]])
        self.refuses("divide_by_zero", "select 1 / (count(*) - 1) as a from Item group by customer")

    def test_errors_before_limit(self):
        self.refuses("divide_by_zero", "select 1 / (number - 3) as a from Item order by number limit 1")
        self.refuses("divide_by_zero", "select 1 / (number - 1) as a from Item order by number limit 1 offset 1",
                     *(f"select number from Item where 0 / (number - 3) = 0 {tail}" for tail in ("limit 0", "order by number limit 1", "order by status, number limit 0")),
                     "select name from Customer where exists(Item where 0 / (number - 3) = 0)",
                     *(f"select list(number from Item where 0 / (number - 3) = 0 {tail}) as a from Customer" for tail in ("limit 0", "order by number limit 1")))

    def test_output_name_wins(self):
        self.gives("select number, 0 - number as qty from Item order by qty", [[3, -3], [2, -2], [1, -1]])
        # The heading here is `id`, so these sort by the boss's ID and not the customer's.
        self.gives("select boss.id from Customer where boss is null or email = 'cy' order by id", [[ANA], [None]])
        self.refuses("unknown_field", "select qty + 1 as more from Item where more > 1", "select qty + 1 as more from Item group by more")

    def test_no_positions(self):
        self.refuses("bad_sort", "select number from Item order by 1", "select count(*) as n from Item group by 1")

    def test_limit_forms(self):
        self.gives("select number from Item order by number limit $n offset 1", [[2]], n=1)
        self.gives("select count(*) as n from paths(Road, $n)", [[5]], n=1)
        self.refuses("syntax", "select number from Item limit 1 + 1", "select number from Item offset number", "select hops from paths(Road, 1 + 1)")
        self.refuses("bad_count", "select number from Item limit -1", "select number from Item limit 1.5")

    def test_list_only_tail(self):
        self.gives("select list(number from items order by number desc limit 1 offset 1) as a from Customer where email = 'ana'", [[[1]]])
        self.refuses("syntax", *(f"select number from Item where {small} is null" for small in
                                 ("one(Item order by number)", "exists(Item limit 1)", "count(Item limit 1)", "sum(qty from Item order by qty)",
                                  "max(qty from Item offset 1)")))

    def test_list_distinct(self):
        self.gives("select list(distinct price from Item order by price desc) as a from Post", [[["9.50", "8.00"]]])
        self.gives("select list(distinct order from Item order by order) as a from Post", [[[5, None]]])
        self.refuses("distinct_order", "select list(distinct price from Item order by number) as a from Post",
                     "select distinct price from Item order by number")

    def test_list_opaque(self):
        lists = "list(word from tags)"
        self.refuses("type_mismatch", f"select number from Item where {lists} = {lists.replace('tags', 'Tag')}", f"select number from Item order by {lists}",
                     f"select count(*) as n from Item group by {lists}", f"select distinct {lists} as a from Item",
                     f"select count(distinct {lists}) as a from Item")

    def test_lists_in_lists(self):
        def lists(depth):
            return "list(" * depth + "number" + " from Item)" * depth
        self.works(f"select {lists(32)} as a, {lists(32)} as b from Item where false")
        self.refuses("too_deep", f"select {lists(33)} as a from Item where false", f"select list(number, {lists(32)} from Item) as a from Item where false")

    # Graph sources

    def test_cost_rule(self):
        self.works("select hops from cheapest(Road, cost)")
        self.refuses("bad_cost", "select hops from cheapest(Road, toll)", "select hops from cheapest(Knows, since)")
        # -1 is the most a whole number can be more than and still never be negative.
        rules = [("cost > -1", True), ("0 <= cost", True), ("-1 < cost", True), ("cost > -2", False), ("-2 < cost", False),
                           ("cost >= -1", False), ("cost != -1", False), ("cost >= 0 or cost = 5", False), ("cost < 9", False)]
        for i, (rule, fine) in enumerate(rules):
            for where, field in [("Beside", f"cost int check ({rule})"), ("Alone", f"cost int, check ({rule})")]:
                table = f"{where}{i}"
                self.works(f"create table {table} (a references Person, b references Person, {field}, from a to b)")
                if fine:
                    self.works(f"select hops from cheapest({table}, cost)")
                else:
                    self.refuses("bad_cost", f"select hops from cheapest({table}, cost)")

    def test_cost_overflow(self):
        self.works("update Road set cost = 9223372036854775807 where number > 3", 2)
        # Even the least way from q to p is too much now.
        self.refuses("number_overflow", "select hops from cheapest(Road, cost)")
        self.works("update Road set cost = 5 where number = 4; update Road set cost = 9223372036854775797 where number = 5", 2)
        # The least p to p is 5 + 5 + 9223372036854775797, which is the largest int. Every dearer way round is ignored.
        self.gives("select distinct hops from cheapest(Road, cost) where start.name = 'p' and end.name = 'p' order by hops", [[3], [4]])

    def test_steps_from_one(self):
        self.refuses("bad_count", "select hops from paths(Road, 0)")
        self.refuses("bad_count", "select hops from paths(Road, $n)", n=0)

    def test_two_way_loop(self):
        self.gives("select count(*) as n from paths(Knows, 1) where start.name = 't'", [[1]])
        self.gives("select count(*) as n from paths(Knows, 1)", [[7]])

    # Changes

    def test_row_rules_now(self):
        self.refuses("check_failed", "update Item set qty = 0 where number = 1; update Item set qty = 5 where number = 1")
        self.refuses("needs_value", "insert into Post set id = $i; update Post set title = 'x' where true", i=row_id(920))
        self.works("update Item set number = 2 where number = 1; update Item set number = 1 where status = 'paid'", 2)

    def test_cascade_now(self):
        # A reference to several tables cascades too, and only from the row it names. This Post and Photo share an ID.
        self.works("create table Pin (about references Post | Photo on delete cascade, n int)")
        self.works("insert into Pin set about = one(Post), n = 1; insert into Pin set about = one(Photo), n = 2; delete from Post where true", 3)
        self.gives("select n from Pin", [[2]])
        self.works("delete from Item where number = 1; insert into Post set title = 'n'", 2)
        self.gives("select count(*) as n from Tag", [[0]])
        self.gives("delete from Photo where true; select number from Item where about is null order by number", [[2], [3]])

    def test_row_gone(self):
        self.works("create table Pin (about references Post | Photo optional, post references Post optional, n int)")
        self.works("insert into Pin set about = one(Post), post = one(Post), n = 1", 1)
        gone = "delete from Post where true; "
        self.refuses("missing_row", *(gone + f"select {x} as x from Pin" for x in ("about.id", "post.id", "post.title", "about.id is null")))
        self.refuses("delete_blocked", gone + "select n from Pin where about is not null and about = post")
        self.gives("select count(*) as n from paths(Road, 1)", [[5]])
        for_road = "insert into Road set number = 9, start = $i, stop = $i, cost = 1, toll = 1; "
        self.refuses("divide_by_zero", for_road + "select 1 / (count(*) - 5) as x from paths(Road, 1); insert into Person set id = $i, name = 'z'",
                     i=row_id(931))     # The five it had, because the new one has no ends yet.
        self.gives(for_road + "insert into Person set id = $i, name = 'z'; select count(*) as n from paths(Road, 1)", [[6]], i=row_id(931))
        self.works(gone + "update Pin set about = null, post = null where about = post", 2)       # The post and the pin.

    def test_blocked_at_end(self):
        self.refuses("delete_blocked", "delete from Customer where email = 'bo'")
        self.works("delete from Customer where email = 'bo'; delete from Item where number = 3", 2)

    def test_count_changed(self):
        self.works("delete from Item where number = 1", 1)          # Its two tags went as well.
        self.works("delete from Photo where true", 1)               # Item 2 was changed as well.
        self.works("update Item set qty = qty where true", 2)       # Matched, though nothing is different.

    def test_set_by_id(self):
        self.works("create table Pair (other references Pair)")
        self.works("insert into Pair set id = $a, other = $b; insert into Pair set id = $b, other = $a", 2, a=row_id(930), b=row_id(931))
        self.gives("select id, other.id as other from Pair order by id", [[row_id(930), row_id(931)], [row_id(931), row_id(930)]])
        self.refuses("missing_row", "insert into Pair set other = $a", a=row_id(999))
        # The one Post and the one Photo have the same ID, so only its table can tell them apart.
        self.works("update Item set about = one(Photo).id where number = 1; update Item set about = one(Post).id where number = 2", 2)
        self.gives("select number from Item where about = one(Photo)", [[1]])
        self.gives("select number from Item where about = one(Post)", [[2]])
        self.refuses("type_mismatch", "update Item set about = one(Customer where email = 'bo').id where true",
                     f"update Item set about = '{row_id(10)}' where true")

    # Headings

    def test_heading_text(self):
        reply = self.ask("select number, customer.name, qty +  1, sum(1 from tags), one(Post).title, (number), (customer.name) from Item limit 1")
        self.assertEqual([h for h, _ in reply["columns"]], ["number", "name", "qty +  1", "sum(1 from tags)", "title", "(number)", "(customer.name)"])

    # Search

    def notes(self):
        """Four words in three rows, and a fourth row with no text. Only Note.body can be searched."""
        self.works("create table Note (n int unique, body text optional, title text optional, spot vector(2) optional, flat vector(2, euclidean) optional, "
                   "score float optional, data json optional); create text index on Note (body)")
        self.works("insert into Note set n = 1, body = 'Red SKU-1042', spot = '[1, 0]'; insert into Note set n = 2, body = 'blue', spot = '[0, 2]'; "
                   "insert into Note set n = 3, body = 'blue', flat = '[3, 4]'; insert into Note set n = 4, title = 'red'", 4)

    def test_search_words(self):
        self.notes()
        for words in ("sku", "1042", "sku1042", "SKU-1042", "sku.1042", "réd", "nothing red"):
            self.gives("select n from Note where matches(body, $w)", [[1]], w=words)
        for words in ("sk", "042", "sku10", "re"):
            self.gives("select n from Note where matches(body, $w)", [], w=words)
        self.works("update Note set body = '東京都' where n = 4", 1)
        for words, found in [("京", [[4]]), ("京都", [[4]]), ("東都", [[4]]), ("大", [])]:
            self.gives("select n from Note where matches(body, $w)", found, w=words)
        self.gives("select n from Note where matches_all(body, '東都')", [])        # Its letters are there, and that pair isn't.

    def test_search_any_word(self):
        self.notes()
        self.gives("select n from Note where matches(body, 'red blue') order by n", [[1], [2], [3]])
        self.gives("select n from Note where matches_all(body, 'red blue') order by n", [])
        self.gives("select n from Note where matches_all(body, 'sku1042 red') order by n", [[1]])

    def test_search_index_first(self):
        self.notes()
        self.refuses("no_text_index", "select n from Note where matches(title, 'red')", "select score(title, 'red') as s from Note where false",
                     "select n from Note where matches(title, 'red'); create text index on Note (title)")
        self.gives("create text index on Note (title); select n from Note where matches(title, 'red')", [[4]])

    def test_search_needs_words(self):
        self.notes()
        for words in ("!!", "", " ", "- -", "\u0301", None):
            self.refuses("no_words", *(f"select {f}(body, $w) as x from Note where false" for f in ("matches", "matches_all", "score")), w=words)

    def test_search_fixed(self):
        self.notes()
        self.refuses("type_mismatch", "select matches(body, title) as x from Note", "select matches(body, 5) as x from Note", "select matches('red', 'red') as x from Note",
                     "select distance(spot, flat) as x from Note", "select matches(n, 'red') as x from Note", "select distance(body, '[1, 0]') as x from Note",
                     "select matches(spot, 'red') as x from Note", "select matches($w, 'red') as x from Note", w="red")

    def test_text_index_changes(self):
        self.notes()
        self.refuses("field_in_use", "alter table Note drop column body with data")
        self.gives("alter table Note rename column body to words, rename to Page; select n from Page where matches(words, 'red')", [[1]])
        self.refuses("unknown_index", "drop index on Page (words)", "drop text index on Page (title)")
        self.refuses("bad_rule", "create text index on Page (words)", "drop text index on Page (n)", "drop text index on Page (id)")
        self.gives("create text index twice on Page (words); drop index twice; select n from Page where matches(words, 'red')", [[1]])
        self.refuses("no_text_index", "drop text index on Page (words); select n from Page where matches(words, 'red')")
        self.works("drop text index on Page (words); alter table Page drop column words with data")

    def test_search_word_limit(self):
        self.notes()
        most = " ".join(f"w{n}" for n in range(1000))
        self.gives("select count(*) as n from Note where matches(body, $w)", [[0]], w=most)
        self.gives("select count(*) as n from Note where matches(body, $w)", [[1]], w=" ".join(["Red"] * 5000))
        self.refuses("too_many_words", "select n from Note where matches(body, $w)", "select score(body, $w) as s from Note where false", w=most + " red")
        self.refuses("too_many_words", "select n from Note where matches(body, $w)", w=most.replace("w998 w999", "w998-w999"))     # The joined form counts.
        # The text is measured in bytes, whatever is in it, and before anything looks for words.
        self.gives("select count(*) as n from Note where matches(body, $w)", [[1]], w="red" + " " * 65_533)
        self.gives("select count(*) as n from Note where matches(body, $w)", [[0]], w="\u00e9" * 32_768)
        self.refuses("no_words", "select n from Note where matches(body, $w)", w="!" * 65_536)
        for words in ("red" + " " * 65_534, "\u00e9" * 32_768 + "a", "!" * 65_537):
            self.refuses("too_many_words", "select n from Note where matches(body, $w)", w=words)

    def test_score_whole_table(self):
        self.notes()
        # N = 3 and W = 6: red, sku, 1042, sku1042, blue, blue. `blue` is in 2 rows, once in each, and each has 1 word.
        blue = math.log(1 + 1.5 / 2.5) * 2.2 / (1 + 1.2 * (0.5 + 0.5 * 1 * 3 / 6))
        for more in ("", " and n = 2", " and not matches(body, 'red')"):
            for (found,) in self.ask(f"select score(body, 'blue') as s from Note where matches(body, 'blue'){more}")["rows"]:
                self.assertAlmostEqual(found, blue, delta=1e-12)
        # Without row 3, N = 2 and W = 5, and `blue` is in one row.
        found = self.ask("delete from Note where n = 3; select score(body, 'blue') as s from Note where n = 2")["rows"][0][0]
        self.assertAlmostEqual(found, math.log(1 + 1.5 / 1.5) * 2.2 / (1 + 1.2 * (0.5 + 0.5 * 1 * 2 / 5)), delta=1e-12)

    def test_score_missing(self):
        self.notes()
        self.gives("select n, score(body, 'red') = 0 as nothing, score(body, 'red') is null as missing from Note order by n",
                   [[1, False, False], [2, True, False], [3, True, False], [4, None, True]])

    def test_search_ties(self):
        self.notes()
        for column in ("body, 'blue'", "body, 'red blue nothing'"):
            self.gives(f"select n from Note where n > 1 order by score({column}) desc", [[2], [3], [4]])
        self.works("insert into Note set n = 0, id = $id, body = 'blue'", 1, id="00000000-0000-7000-8000-000000000001")
        # The newest row has the lowest number and the lowest ID, and it still comes last.
        reply = self.ask("select n from Note where matches(body, 'blue') order by score(body, 'blue')")
        self.assertEqual(reply["rows"], [[2], [3], [0]])
        self.assertEqual([n for n, _ in self.ask("select n, score(body, 'blue') * 2 as twice from Note where matches(body, 'blue') order by twice desc")["rows"]], [2, 3, 0])
        self.gives("select n from Note where matches(body, 'blue') order by distance(flat, '[0, 0]'), n", [[3], [0], [2]])

    def test_vector_rounding(self):
        self.notes()
        for sent, back in [([0.1, 1], [0.1, 1.0]), ([0.123456789, -0.0], [0.12345679, 0.0]), ("[1e-60, 16777217]", [0.0, 16777216.0]),
                           ("[0.12345678901234567890, 100000000000000000000000]", [0.12345679, 1e23])]:
            self.works("update Note set flat = $v where n = 1", 1, v=sent)
            self.gives("select flat from Note where n = 1", [[back]], ["vector(2)"])
            self.works("update Note set flat = $v where n = 1", 1, v=back)
            self.gives("select flat from Note where n = 1", [[back]])

    def test_vector_refused(self):
        self.notes()
        for bad in ([1], [1, 2, 3], [], [1, "2"], [1, None], [1, True], [1, [2]], [1, 3.5e38], "[1, 2", "1, 2", "x", "[1, NaN]", "{}", [0, 0], [1e-60, -0.0]):
            self.refuses("bad_value", "update Note set spot = $v where n = 1", "select distance(spot, $v) as d from Note where false", v=bad)
        self.refuses("bad_value", "select distance(spot, $v) as d from Note where false", "select distance(flat, $v) as d from Note", v=None)
        self.works("update Note set flat = '[0, 0]' where n = 1; update Note set spot = null where n = 1", 2)
        self.refuses("bad_value", "update Note set spot = flat where n = 1")       # Zeros are fine in flat, which isn't measured by cosine.
        self.refuses("type_mismatch", "update Note set spot = $v where n = 1", v=5)

    def test_vector_opaque(self):
        self.notes()
        self.refuses("type_mismatch", "select n from Note where spot = flat", "select n from Note where spot = '[1, 0]'", "select n from Note order by spot",
                     "select count(*) as n from Note group by spot", "select distinct spot from Note", "select min(spot) as x from Note",
                     "select count(distinct spot) as x from Note", "update Note set data = spot where true", "update Note set spot = data where true",
                     "create table Other (long vector(3)); update Note set spot = one(Other).long where true")
        self.table("bad_rule", "create table A (v vector(2) unique)", "create table A (v vector(2), n int, unique (n, v))", "create table A (v vector(2)); create index on A (v)",
                   "create table A (v vector(2) default '[1, 2]')", "create table A (v vector(2)); create text index on A (v)")
        self.gives("select n, count(spot) as c from Note where spot is not null group by n order by n", [[1, 1], [2, 1]])
        self.gives("select list(spot from Note where n < 4 order by n) as x from Post", [[[[1.0, 0.0], [0.0, 2.0], None]]], ["list(vector(2))"])

    def test_vector_measure(self):
        self.table(None, "create table A (a vector(1), b vector(16000, COSINE), c vector(2, euclidean), d Vector(2, dot))")
        self.table("bad_rule", "create table A (v vector(0))", "create table A (v vector(16001))", "create table A (v vector(99999999999999999999))")
        self.table("syntax", "create table A (v vector)", "create table A (v vector())", "create table A (v vector(2, manhattan))", "create table A (v vector(2, 'dot'))",
                   "create table A (v vector(-1))", "create table A (v vector(1.5))", "create table A (v vector(2, dot, dot))")
        self.works("create table Spot (a vector(2), b vector(2, cosine), c vector(2, euclidean), d vector(2, dot)); "
                   "insert into Spot set a = '[3, 4]', b = '[3, 4]', c = '[3, 4]', d = '[3, 4]'")
        # a·b is 6, |a| is 5 and |b| is 2, so cosine is 1 - 6 / 10. (3, 4) to (2, 0) is the root of 1 + 16.
        self.gives("select distance(a, $v) as a, distance(b, $v) as b, distance(c, $v) as c, distance(d, $v) as d from Spot", [[0.4, 0.4, 17**0.5, -6.0]], v=[2, 0])

    # The ones about changing the structure are in structure_readings.py.

    def test_every_reading_has_a_test(self):
        tested = {name[5:].replace("_", "-") for name in dir(self) if name.startswith("test_")} - {"every-reading-has-a-test"}
        self.assertEqual(tested, set(known_readings()))


del Case      # Or its own tests would run here again.

if __name__ == "__main__":
    unittest.main()
