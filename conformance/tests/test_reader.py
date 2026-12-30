"""A sloppy question proves nothing, so the reader refuses it."""
import json
import tempfile
import unittest
from pathlib import Path

from conformance.compare import Loose, difference, key, problem, rows_fit
from conformance.reader import known_codes, known_readings
from conformance.tests.test_run import runner

GOOD = """data: tiny

=== Both things
why: They're the two rows.
--- ask
select number from Thing order by number
--- answer
{"number": "int"}
[1]
[2]
"""
CHANGE = """
=== Take one away
why: Row b is number 2.
--- ask
delete from Thing where number = 2
--- changed 1
--- after
- b
"""


def files(folder, text, rows='table Thing number\na [1]\nb [2]\n', **more):
    for name in ("questions", "data"):
        (Path(folder) / name).mkdir()
    (Path(folder) / "questions" / "q.txt").write_text(text)
    (Path(folder) / "data" / "tiny.sql").write_text(
        "create table Thing (number int, next references Thing optional, note text optional)")
    (Path(folder) / "data" / "tiny.rows").write_text(rows)
    for name, body in more.items():
        (Path(folder) / "data" / f"{name}.rows").write_text(body)


class Reading(unittest.TestCase):
    def run_text(self, text, **more):
        with tempfile.TemporaryDirectory() as folder:
            files(folder, text, **more)
            return runner(folder=folder)

    def passes(self, text, **more):
        code, out = self.run_text(text, **more)
        self.assertEqual(code, 0, out)

    def refuses(self, text, why, **more):
        code, out = self.run_text(text, **more)
        self.assertEqual(code, 1, out)
        self.assertIn("Can't use", out)
        self.assertRegex(out, why)

    def fails(self, text, why, **more):
        code, out = self.run_text(text, **more)
        self.assertEqual(code, 1, out)
        self.assertIn("✗", out)
        self.assertRegex(out, why)

    def test_good_ones(self):
        self.passes(GOOD + CHANGE)

    def test_only_a_line_feed_ends_a_line(self):
        """Python counts these four as the end of a line too, so a text that holds one could be cut in half."""
        for c in "\x1e\x85\u2028\u2029":
            said = f"x{c}y"
            text = GOOD.replace("Thing order by number", f"Thing where note = '{said}'").replace("[2]\n", "")
            with self.subTest(hex(ord(c))):
                self.passes(text, rows=f'table Thing number note\na {json.dumps([1, said], ensure_ascii=False)}\nb [2, "x"]\n')

    def test_a_carriage_return_stays_one(self):
        text = GOOD.replace("Thing order by number", "Thing where note = 'x\ry'").replace("[2]\n", "")
        self.passes(text, rows='table Thing number note\na [1, "x\\ry"]\nb [2, "x\\ny"]\n')

    def test_a_line_can_end_the_way_windows_ends_it(self):
        """Then `x` and `y` are on two lines of the request, with a carriage return and a line feed between them."""
        text = (GOOD + CHANGE).replace("Thing order by number", "Thing where note = 'x\ny'").replace("[2]\n", "")
        rows = 'table Thing number note\na [1, "x\\r\\ny"]\nb [2, "x\\ny"]\n'
        self.passes(text.replace("\n", "\r\n"), rows=rows.replace("\n", "\r\n"))
        self.passes(GOOD.replace("data: tiny", "data: other").replace("\n", "\r\n"),
                    other="schema tiny\r\ntable Thing number\r\nx [1]\r\n\r\ny [2]\r\n")
        self.fails(text.replace("\n", "\r\n"), "The row .* is missing", rows=rows.replace("\\r", ""))

    def test_an_expected_float_has_to_be_one(self):
        """The nearest float to 9007199254740993 ends in 2, so no program could give it."""
        dial = """=== A dial
why: It's what was saved.
--- schema
create table Dial (rate float)
--- rows
table Dial rate
a [9007199254740992.0]
--- ask
select rate from Dial
--- answer
{"rate": "float"}
[%s]
"""
        self.passes(dial % "9007199254740992.0")
        self.passes(dial % "9007199254740992")
        for said in ("9007199254740993", "1" + "0" * 400):
            self.refuses(dial % said, "isn't how float is written")
        self.refuses(dial.replace("a [9007199254740992.0]", "a [9007199254740993]") % "9007199254740992.0", "9007199254740993")

    def test_a_blocked_delete_names_what_blocks_it(self):
        text = """=== Two things
why: Thing b points at thing a.
data: tiny
--- ask
delete from Thing where number = 1
--- refuse delete_blocked
"""
        rows = 'table Thing number next\na [1, null]\nb [2, "@a"]\n'
        self.refuses(text, "blocked by", rows=rows)
        self.passes(text + "blocked by Thing.next 1\n", rows=rows)

    def test_a_blocked_delete_can_only_be_blocked_by_a_reference(self):
        text = """=== Two things
why: Thing b points at thing a.
data: tiny
--- ask
delete from Thing where number = 1
--- refuse delete_blocked
"""
        rows = 'table Thing number next\na [1, null]\nb [2, "@a"]\n'
        for line, why in [("Thing.next 0", "one row or more"), ("Think.next 1", "Think.next"), ("Thing.nest 1", "Thing.nest"),
                          ("Thing.number 1", "Thing.number"), ("Thing.id 1", "Thing.id"),
                          ("Thing.next 1\nblocked by Thing.next 1", "twice"), ("Thing.next 1\nblocked by Thing.next 2", "twice")]:
            with self.subTest(line):
                self.refuses(text + f"blocked by {line}\n", why, rows=rows)

    def test_only_a_blocked_delete_has_blockers(self):
        text = GOOD + CHANGE.replace("number = 2", "number = 'x'").replace("--- changed 1\n--- after\n- b\n", "--- refuse type_mismatch\n")
        self.passes(text)
        self.refuses(text + "blocked by Thing.next 1\n", "Only --- refuse delete_blocked")

    def test_a_table_made_on_the_way_can_block_a_delete(self):
        ask = """
=== A new table that points at an old one
why: The new row points at thing a, first from an earlier request and then from the same one.
--- ask
create table Extra (thing references Thing); insert into Extra set thing = one(Thing where number = 1)
--- changed 1
--- after
+ table Extra
+ Extra {"thing": "@a"}
--- ask
delete from Thing where number = 1
--- refuse delete_blocked
blocked by Extra.thing 1
--- ask
create table More (thing references Thing); insert into More set thing = one(Thing where number = 1); delete from Thing where number = 1
--- refuse delete_blocked
blocked by More.thing 1
blocked by Extra.thing 1
"""
        self.passes(GOOD + ask)
        self.refuses(GOOD + ask + "--- ask\ndelete from Thing where number = 1\n--- refuse delete_blocked\nblocked by More.thing 1\n", "More.thing")

    def test_no_answer_holds_a_minus_zero(self):
        """A float can be given as -0.0 and is saved as 0.0. No program may give it back."""
        dial = """=== A dial at zero
why: -0.0 is saved as 0.0.
--- schema
create table Dial (rate float, price decimal(2))
--- rows
table Dial rate price
a [-0.0, "0.00"]
--- ask
select rate, price, rate as r2 from Dial
--- answer
{"rate": "float", "price": "decimal(2)", "r2": "float"}
[0.0, "0.00", 0]
--- ask
update Dial set rate = -0.0, price = -0.00 where true
--- changed 1
--- after
~ a {"rate": 0.0, "price": "0.00"}
"""
        self.passes(dial)
        for old, new in [("[0.0,", "[-0.0,"), ("[0.0,", "[-0e5,"), ('"0.00", 0]', '"-0.00", 0]')]:
            with self.subTest(new):
                self.assertIn(old, dial)
                self.refuses(dial.replace(old, new), "-0.0+\"? isn't how")
        self.fails(dial.replace('{"rate": 0.0', '{"rate": -0.0'), "--- after has a value that doesn't fit: -0.0 isn't how float is written")

    def test_sloppy_ones(self):
        for name, old, new, why in [
            ("no why", "why: They're the two rows.\n", "", "why:"),
            ("empty why", "why: They're the two rows.", "why:", "why:"),
            ("unknown reading", "why:", "reading: made-up\nwhy:", "made-up"),
            ("unknown data", "data: tiny", "data: huge", "huge"),
            ("no result", GOOD[GOOD.index("--- answer"):], "", "no --- answer"),
            ("unknown part", "--- answer", "--- anser", "anser"),
            ("wrong form", "[1]\n", '["1"]\n', "isn't how int is written"),
            ("true for one", "[1]\n", "[true]\n", "isn't how int is written"),
            ("too many values", "[1]\n", "[1, 2]\n", "should have 1"),
            ("not JSON", "[1]\n", "[1\n", "JSON"),
            ("unknown type", '"int"', '"integer"', "no type"),
        ]:
            with self.subTest(name):
                self.assertIn(old, GOOD)
                self.refuses(GOOD.replace(old, new, 1), why)

    def test_sloppy_changes(self):
        for name, old, new, why in [
            ("no after", "--- after\n- b\n", "", "no --- after"),
            ("unknown label", "- b", "- c", "label 'c'"),
            ("after with no count", "--- changed 1\n", "--- answer\n{\"n\": \"int\"}\n", "no --- changed"),
            ("unknown code", "--- changed 1\n--- after\n- b", "--- refuse nonsense", "nonsense"),
            ("after a refusal", "--- changed 1", "--- refuse not_one", "after an answer"),
            ("two results", "--- changed 1", "--- changed 1\n--- changed 1", "twice"),
            ("odd line", "- b", "b", "makes no sense"),
        ]:
            with self.subTest(name):
                self.assertIn(old, CHANGE)
                self.refuses(GOOD + CHANGE.replace(old, new, 1), why)
        self.refuses(GOOD + GOOD.replace("data: tiny", ""), "same title")
        self.refuses(GOOD.replace("select", "delete from Thing where true; select"), "no --- after")

    def test_labels(self):
        ask = """
=== A label in params, and @ in text
why: Row a is number 1.
--- ask
update Thing set note = $note, next = $next where number = 1
--- params
{"note": "@@home", "next": "@b"}
--- changed 1
--- after
~ a {"note": "@@home", "next": "@b"}
--- ask
select id, next.id as next, note from Thing where number = 1
--- answer
{"id": "id", "next": "id", "note": "text"}
["@a", "@b", "@@home"]
"""
        self.passes(GOOD + ask)
        self.refuses(GOOD + ask.replace('"@b"}\n--- changed', '"@z"}\n--- changed'), "label '@z'")
        self.fails(GOOD + ask.replace('["@a", "@b"', '["@b", "@b"'), "'id' should be")

    def test_new_rows(self):
        ask = """
=== Two new rows that point at each other
why: They're the two inserts.
--- ask
insert into Thing set id = $x, number = 3, next = $y; insert into Thing set id = $y, number = 4, next = $x
--- params
{"x": "019b0000-0000-7000-8000-0000000000f1", "y": "019b0000-0000-7000-8000-0000000000f2"}
--- changed 2
--- after
+ Thing c {"number": 3, "next": "@d"}
+ Thing d {"number": 4, "next": "@c"}
--- ask
delete from Thing where id = $c or id = $d
--- params
{"c": "@c", "d": "@d"}
--- changed 2
--- after
- c
- d
"""
        self.passes(GOOD + ask)
        self.passes(GOOD + ask.replace('c {"number"', 'c {"id": "019b0000-0000-7000-8000-0000000000f1", "number"'))
        self.fails(GOOD + ask.replace('c {"number"', 'c {"id": "019b0000-0000-7000-8000-0000000000f2", "number"'), "new row")
        self.fails(GOOD + ask.replace('"@d"}\n+', '"@c"}\n+'), "new row")

    def test_new_rows_through_a_reference_to_several_tables(self):
        ask = """
=== A new row that points at another new row
why: The comment is on the new post.
--- schema
create table Post (title text); create table Photo (title text); create table Comment (n int, about references Post | Photo)
--- rows
table Post title
--- ask
insert into Post set title = 'a'; insert into Comment set n = 1, about = one(Post)
--- changed 2
--- after
+ Comment c {"n": 1, "about": "@p"}
+ Post p {"title": "a"}
"""
        self.passes(GOOD + ask)
        self.fails(GOOD + ask.replace('"@p"', '"@c"'), 'should have a new row .*"id": "@c"')

    def test_new_tables(self):
        ask = """
=== A new table
why: It's made and filled in one request.
--- ask
create table Extra (n int); insert into Extra set n = 1
--- changed 1
--- after
+ table Extra
+ Extra {"n": 1}
"""
        self.passes(GOOD + ask)
        self.fails(GOOD + ask.replace("+ table Extra\n", "").replace('+ Extra {"n": 1}\n', ""), "Extra")
        self.fails(GOOD + ask.replace('+ Extra {"n": 1}\n', ""), "shouldn't be there")

    def test_rows_can_share_tables(self):
        self.passes(GOOD.replace("data: tiny", "data: other"),
                    other="# the same tables\nschema tiny\ntable Thing number\nx [1]\n\ny [2]\n")
        own = GOOD.replace("--- ask", "--- schema\ncreate table Thing (number int)\n--- rows\ntable Thing number\n"
                           "q [2]\nr [1]\n--- ask")
        self.passes(own)

    def test_comments(self):
        self.passes(GOOD.replace("===", "# a note\n===") + "\n# another\n" + CHANGE)


