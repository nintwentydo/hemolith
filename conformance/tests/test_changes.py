"""The generator of structure changes: that it notices mistakes, says what it didn't compare, and doesn't make up any."""
import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from conformance import changes, generate, mutants, structure_mutants
from conformance.changes import Checks, Different, Tally, as_question, cuts
from conformance.changes_case import NEXT, Asked, Case, Made, Outcome, ask, opened, said
from conformance.changes_make import KINDS, NEVER_WORKS, Maker
from conformance.changes_sql import WORDS, Refusal, Side, Waits
from conformance.databases import Postgres
from conformance.reader import Reader
from conformance.reference import text as t
from conformance.reference.errors import Refused
from conformance.shape import Shape, write
from conformance.to_sql import Skip

HERE = Path(__file__).resolve().parent


def bare(tree):
    """A tree without its positions, so the same words in two places are equal."""
    if dataclasses.is_dataclass(tree):
        return (type(tree).__name__, *(bare(getattr(tree, f.name)) for f in dataclasses.fields(tree) if f.name != "end" and not f.name.endswith("at")))
    # Choices and details are pairs of a word and where it is.
    return tuple(map(bare, tree)) if isinstance(tree, tuple) else 0 if type(tree) is int else tree


SCHEMA = "create table Item (n int, size decimal(2) optional); create table Trip (a references Item, b references Item, unique (a, b), from a to b)"
ROWS = {
    "Item": [{"id": generate.row_id(1), "n": 1, "size": "1.50"}, {"id": generate.row_id(2), "n": 1, "size": None}],
    "Trip": [{"id": generate.row_id(3), "a": generate.row_id(1), "b": generate.row_id(2)},
             {"id": generate.row_id(4), "a": generate.row_id(2), "b": generate.row_id(1)}],
}


def case(*requests, params=None, schema=SCHEMA, rows=ROWS):
    trees = [tree for request in requests for tree in (NEXT, *t.parse(request))][1:]
    return Case(tuple(t.parse(schema)), rows, tuple(trees), params or {})


def run(*args):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = changes.main(list(args))
    return code, output.getvalue()


