"""Tests what the runner says about a changed structure, and that it notices one value that's wrong."""
import json
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from conformance import after, run
from conformance.reader import BadQuestion, Codes, Reader
from conformance.reference.serve import Server
from conformance.targets import Program
from conformance.tests.test_meddling import harmless, meddle, places

START = """=== One
why: By hand.
--- schema
create table Shop (n int);
create table Item (n int, c int, at references Shop | Item optional)
--- rows
table Shop n
p [7]
table Item n c at
x [1, 5, "@p"]
y [2, 6, null]
--- ask
"""
CHANGE = "alter table Item alter column c type decimal(1), drop column n with data\n--- changed 0\n--- after\n"
FIELDS = "~ table Item (c decimal(1), at references Shop | Item optional)\n"
ROWS = '~ x {"c": "5.0"}\n~ y {"c": "6.0"}\n'


class Reference(Program):
    """The reference without a second process. `change` can alter a reply on its way."""
    def __init__(self, change=lambda message, reply: reply):
        super().__init__("nothing", 1)
        self.server, self.change = Server(), change

    def exchange(self, message):
        return json.dumps(self.change(message, self.server.answer(json.dumps(message).encode()))).encode()


def outcome(text, target=None):
    """What running one question says: nothing if it passes."""
    with tempfile.TemporaryDirectory() as folder:
        (Path(folder) / "questions").mkdir()
        (Path(folder) / "questions" / "one.txt").write_text(text)
        questions, problems = Reader(folder).read_all()
    if problems:
        return problems[0]
    (_, _, said), = run.ask_all(questions, target or Reference())
    return said