class Lists(unittest.TestCase):
    def test_loose_lists_are_paired_up(self):
        """Each expected row can only be used once, even when a loose list could match two of them."""
        types = ["list(int)"]
        loose = Loose.any_order([[Loose.any_order([1, 2])], [[1, 2]]])
        self.assertTrue(rows_fit(types, loose, [[[1, 2]], [[2, 1]]]))
        self.assertTrue(rows_fit(types, loose, [[[1, 2]], [[1, 2]]]))
        self.assertFalse(rows_fit(types, loose, [[[2, 1]], [[2, 1]]]))

    def test_a_number_too_big_for_a_float_only_fails_to_match(self):
        for huge in (10**400, -10**400):
            reply = {"columns": [["f", "float"], ["l", "list(float)"]], "rows": [[huge, [huge]]], "changed": 0}
            columns = [("f", "float"), ("l", "list(float)")]
            self.assertTrue(difference(columns, Loose.in_order([[1.0, [1.0]]]), reply))
        self.assertEqual(key("float", 5), key("float", 5.0))

    def test_ties(self):
        loose = Loose((((([1]), ([2]), ([2])), 2),))
        self.assertTrue(rows_fit(["int"], loose, [[2], [2]]))
        self.assertTrue(rows_fit(["int"], loose, [[2], [1]]))
        self.assertFalse(rows_fit(["int"], loose, [[1], [1]]))
        self.assertFalse(rows_fit(["int"], loose, [[1]]))

    def test_exact_values(self):
        def fits(type, expected, actual):
            return rows_fit([type], Loose.in_order([[expected]]), [[actual]])
        for type, a, b in [("int", 1, True), ("int", 1, "1"), ("int", 1, 1.0), ("list(int)", [1], 1),
                           ("float", 0.0, -0.0), ("json", {"a": 1}, {"a": 1.0}), ("json", {"a": 1}, {"a": True}),
                           ("text", "é", "e\u0301"), ("decimal(2)", "1.50", "1.5"), ("int", None, 0),
                           ("list(int, text)", [[1, "a"]], [1, "a"]), ("boolean", False, 0), ("list(int)", [], None)]:
            with self.subTest(type=type, a=a, b=b):
                self.assertFalse(fits(type, a, b))
                self.assertFalse(fits(type, b, a))
        post = {"table": "Post", "id": "019b0000-0000-7000-8000-00000000000a"}
        for other in ({**post, "table": "Photo"}, {**post, "table": None}, {**post, "id": post["id"].upper()}, {**post, "n": 1}, {"table": "Post"}, post["id"], None):
            self.assertFalse(fits("table_and_id", post, other), other)
            self.assertFalse(fits("list(table_and_id)", [post], [other]), other)
        self.assertTrue(fits("table_and_id", post, {"id": post["id"], "table": "Post"}))
        self.assertTrue(fits("float", 5.0, 5))
        self.assertTrue(fits("json", {"a": 1, "b": 2}, {"b": 2, "a": 1}))

    def test_impossible_expectations(self):
        row_id = "019b0000-0000-7000-8000-00000000000a"
        for type, value in [("int", 2**53), ("int", "5"), ("decimal(2)", "1.5"), ("decimal", "1.50"), ("decimal", 1),
                            ("time", "09:30:00.50"), ("timestamp", "2026-01-01 00:00:00Z"), ("bytes", "0F"),
                            ("list(int)", 1), ("null", 0), ("float", -0.0), ("decimal", "-0"), ("decimal(0)", "-0"), ("decimal(2)", "-0.00"),
                            ("list(float)", [1.0, -0.0]), ("list(decimal(2))", Loose.any_order(["0.00", "-0.00"])),
                            ("list(int, float)", [[1, -0.0]]), ("list(list(decimal))", [["0"], ["-0"]]),
                            *(("table_and_id", v) for v in (row_id, {"table": "Post"}, {"id": row_id}, {"table": "Post", "id": None}, {"table": None, "id": row_id}, {"table": "", "id": row_id},
                                                            {"table": "Post", "id": row_id.upper()}, {"table": "Post", "id": row_id, "n": 1}, ["Post", row_id]))]:
            with self.subTest(type=type, value=value):
                self.assertIsNotNone(problem(type, value))
        for type, value in [("float", 0.0), ("float", 0), ("float", -0.5), ("decimal", "0"), ("decimal", "-0.5"), ("decimal(2)", "-0.01"),
                            ("decimal(0)", "-10"), ("json", -0.0), ("list(json)", [-0.0]), ("text", "-0"), ("list(float)", [0.0, -1.0]),
                            ("table_and_id", {"table": "Post", "id": row_id})]:
            with self.subTest(type=type, value=value):
                self.assertIsNone(problem(type, value))


class Pages(unittest.TestCase):
    def test_names_come_from_the_pages(self):
        self.assertTrue({"syntax", "work_limit", "same_both_sides", "id_taken", "divide_by_zero"} <= known_codes())
        self.assertTrue({"whole-request-first", "heading-text", "set-by-id"} <= known_readings())
        self.assertNotIn("name", known_readings())

    def test_every_code_in_the_reference_is_on_the_page(self):
        import re
        used = set()
        for path in (Path(__file__).resolve().parents[1] / "reference").glob("*.py"):
            used |= set(re.findall(r'Refused\(\s*"([a-z_]+)"', path.read_text()))
        self.assertGreater(len(used), 30)
        self.assertEqual(used - known_codes(), set())
        self.assertEqual(known_codes() - used, set())


if __name__ == "__main__":
    unittest.main()