class Making(unittest.TestCase):
    def test_the_same_seed_gives_the_same_cases(self):
        def cases(seed):
            maker = Maker(seed)
            return [(c.schema, json.dumps(c.rows), c.text, json.dumps(c.params)) for c in (maker.case() for _ in range(15))]
        self.assertEqual(cases(7), cases(7))
        self.assertNotEqual(cases(7), cases(8))

    def test_every_kind_has_something_that_makes_it(self):
        for kind in KINDS:
            with self.subTest(kind):
                self.assertTrue(hasattr(Maker, "make_" + kind.replace(" ", "_")))
        self.assertLess(NEVER_WORKS, set(KINDS))

    def test_some_clashes_are_put_right_after_a_new_type(self):
        """The new type only looks for clashes if it writes the rows again. So some of these have to work, and some can't."""
        maker, found = Maker(4), Counter()
        for _ in range(150):
            maker.case()
            request, _, culprit, code = maker.clash_on_the_way() or ((), (), None, None)
            if request:
                self.assertIsInstance(request[-1], (t.Update, t.Delete))
                self.assertTrue(any(isinstance(x, (t.Insert, t.Update)) for x in request[:-1]))
                found[code, " to " in (culprit or "")] += 1
        self.assertGreater(found[None, False], 10)
        self.assertGreater(found["unique_clash", True], 5)

    def test_some_new_types_come_before_two_broken_checks(self):
        """The first check is about another table. It only loses its turn if the new type asks one of its own table's checks."""
        maker, first = Maker(4), Counter()
        for _ in range(300):
            maker.case()
            request, _, _, code = maker.checks_in_turn() or ((), (), None, None)
            if code == "check_failed":
                self.assertEqual((len(request), request[0].table), (3, request[2].table))
                first[ask(maker.db, request, maker.params).misfits["table"] == request[0].table] += 1
        self.assertTrue(first[True] and first[False], first)

    def test_some_lists_leave_nothing_for_a_while(self):
        maker, found = Maker(4), Counter()
        for _ in range(150):
            maker.case()
            for _ in range(4):
                _, kinds, _, code = maker.nothing_left() or ((), ("",), None, None)
                found[kinds[-1], code] += 1
        for last in ("add column", "drop table", "drop type", "add value", "alter type add value"):
            self.assertTrue(found[last, None], last)
        for last in ("drop column", "alter type drop value", "drop value"):
            self.assertTrue(found[last, "bad_rule"], last)
        # A field with no choices left can go, so a list can end well with `drop column`.
        self.assertFalse(found["drop value", None] or found["alter type drop value", None])

    def test_a_seed_always_makes_the_same_cases(self):
        """Python mixes up the order of a set of names each time it starts."""
        code = "from conformance.changes_make import Maker; m = Maker(1); print([m.case().text for _ in range(150)])"
        made = [subprocess.Popen([sys.executable, "-c", code], cwd=HERE.parents[1], env={**os.environ, "PYTHONHASHSEED": seed}, stdout=subprocess.PIPE)
                for seed in "12"]
        one, two = (run.communicate()[0] for run in made)
        self.assertTrue(one == two and len(one) > 1000)

    def test_what_it_makes_reads_back_the_same(self):
        maker = Maker(3)
        for _ in range(25):
            made = maker.case()
            for request in made.requests:
                # The parser makes one long `or` out of an `or` in an `or`, and so does `joined`.
                self.assertEqual(bare(generate.joined(tuple(t.parse(said(request))))), bare(generate.joined(tuple(request))), said(request))

    def test_every_structure_change_in_the_questions_reads_back_the_same(self):
        questions, _ = Reader(HERE.parent).read_all()
        count = 0
        for text in {step.ask for q in questions if q.file == "17-structure.txt" for step in q.steps}:
            try:
                trees = t.parse(text)
            except Refused:
                continue
            count += len(trees)
            self.assertEqual([bare(x) for x in t.parse(";".join(map(write, trees)))], [bare(x) for x in trees], text)
        self.assertGreater(count, 300)