class After(unittest.TestCase):
    def fails(self, text, said, target=None):
        self.assertIn(said, outcome(START + text, target))

    def test_a_full_account_passes(self):
        self.assertEqual(outcome(START + CHANGE + FIELDS + ROWS), "")

    def test_every_part_of_it_is_needed(self):
        self.fails(CHANGE + ROWS, "doesn't fit")
        self.fails(CHANGE, "wrong fields")
        self.fails(CHANGE + FIELDS, "doesn't say what c is now")
        self.fails(CHANGE + FIELDS + '~ x {"c": "5.0"}\n', "doesn't say what c is now in the row @y")
        self.fails(CHANGE + FIELDS.replace("(1)", "(2)") + ROWS, "should have c")
        self.fails(CHANGE + FIELDS.replace("decimal(1)", "int") + ROWS, "doesn't fit")
        self.fails(CHANGE + FIELDS + ROWS.replace("6.0", "6.1"), "should have c")
        self.fails(CHANGE + FIELDS.replace("(c", "(n int, c") + ROWS, "wrong fields")
        self.fails(CHANGE + FIELDS.replace(", at references Shop | Item optional", "") + ROWS, "wrong fields")
        self.fails(CHANGE + FIELDS.replace("c dec", "d dec") + ROWS.replace('"c"', '"d"'), "wrong fields")

    def test_a_missing_value_has_to_be_said_too(self):
        ask = "alter table Item add column e int optional\n--- changed 0\n--- after\n~ table Item (n int, c int, at references Shop | Item optional, e int optional)\n"
        self.fails(ask + '~ x {"e": null}\n', "doesn't say what e is now")
        self.assertEqual(outcome(START + ask + '~ x {"e": null}\n~ y {"e": null}\n'), "")

    def test_a_renamed_table(self):
        ask = "alter table Shop rename to Store\n--- changed 0\n--- after\n"
        self.fails(ask, "Shop is gone")
        self.fails(ask + "~ table Shop to Store\n", "should have at")       # x says which table it points at.
        self.assertEqual(outcome(START + ask + '~ table Shop to Store\n~ table Item (n int, c int, at references Store | Item optional)\n~ x {"at": "@p"}\n'), "")
        self.fails(ask + "~ table Shop to Item\n", "two tables")
        self.fails(ask + "~ table Nope to Store\n", "wasn't there")
        self.fails(ask + "~ table Shop to Store\n~ table Shop to Other\n", "two lines")

    def test_a_dropped_table(self):
        ask = "alter table Item drop column at with data; drop table Shop with data\n--- changed 0\n--- after\n~ table Item (n int, c int)\n"
        self.assertEqual(outcome(START + ask + "- table Shop\n"), "")
        self.fails(ask, "Shop is gone")
        self.fails(ask + "- table Shop\n- p\n", "already gone")
        self.fails(ask + "- table Shop\n- table Item\n", "two lines")
        self.fails("select n from Item where n = 0\n--- answer\n{\"n\": \"int\"}\n--- changed 0\n--- after\n- table Shop\n", "shouldn't be there")

    def test_a_new_table(self):
        ask = "create table New (n int); alter table New add column e int\n--- changed 0\n--- after\n"
        self.assertEqual(outcome(START + ask + "+ table New (n int, e int)\n"), "")
        self.fails(ask, "shouldn't be there")
        self.fails(ask + "+ table Shop (n int)\n", "was there before")
        self.fails("select n from Item where n = 0\n--- answer\n{\"n\": \"int\"}\n--- changed 0\n--- after\n+ table Extra (n int)\n", "Extra is gone")

    def test_two_new_tables_and_only_one_with_its_fields(self):
        ask = "create table A (n int); create table B (n int); alter table B add column c int\n--- changed 0\n--- after\n"
        for lines in ("+ table A\n+ table B (n int, c int)\n", "+ table B (n int, c int)\n+ table A\n"):
            self.assertEqual(outcome(START + ask + lines), "")
        self.fails(ask + "+ table A\n+ table B (n int, c int)\n+ table Shop (n int)\n", "was there before")
        self.fails(ask + "+ table A\n+ table B\n+ table A\n", "was there before")
        self.fails(ask + "+ table A\n+ table B (n int)\n+ B {\"n\": 1}\n", "should have a new row")
        self.fails(ask + "+ table A\n", "shouldn't be there")

    def test_a_new_table_beside_a_new_type_and_a_new_name(self):
        """Only A leaves its fields to the request, so nothing else in there matters."""
        ask = "create type S as enum ('a'); create table A (n int); create table B (s S)\n--- changed 0\n--- after\n+ table A\n"
        self.assertEqual(outcome(START + ask + "+ table B (s enum('a'))\n"), "")
        self.fails(ask + "+ table B\n", "doesn't give the fields of B")
        start = START.replace("create table Shop", "create type Kind as enum ('a');\ncreate table Shop", 1)
        self.assertIn("doesn't give the fields of A", outcome(start + "create table A (k references Kind)\n--- changed 0\n--- after\n+ table A\n"))
        ask = "create table A (n int); create table B (s int); alter table B rename to C; create table B (s text)\n--- changed 0\n--- after\n+ table A\n+ table C (s int)\n"
        for line in ("+ table B (s text)\n", "+ table B\n"):
            self.assertEqual(outcome(START + ask + line), "")
        ask = "create table A (n int); drop table A; create table A (s text); insert into A set s = 'x'\n--- changed 1\n--- after\n+ table A\n"
        self.assertEqual(outcome(START + ask + '+ A {"s": "x"}\n'), "")
        self.fails(ask + '+ A {"n": 1}\n', "a field it doesn't have")

    def test_a_rule_and_its_field_can_go_before_a_new_table(self):
        """--- after doesn't list the rules, so nothing can be read into them. What can block a delete comes from the changes."""
        start = START.replace("c int,", "c int{},").replace("--- ask\n", "--- ask\nalter table Item drop {}, drop column c with data\n--- changed 0\n--- after\n~ table Item (n int, at references Shop | Item optional)\n--- ask\n")
        new = "create table New (n int, up references Shop)\n--- changed 0\n--- after\n+ table New\n"
        for rule, drop in ((" unique", "unique (c)"), (" check (c > 0)", "check (c > 0)")):
            for more, said in (("", ""), ("--- ask\ndelete from Shop where true\n--- refuse delete_blocked\nblocked by Item.at 1\n", ""),
                               ("--- ask\ndelete from Shop where true\n--- refuse delete_blocked\nblocked by New.n 1\n", "no such reference")):
                with self.subTest(rule, more=more):
                    found = outcome(start.format(rule, drop) + new + more)
                    self.assertIn(said, found) if said else self.assertEqual(found, "")

    def test_a_read_between_two_lists_keeps_them_apart(self):
        """The reader follows the changes to see what can block the delete. A field can change type once in each list."""
        change = "alter table Shop alter column n type decimal(1); {} alter table Shop alter column n type int; delete from Shop where true\n--- refuse "
        self.assertEqual(outcome(START + change.format("select n from Shop;") + "delete_blocked\nblocked by Item.at 1\n"), "")
        self.fails(change.format("select n from Shop;") + "delete_blocked\nblocked by Item.at 2\n", "should be Item.at 2")
        self.fails(change.format("") + "delete_blocked\nblocked by Item.at 1\n", "give it the type")
        self.assertEqual(outcome(START + change.format("") + "converted_twice\n"), "")

    def test_a_new_table_can_block_a_delete(self):
        """The reader follows the changes from one ask to the next, so it knows that New has a reference."""
        made = "create table New (up references Shop); insert into New set up = one(Shop)\n--- changed 1\n--- after\n+ table New\n+ New {\"up\": \"@p\"}\n"
        self.assertEqual(outcome(START + made + "--- ask\ndelete from Shop where true\n--- refuse delete_blocked\nblocked by Item.at 1\nblocked by New.up 1\n"), "")

    def test_a_link_that_stops_going_both_ways(self):
        """Over HTTP nobody can say which end of a two-way link was saved first, so whoever asks there takes both. After this change its ends
        can be read by themselves. So the runner has to know, and the other way round as well."""
        schema = "create table P (n int);\ncreate table L (a references P, b references P, between a and b);\ncreate table M (a references P, b references P)"
        text = f"=== One\nwhy: By hand.\n--- schema\n{schema}\n--- ask\nalter table L drop between a and b;\nalter table M add between a and b;\nalter table M rename column a to c\n--- changed 0\n--- after\n~ table M (c references P, b references P)\n"
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "questions").mkdir()
            (Path(folder) / "questions" / "one.txt").write_text(text)
            (question,), problems = Reader(folder).read_all()
        self.assertEqual(problems, [])
        expected = run.Expected(question.data)
        self.assertEqual([(expected.schema.tables[name].ends or SimpleNamespace(both_ways=False)).both_ways for name in "LM"], [True, False])
        expected.follow(question.steps[0], {"P": [], "L": [], "M": []})
        self.assertIsNone(expected.schema.tables["L"].ends)
        ends = expected.schema.tables["M"].ends
        self.assertEqual((ends.a, ends.b, ends.both_ways), ("c", "b", True))

    def test_a_table_can_have_the_name_an_enum_type_had(self):
        start = START.replace("create table Shop", "create type Kind as enum ('a');\ncreate table Shop", 1)
        drop, after_it = "drop type Kind", "\n--- changed 0\n--- after\n"
        tables = ";\ncreate table Kind (n int);\ncreate table Bag (k references Kind optional)"
        for text in (f"{drop}{tables}{after_it}+ table Kind\n+ table Bag\n", f"{drop}{after_it}--- ask\n{tables[2:]}{after_it}+ table Kind\n+ table Bag\n"):
            self.assertEqual(outcome(start + text), "")

    def test_lines_that_make_no_sense(self):
        for line in ("~ table Item", "- table Item to Other", "- table Item (n int)", "+ table New to Other", "~ table Item ()", "~ table Item (n int, n int)",
                     "~ table Item (n int unique)", "~ table Item (n int, check (n > 1))", "~ table Item (n int default 5)", "~ table Item (s Status)"):
            self.assertRaises(BadQuestion, after.read_line, line)
        self.assertIsNone(after.read_line('~ x {"c": 1}'))
        self.assertIsNone(after.read_line("- table"))

    def test_misfits(self):
        ask = "alter table Item alter column at drop optional\n--- refuse does_not_fit\n"
        self.assertEqual(outcome(START + ask + "misfits Item 1 @y"), "")
        self.fails(ask + "misfits Item 1 @x", "don't fit should be")
        self.fails(ask + "misfits Shop 1 @y", "don't fit should be")
        self.fails(ask + "misfits Item 2 @x @y", "don't fit should be")
        self.fails(ask + "misfits Item 2 @y", "needs its first 2 rows")
        self.fails(ask + "misfits Item 0", "needs its first 0 rows")
        self.fails(ask + "misfits Item 1 @y+@x", "don't fit should be")
        self.fails(ask + "misfits Item 1 @nope", "no row with the label")
        self.fails(ask + "misfits 1 @y", "use mentions, blocked by or misfits")
        self.fails(ask + "misfits none", "No row is to blame")
        for lines in ("misfits none\nmisfits Item 1 @y", "misfits Item 1 @y\nmisfits none"):
            self.fails(ask + lines, "use mentions, blocked by or misfits")
        default = START.replace("n int, c int", "n int, c decimal(1) default 0.5").replace(", 5, ", ', "5.0", ').replace(", 6, ", ', "6.0", ') + "alter table Item alter column c type int\n--- refuse does_not_fit\nmisfits none"
        self.assertEqual(outcome(default), "")
        found = {"table": "Item", "count": 1, "first": [START]}
        self.assertIn("No row is to blame", outcome(default, Reference(lambda m, r: {"error": {**r["error"], "misfits": found}} if "error" in r else r)))
        self.fails(ask + "misfits Item 1 @y", "they are null", Reference(lambda m, r: {"error": {"code": "does_not_fit"}} if "error" in r else r))

    def test_no_refusal_can_blame_a_row_that_its_question_does_not_name(self):
        """An insert that breaks a new rule isn't about the rows that are saved, and the clash of two rows can wait until the request ends. A
        program that looks too early would name those rows."""
        questions, _ = Reader(run.HERE).read_all()
        steps = [step for q in questions if q.file == "17-structure.txt" for step in q.steps if step.code and not step.misfits]
        self.assertGreater(len(steps), 300)
        for step in steps:
            error = {"code": step.code, "message": " ".join(step.mentions), "blockers": step.blockers}
            run.check_reply(step, {"error": error}, None, Codes())
            with self.subTest(step.ask), self.assertRaisesRegex(run.Wrong, "No row is to blame"):
                run.check_reply(step, {"error": {**error, "misfits": {"table": "Item", "count": 1, "first": ["019b"]}}}, None, Codes())