class Comparing(unittest.TestCase):
    """Each of these has something wrong with it on purpose, and the first of each lot has nothing."""

    def differs(self, checks, made):
        try:
            checks.check(made)
        except Different as error:
            return str(error)
        return ""

    def test_the_reference_agrees_with_itself(self):
        code, out = run("--count", "40", "--quiet", "--seed", "5")
        self.assertEqual((code, out), (0, ""))

    def test_a_program_with_a_mistake_is_noticed(self):
        """The program is the reference with one planted mistake. The requests are ones that mistake changes."""
        for name, *requests in [
                ("nothing is wrong", "alter table Item alter column size type int", "alter table Item add unique (n)", "alter table Trip drop from a to b, add between a and b"),
                ("a decimal is rounded to fewer places", "alter table Item alter column size type decimal(1)", "alter table Item alter column size type decimal(0)"),
                ("a new pair is checked in one order only", "alter table Trip drop from a to b, add between a and b"),
                ("a refusal counts only the rows it lists", "alter table Item add check (n > 1)"),
                ("a clash lists the later row first", "alter table Item add unique (n)"),
                ("a field goes without a word", "alter table Item drop column n"),
                ("a refused list keeps its structure and not its rows", "alter table Item add column c int default 3, add unique (n)", "select n from Item"),
                ("a new table name doesn't reach the rows that point at it", "alter table Item rename to Thing"),
                ("other problems come before losing data", "alter table Item add unique (n), drop column size")]:
            mistake = next((m for m in structure_mutants.MISTAKES if m[0] == name), None)
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                command = mutants.plant(folder, *mistake[1:]) if mistake else f"{sys.executable} {HERE.parent / 'reference' / 'serve.py'}"
                checks = Checks(command)
                self.addCleanup(checks.close)
                if name == "a refusal counts only the rows it lists":
                    many = {**ROWS, "Item": [{"id": generate.row_id(i), "n": 0, "size": None} for i in range(1, 13)]}
                    made = case(*requests, rows=many)
                else:
                    made = case(*requests)
                self.assertEqual(bool(self.differs(checks, made)), bool(mistake), self.differs(checks, made))

    def test_a_reference_with_a_mistake_is_noticed_without_a_program(self):
        """Three comparisons need nothing else to compare with. Each one gets an answer that's been changed."""
        changed = [("alter table Item add unique (n)", "misfits", {"table": "Item", "count": 1, "pairs": []}), ("alter table Item add check (n > 0)", "code", "check_failed"),
                   ("alter table Item add check (n > 0)", "facts", None)]
        for name in ("stored_another_way", "made_in_one_go", "one_at_a_time"):
            for text, part, wrong in changed:
                made, checks = case("alter table Item alter column n set default 4", text + ", alter column n drop default"), Checks()
                asked = checks.play(made)
                getattr(checks, name)(made, asked)
                if part == "facts":
                    wrong = {**asked[1].facts, "types": {"New": ("a",)}}
                setattr(asked[1], part, wrong)
                with self.subTest(name, part=part):
                    # The first can't tell which of two rules was made first, and the last says nothing about a refused list.
                    if part == "misfits" and name != "stored_another_way":
                        continue
                    self.assertRaises(Different, getattr(checks, name), made, asked)

    def test_the_reason_for_a_refused_list_has_to_be_the_same(self):
        """A row change can be refused for the first of two reasons, and so can the words. A list's rows only have one."""
        misfits = {"table": "Item", "count": 1, "first": [generate.row_id(1)]}
        for ours, theirs, ends_in_change, fine in [
                ("unique_clash", "unique_clash", True, True), ("unique_clash", "check_failed", True, False), ("unique_clash", "check_failed", False, True),
                ("unknown_field", "bad_rule", True, True), ("unknown_field", "check_failed", True, False), ("loses_data", "not_empty", True, False)]:
            with self.subTest(ours, theirs=theirs, ends_in_change=ends_in_change):
                got = {"error": {"code": theirs, "message": "", "misfits": misfits}}
                asked = Asked(ours, misfits=misfits)
                if fine:
                    self.assertEqual(Checks().compare_reply(asked, got, ends_in_change).other, () if ours == theirs else (ours, theirs))
                else:
                    self.assertRaises(Different, Checks().compare_reply, asked, got, ends_in_change)

    def test_the_rows_in_a_refusal_have_to_be_the_same(self):
        asked = Asked("check_failed", misfits={"table": "Item", "count": 1, "first": [generate.row_id(1)]})
        for wrong in (None, {**asked.misfits, "count": 2}, {**asked.misfits, "first": []}, {**asked.misfits, "pairs": []}):
            got = {"error": {"code": "check_failed", "message": "", **({"misfits": wrong} if wrong else {})}}
            self.assertRaises(Different, Checks().compare_reply, asked, got, True)

    def test_a_part_that_is_not_built_is_counted_and_the_case_ends_there(self):
        checks = Checks()
        checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: {"error": {"code": "not_built", "message": ""}}, close=lambda: None)
        made = case("alter table Item add unique (size)", "select n from Item")
        self.assertEqual([o.skipped for o in checks.compare_program(made, checks.play(made))], ["the program hasn't built it", "an earlier request was skipped"])

    def test_unsupported_only_counts_as_not_built_if_you_say_so(self):
        got = {"error": {"code": "unsupported", "message": ""}}
        for ours in (None, "unknown_table"):
            self.assertIn("--allow-unsupported", Checks(allow_unsupported=True).compare_reply(Asked(ours), got, False).skipped)
        self.assertRaises(Different, Checks().compare_reply, Asked(None), got, False)
        self.assertEqual(Checks(allow_unsupported=True).compare_reply(Asked("unsupported"), got, False), Outcome())
        code, out = run("--count", "1", "--allow-unsupported")
        self.assertEqual(code, 0, out)

    def test_mutants_gives_these_mistakes_to_this_generator(self):
        """With no questions at all, only the generator can notice."""
        options = SimpleNamespace(timeout=10, with_generator=True, against="sqlite", count=200)
        mistake = next(m for m in structure_mutants.MISTAKES if m[0] == "a default doesn't reach the rows that are there")
        broken, caught = mutants.try_mistake(mistake, [], options)
        self.assertIsNone(broken)
        self.assertRegex(caught[0], "^changes.py: Request")


class WithPostgres(unittest.TestCase):
    """What the Postgres side sends. Nothing here needs Docker."""

    def side(self, replies=None):
        sent = []

        def send(sql):
            sent.append(sql)
            return next((rows for start, rows in (replies or {}).items() if sql.startswith(start)), None)
        engine = Postgres.__new__(Postgres)     # Only its two helpers for writing values are used.
        engine.send = send
        return Side(SimpleNamespace(engine=engine)), sent

    def test_text_for_a_json_field_is_json_already(self):
        """Putting it in quotes would make any text fit, and then Postgres would take an insert that has to be refused."""
        side, sent = self.side()
        table = Shape.of(t.parse("create table Shop (extra json)")).tables["Shop"]
        for value, there in [("text", "values ('text')"), ({"a": 1}, """values ('{"a": 1}')""")]:
            side.try_insert(table, t.parse("insert into Shop set extra = $p")[0], {"p": value})
            self.assertIn(there, sent[-2])

    def test_a_whole_number_past_int_is_only_skipped_where_postgres_takes_it(self):
        side, sent = self.side()
        table = Shape.of(t.parse("create table Shop (price decimal(2), rate float, n int)")).tables["Shop"]
        for sets, skipped in [("price = 9223372036854775808", True), ("rate = -9223372036854775809", True), ("price = 9223372036854775807", False),
                              ("price = -9223372036854775808", False), ("price = 9223372036854775808.5", False), ("n = 9223372036854775808", False)]:
            tree = t.parse(f"insert into Shop set {sets}")[0]
            with self.subTest(sets):
                sent.clear()
                if skipped:
                    self.assertRaisesRegex(Skip, "too big for an int", side.try_insert, table, tree, {})
                else:
                    side.try_insert(table, tree, {})
                self.assertEqual(bool(sent), not skipped)

    def test_a_missing_row_behind_several_tables_is_skipped(self):
        side, sent = self.side()
        table = Shape.of(t.parse("create table Shop (n int, up references Shop | Item)")).tables["Shop"]
        with self.assertRaisesRegex(Skip, "no reference to several tables"):
            side.try_insert(table, t.parse("insert into Shop set up = $p")[0], {"p": {"table": "Item", "id": generate.row_id(1)}})
        self.assertEqual(sent, [])

    def test_a_delete_that_reaches_a_link_to_several_tables_is_skipped(self):
        """There's no foreign key for one, so nothing in Postgres blocks the delete. It might only be reached by a cascade."""
        schema = "create table Item (n int); create table Person (item references Item on delete {}, up references Item | Person optional)"
        first, second, item, other = map(generate.row_id, range(1, 5))
        rows = {"Item": [{"id": item, "n": 1}, {"id": other, "n": 2}],
                "Person": [{"id": first, "item": item, "up": None}, {"id": second, "item": other, "up": {"table": "Person", "id": first}}]}
        for schema in (schema.format("cascade"), schema.format("cascade").replace("Item | Person", "Box | Person") + "; create table Box (n int)"):
            side, _ = self.side()
            shape = Shape.of(t.parse(schema))
            side.db = opened(shape, rows)
            request = tuple(t.parse("delete from Item where n = 1"))
            asked = side.so_far(request, {})
            self.assertEqual(asked.code, "delete_blocked")
            with self.assertRaisesRegex(Skip, "no reference to several tables"):
                side.row_statement(shape, request, request[0], asked, {})

    def test_a_request_runs_again_without_unique_rules_if_one_has_to_wait(self):
        """Postgres won't change a table while it still has to look at one of its rules. Without them, it gets them at the end."""
        side, sent = self.side()
        shape, tries = Shape.of(t.parse("create table Shop (n int unique, s text)")), []

        def request(*_):
            tries.append(side.late)
            side.add_rules(shape, shape.tables["Shop"])
            tries.append(any("add unique" in sql for sql in sent))
            sent.clear()
            if not side.late:
                raise Waits
            side.settle(shape)
            return any("add unique" in sql for sql in sent)
        side.request = request
        self.assertTrue(side.either_way())
        self.assertEqual((tries, side.late), ([False, True, True, False], False))

    def test_a_clash_halfway_is_not_skipped(self):
        """The reference refuses a request that stops at a clash. Without its unique rules, it can still say what the rows are."""
        side, _ = self.side()
        shape = Shape.of(t.parse("create table Shop (n int unique, m int)"))
        side.db = opened(shape, {"Shop": [{"id": generate.row_id(i), "n": i, "m": i} for i in (1, 2)]})
        request = tuple(t.parse("update Shop set n = 1 where m = 2; alter table Shop alter column m type decimal(1); update Shop set n = 3 where m = 2"))
        halfway, whole = (side.so_far(side.start_of(shape, request, end, {}), {}) for end in (1, 3))
        self.assertEqual((halfway.code, [row["n"] for row in halfway.dump["Shop"]]), (None, [1, 1]))
        self.assertEqual((whole.code, [row["n"] for row in whole.dump["Shop"]]), (None, [1, 3]))
        self.assertEqual(side.start_of(shape, request, 3, {}), request)

    def test_statements_sent_together_are_one_query(self):
        """So a failure in the middle isn't lost behind the ones after it."""
        side, sent = self.side()
        with side.together():
            side.do("one")
            side.do("two")
            self.assertEqual(sent, [])
        side.do("three")
        self.assertEqual(sent, ["one \\;\ntwo", "three"])
        with self.assertRaises(ZeroDivisionError), side.together():
            side.do("four")
            1 / 0
        self.assertEqual((sent[2:], side.waiting), ([], None))

    def test_postgres_is_asked_for_rows_before_they_go(self):
        """It drops a field with values in it, and nobody has to say so."""
        shape = Shape.of(t.parse(SCHEMA))
        for text, count, lost in [("alter table Item drop column size", "2", True), ("alter table Item drop column size", "0", False),
                                  ("alter table Item drop column size with data", "2", False)]:
            side, _ = self.side({"select count(*)": [[count]]})
            change = t.parse(text)
            steps = [shape, shape.after(change[0])]
            with self.subTest(text, count=count):
                if lost:
                    self.assertRaises(Refusal, side.losing, steps, change)
                else:
                    side.losing(steps, change)

    def test_the_words_of_a_refusal_are_not_asked(self):
        side, sent = self.side()
        self.assertEqual(side.request(None, {}, (), Asked("unknown_field"), {}).skipped, WORDS)
        self.assertEqual(sent, [])