class Meddling(unittest.TestCase):
    """The honest answer to each new question, with one thing changed at random."""
    def setUp(self):
        questions, _ = Reader(run.HERE).read_all()
        self.questions = [q for q in questions if q.file == "17-structure.txt"]
        self.rng = random.Random(1)

    def meddled(self, q, at, meddle):
        """Asks one question of a program that changes its reply number `at`. Gives the outcome, and the change if it matters."""
        count, changed = 0, None

        def change(message, reply):
            nonlocal count, changed
            count += 1
            if count != at:
                return reply
            said = meddle(reply)
            if json.dumps(harmless(said)) != json.dumps(harmless(reply)):
                changed = json.dumps(reply)[:300], json.dumps(said)[:300]
            return said
        (_, found, _), = run.ask_all([q], Reference(change))
        return found, changed

    def test_the_runner_notices(self):
        noticed = 0
        for _ in range(1500):
            q = self.rng.choice(self.questions)
            found, changed = self.meddled(q, self.rng.randint(1, 1 + 2 * len(q.steps)), lambda reply: meddle(reply, self.rng))
            if changed:
                self.assertEqual(found, "failed", (q.title, *changed))
                noticed += 1
        self.assertGreater(noticed, 1000)

    def test_one_value_in_a_dump_is_enough(self):
        """Only the dump after a structure change, and only a value inside a row."""
        noticed = 0

        def one_value(reply):
            values = [at for at in places(reply) if len(at) == 5 or len(at) == 4 and at[3] != "id"]
            if values:
                *way, last = self.rng.choice(values)
                box = reply = json.loads(json.dumps(reply))
                for step in way:
                    box = box[step]
                old = box[last]
                box[last] = self.rng.choice([v for v in (None, 0, 1, "x", "1.0", 2.5, True) if v != old or isinstance(v, bool) != isinstance(old, bool)])     # 0 and 0.0 are one float
            return reply
        changes = [(q, n) for q in self.questions for n, step in enumerate(q.steps, 1) if step.after is not None]
        for _ in range(1000):
            q, n = self.rng.choice(changes)
            found, changed = self.meddled(q, 1 + 2 * n, one_value)
            if changed:
                self.assertEqual(found, "failed", (q.title, *changed))
                noticed += 1
        self.assertGreater(noticed, 700)


if __name__ == "__main__":
    unittest.main()