class Shrinking(unittest.TestCase):
    def test_a_case_is_cut_down_to_what_matters(self):
        with tempfile.TemporaryDirectory() as folder:
            command = mutants.plant(folder, *next(m for m in structure_mutants.MISTAKES if m[0] == "a new unique rule isn't asked")[1:])
            code, out = run("--count", "400", "--stop-after", "1", "--against", command)
        self.assertEqual(code, 1, out)
        found = out[:out.index(" requests: ")]
        self.assertRegex(found, r"^=== Found by changes.py with seed 1, in case \d+\n# Request \d+: The r")
        self.assertEqual(found.count("--- ask"), 1, found)
        self.assertRegex(found, r"--- refuse unique_clash\nmisfits \w+ 1 @\w+\+\S+\n")
        self.assertTrue(out.endswith("\n1 differed\n"), out[-200:])

    def test_nothing_empty_is_left_behind(self):
        made = case("alter table Item add unique (n)", "create type Stage as enum ('a')", f"insert into Item set id = '{generate.row_id(9)}', n = 1")
        for smaller in cuts(made):
            self.assertTrue(smaller.requests)
            t.parse(smaller.text.replace("\n\n", ";"))
            # Without its ID, two programs would each make another one.
            self.assertNotIn("insert into Item set n", smaller.text)
            self.assertNotRegex(smaller.text, "insert into Item *(;|$)")

    def test_a_case_becomes_a_question_with_no_reason(self):
        text = as_question(case("alter table Item alter column size type int", "alter table Item add column c int default 2"), "It differs.", 1, 2)
        self.assertIn("\nwhy:\n", text)
        self.assertIn("--- refuse does_not_fit\nmisfits Item 1 @i1\n", text)
        self.assertIn('# Item {"id": "@i2", "n": 1, "size": null, "c": 2}', text)


class Counting(unittest.TestCase):
    def full(self):
        """A tally with every kind in it that a run should have."""
        tally = Tally()
        for kind, looks in KINDS.items():
            tally.worked[kind], tally.words[kind], tally.rows[kind] = int(kind not in NEVER_WORKS), 1, int(looks)
        return tally

    def test_each_kind_has_to_work_and_be_refused(self):
        self.assertEqual(self.full().missing(), [])
        for part, kind, said in [("worked", "add unique", "add unique never worked"), ("rows", "add unique", "add unique was never refused because of the rows"),
                                 ("words", "add named by", "add named by was never refused")]:
            tally = self.full()
            getattr(tally, part)[kind] = 0
            self.assertEqual(tally.missing(), [said])

    def test_a_skipped_request_does_not_count_as_checked(self):
        tally, made = Tally(), SimpleNamespace(made=(Made(("add unique", "add check"), None, None), Made(("drop table",), "drop table", "loses_data")))
        asked = [Asked(None), Asked("loses_data")]
        tally.add(made, asked, [Outcome("it's a test"), Outcome()], 1)
        self.assertEqual((tally.worked.total(), tally.rows), (0, Counter({"drop table": 1})))
        self.assertIn("  2 because it's a test: add unique 1, add check 1\n", tally.show())
        tally.add(made, asked, [Outcome(absent={1: "nothing is like it"}), Outcome()], 2)
        self.assertEqual((tally.worked, tally.skipped["add check", "nothing is like it"]), (Counter({"add unique": 1}), 1))

    def test_too_little_coverage_fails_a_full_run(self):
        code, out = run("--count", "2")
        self.assertEqual(code, 0, out)
        self.assertIn(f"With fewer than {changes.ENOUGH} cases", out)
        with mock.patch.object(changes, "ENOUGH", 2):
            code, out = run("--count", "2")
        self.assertEqual(code, 1)
        self.assertIn("This proves too little, because:\n", out)

    def test_one_case_of_a_seed(self):
        with mock.patch.object(Checks, "check", autospec=True, side_effect=Different("It differs.")) as check:
            code, out = run("--count", "9", "--case", "4", "--quiet")
        self.assertEqual((code, out, check.call_count), (1, "Found: It differs.\n", 1))
        self.assertEqual(run("--against", "sqlite"), (1, "SQLite can't change most of a table's structure, so use --against postgres.\n"))

    def test_no_docker_is_not_a_pass(self):
        with mock.patch.dict(os.environ, {"PATH": "/nowhere"}):
            code, out = run("--count", "1", "--against", "postgres")
        self.assertEqual(code, 1)
        self.assertIn("Can't start.", out)


if __name__ == "__main__":
    unittest.main()
