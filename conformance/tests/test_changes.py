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
from conformance.changes_sql import ALIKE, COPIED, NEVER_THERE, NOTHING_THERE, SAYS, SEVERAL_TABLES, WORDS, Notes, Refusal, Side, Waits, refusal
from conformance.databases import Postgres, SqlError
from conformance.reader import Codes, Reader
from conformance.reference import text as t
from conformance.reference.errors import Refused, place
from conformance.shape import Shape, atoms, write
from conformance.to_sql import Skip

HERE = Path(__file__).resolve().parent
HEMOLITH = Codes.read(HERE.parents[1] / "hemolith/conform/codes.json")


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

    def test_some_pairs_have_a_unique_rule_at_the_end(self):
        """That's all Postgres can show of a link that goes both ways, so without one nobody could compare the change with it."""
        maker, found = Maker(6, simple=True), 0
        for _ in range(250):
            made = maker.case().made
            found += any("add between" in one.kinds and not one.culprit for one in made) and any(
                x.ends and x.ends[2] and any({*x.ends[:2]} <= {*names} for names in x.uniques) for x in maker.model.values())
        self.assertGreater(found, 2)

    def test_some_lists_leave_nothing_for_a_while(self):
        maker, found = Maker(12), Counter()     # `add value` only works a few times in a run, and not at all with some seeds.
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

    def test_it_only_replaces_what_it_means_to(self):
        """A method here takes the place of one with the same name in `generate.py`. When both had an `about`, sort keys came out as nothing."""
        self.assertEqual({n for n in vars(Maker) if n in vars(generate.Maker) and not n.startswith("__")}, {"change"})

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

    def test_a_default_past_int_can_be_written_again(self):
        """9223372036854775808 can't be read without its point, and int ends just below it."""
        for default in ("9223372036854775808.0", "-9223372036854775809.0", "9223372036854775807.0", "-9223372036854775808.0", "5.0", "5.5"):
            for change in ("type decimal(1)", "type decimal(2)", "set optional") + (("type decimal(0)",) if default.endswith(".0") else ()):
                made = case(f"alter table Item alter column n {change}", f"insert into Item set id = '{generate.row_id(9)}', m = 1", schema=f"create table Item (n decimal(1) default {default}, m int)", rows={})
                with self.subTest(default, change=change):
                    asked, _ = Checks().check(made)
                    self.assertEqual([one.code for one in asked], [None, None])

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

    def told(self, made, code, where=None, codes=None, **more):
        """What comes of a program that refuses the only request of a case with this code. `where` is what it points at, as words in the
        request. Gives the difference, or the Outcome if there's none."""
        text, error = said(made.requests[0]), {"code": code, "message": "", **more}
        if where:
            self.assertEqual(text.count(where), 1, (where, text))
            error["line"], error["column"] = place(text, text.index(where))
        checks = Checks(codes=codes or HEMOLITH)
        checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: {"error": error}, dump=lambda: asked[0].dump, close=lambda: None)
        asked = checks.play(made)
        self.assertIsNotNone(asked[0].code, text)
        try:
            return checks.compare_program(made, asked)[0]
        except Different as error:
            return str(error)

    def test_a_row_and_a_change_are_never_refused_for_the_same_reason(self):
        """The first statement works, and the insert clashes. A program that never got past the first one has another reason. Its code can
        say so, or the place, or the saved rows it blames."""
        rows = {"table": "Item", "count": 1, "first": [generate.row_id(1)]}
        for start in ("default date '2020-01-01'", "default 7"):
            made = case(f"alter table Item add column c {'date' if 'date' in start else 'int'} {start}; insert into Item set n = 1", schema="create table Item (n int unique)",
                        rows={"Item": [{"id": generate.row_id(1), "n": 1}]})
            for code, where, misfits, fine in [
                    ("unique_clash", None, None, True), ("unique_clash", "insert into", None, True), ("unique_clash", "alter table", None, False), ("unique_clash", "add column", None, False),
                    ("unique_clash", None, rows, False), ("bad_date", "default", None, False), ("bad_date", None, None, False), ("bad_date", "insert into", None, False),
                    ("number_out_of_range", None, None, False), ("number_out_of_range", None, rows, False), ("number_out_of_range", "add column", rows, False),
                    ("check_failed", None, None, False), ("check_failed", None, rows, False), ("divide_by_zero", None, rows, False), ("missing_row", None, None, False),
                    ("needs_value", None, None, False), ("needs_value", "insert into", None, False), ("not_empty", None, None, False), ("loses_data", "add column", None, False),
                    ("does_not_fit", None, None, False), ("bad_default", "default", None, False), ("unknown_type", "insert into", None, False)]:
                with self.subTest(code, start=start, where=where, misfits=bool(misfits)):
                    found = self.told(made, code, where, **({"misfits": misfits} if misfits else {}))
                    self.assertEqual(isinstance(found, Outcome), fine, found)

    def test_a_row_can_be_refused_for_a_second_reason(self):
        """If the row really has one. What a statement breaks as it runs comes before what's looked at once the request ends."""
        schema = "create table Shop (n int unique); create table Item (n int unique, m int check (m > 0), shop references Shop, other references Shop, check (1 / m < 5))"
        shop, item = generate.row_id(1), generate.row_id(2)
        rows = {"Shop": [{"id": shop, "n": 1}], "Item": [{"id": item, "n": 1, "m": 1, "shop": shop, "other": shop}]}
        new = f"insert into Item set id = '{generate.row_id(9)}', shop = '{shop}', other = '{shop}'"
        both = f"{new.replace(shop, item, 1)}, n = 1, m = 1"      # its shop isn't there, and another row has its n
        blockers = [{"table": "Item", "field": "shop", "count": 1}, {"table": "Item", "field": "other", "count": 2}]
        for text, first, others, wrong in [
                (f"{new}, m = -1", "needs_value", ["check_failed"], ["unique_clash", "missing_row", "id_taken", "divide_by_zero"]), (f"{new}, m = 0", "needs_value", ["check_failed", "divide_by_zero"], ["unique_clash"]),
                (f"{new}, n = 1, m = -1", "check_failed", [], ["unique_clash", "needs_value"]), (both, "unique_clash", ["missing_row"], ["delete_blocked", "check_failed"]),
                (f"{both}; delete from Shop where true", "unique_clash", ["missing_row", "delete_blocked"], ["check_failed"])]:
            made = case(text, schema=schema, rows=rows)
            for code in [first, *others, *wrong]:
                with self.subTest(text, code=code):
                    found = self.told(made, code, **({"blockers": blockers} if code == "delete_blocked" else {}))
                    self.assertEqual(getattr(found, "other", found), found if code in wrong else () if code == first else (first, code))
                    self.assertEqual(isinstance(found, Outcome), code not in wrong, found)
        for wrong in {}, {"blockers": blockers[:1]}, {"blockers": [blockers[0], {**blockers[1], "count": 1}]}:
            self.assertIn("The rows in the way should be", self.told(made, "delete_blocked", **wrong))

    def test_two_values_of_a_row_can_both_be_wrong(self):
        """Either one can come first. The program has to point at that statement, and at no other."""
        made = case("update Item set size = 1 / 0, n = 9223372036854775807 + 1 where true; update Item set n = 2 where true")
        for code, where, fine in [("divide_by_zero", None, True), ("number_overflow", "update Item set size", True), ("number_overflow", "update Item set n", False), ("number_overflow", None, False),
                                  ("check_failed", "update Item set size", False)]:
            with self.subTest(code, where=where):
                self.assertEqual(isinstance(self.told(made, code, where), Outcome), fine)

    def test_the_same_change_has_to_be_refused(self):
        """Pointing at the name of the table can mean any of the changes to it."""
        kept, fits = {"misfits": {"table": "Item", "count": 1, "first": [generate.row_id(2)]}}, "alter table Item add column c int default 7, "
        for text, code, more, right, wrong in [
                (fits + "drop column n; alter table Trip add column d int", "loses_data", {}, ("drop column n", "n;", "alter table Item"), ("add column c", "alter table Trip", "add column d")),
                (fits + "drop column size, drop column n", "loses_data", {}, ("drop column size",), ("drop column n",)),
                (fits + "alter column size drop optional", "does_not_fit", kept, ("alter column size", "size drop"), ("add column",)),
                (fits + "add column d int", "not_empty", {}, ("add column d",), ("add column c",)),
                (fits + "drop column nothing, drop column size with data", "unknown_field", {}, ("drop column nothing",), ("add column", "drop column size")),
                ("alter table Item drop column size with data; drop table Item with data", "table_in_use", {}, ("drop table",), ("alter table", "drop column")),
                ("alter table Item add column c int default 7; drop table Trip", "loses_data", {}, ("drop table",), ("alter table",)),
                ("alter table Item alter column size type decimal(3); insert into Item set size = 1 / 0", "divide_by_zero", {}, ("insert", "/"), ("alter table",))]:
            made = case(text)
            for where, fine in [(None, True), *((x, True) for x in right), *((x, False) for x in wrong)]:
                with self.subTest(text, where=where):
                    found = self.told(made, code, where, **more)
                    self.assertEqual(isinstance(found, Outcome), fine, found)
                    self.assertEqual(getattr(found, "placeless", ""), code if where is None else "")

    def test_only_a_field_with_something_in_it_can_be_lost(self):
        """A program could count a missing value, or forget the starting value that an older row has."""
        schema, rows = "create table Item (n int, blank int optional, size int optional)", {"Item": [{"id": generate.row_id(1), "n": 1, "blank": None, "size": 5}]}
        made = case("alter table Item drop column blank, drop column size", schema=schema, rows=rows)
        self.assertIsInstance(self.told(made, "loses_data", "drop column size"), Outcome)
        self.assertIn("drop column blank", self.told(made, "loses_data", "drop column blank"))
        checks = Checks(codes=HEMOLITH)
        for texts, reply in [(("alter table Item drop column blank",), {"error": {"code": "loses_data", "message": "", "line": 1, "column": 18}}),
                             (("alter table Item add column c int optional default 7", "alter table Item drop column c"), {"changed": 0})]:
            made = case(*texts, schema=schema, rows=rows)
            asked = checks.play(made)
            with self.subTest(texts[-1]):
                self.assertEqual(asked[-1].code, "loses_data" if "changed" in reply else None)
                self.assertRaises(Different, checks.compare_reply, made.requests[-1], asked[-1], reply)

    def test_a_list_that_ends_badly_can_blame_any_of_its_changes(self):
        """The rule and the ends only clash together. The first list is fine, so it can't be to blame, though the reference points at its rule."""
        made = case("alter table Trip drop from a to b, drop unique (a, b), add unique (a); update Item set n = 2 where true; alter table Trip add between a and b, add column c int default 1")
        for where, fine in ("add between", True), ("add column", True), ("alter table Trip add", True), ("add unique", False), ("drop unique", False), ("update", False), (None, True):
            with self.subTest(where):
                self.assertEqual(isinstance(self.told(made, "one_end_unique", where), Outcome), fine)
        # Where the check goes wrong is a place in the check, and that's no place in the request.
        made, first = case("create table New (n int); alter table Item add check (1 / (n - 1) > 0)"), [generate.row_id(1), generate.row_id(2)]
        found = self.told(made, "divide_by_zero", "add check", misfits={"table": "Item", "count": 2, "first": first})
        self.assertIsInstance(found, Outcome, found)

    def test_a_place_has_to_be_in_the_request(self):
        made = case("alter table Nothing drop column n;\nalter table Item set inverse x")
        for line, column, fine in [(1, 1, True), (1, 34, True), (1, 35, True), (2, 1, False), (2, 99, False), (1, 99, False), (3, 1, False), (0, 1, False), (1, 0, False), ("1", 1, False), (1, None, False)]:
            with self.subTest(line=line, column=column):
                self.assertEqual(isinstance(self.told(made, "unknown_table", line=line, column=column), Outcome), fine)
        self.assertNotIsInstance(self.told(made, "unknown_table", line=1), Outcome)

    def test_a_code_means_what_goes_with_its_place(self):
        """Some of Hemolith's codes mean something else in some changes. Nothing else in the request matters, and without a place it's the
        usual one."""
        schema = "create type Status as enum ('open'); create table Item (n int, s Status, d decimal(2) default 1.25, own enum('a'))"
        for text, ours, theirs, where, fine in [
                ("alter type Status drop value 'open'", "bad_rule", "no_choices", "drop value", True), ("alter type Status drop value 'open'", "bad_rule", "no_choices", None, True),
                ("alter type Status drop value 'open'", "bad_rule", "unknown_choice", "drop value", False), ("alter type Status drop value 'open'", "bad_rule", "unknown_choice", None, False),
                ("alter type Status drop value 'shut'", "unknown_choice", "unknown_choice", "drop value", True), ("alter type Status drop value 'shut'", "unknown_choice", "no_choices", "drop value", False),
                ("alter table Item alter column s set default 'shut'", "bad_rule", "unknown_choice", "'shut'", True), ("alter table Item alter column s set default 'shut'", "bad_rule", "unknown_choice", "s set", True),
                ("alter table Item alter column s set default 'shut'", "bad_rule", "unknown_choice", None, False),
                ("alter table Item alter column d type int", "does_not_fit", "bad_default", "type int", True), ("alter table Item alter column d type int", "does_not_fit", "bad_default", None, False),
                ("alter table Item alter column d type int", "does_not_fit", "unknown_choice", "type int", False), ("alter table Item alter column d set default 'x'", "bad_rule", "bad_default", "'x'", True),
                ("alter table Item alter column n add value 'x'", "bad_field_option", "unknown_type", "add value", True), ("alter type Nothing add value 'x'", "unknown_type", "unknown_type", "Nothing", True),
                ("alter table Item alter column n add value 'x'", "bad_field_option", "one_end_unique", "add value", False),
                ("alter table Item add column day date default date 'x'", "bad_rule", "bad_date", "date 'x'", True), ("alter table Item add column day date default date 'x'", "bad_rule", "bad_date", "'x'", True),
                ("alter table Item add column day date check (day > date 'x')", "bad_value", "bad_date", "date 'x'", True), ("create table New (day date default date 'x', n int)", "bad_rule", "bad_date", "date 'x'", True),
                ("create table New (day date default '2020-01-01', x date check (x > date 'x'))", "bad_value", "bad_date", "date 'x'", True),
                ("create table New (n int, named by id)", "bad_rule", "no_fields", "create", False), ("create table New (a references Item, b references Item, unique (a), between a and b)", "bad_rule", "one_end_unique", "unique", True)]:
            made = case(text, schema=schema, rows={})
            with self.subTest(text, theirs=theirs, where=where):
                self.assertEqual(Checks().play(made)[0].code, ours)
                found = self.told(made, theirs, where)
                self.assertEqual(isinstance(found, Outcome), fine, found)

    def test_a_read_after_a_refused_list_hides_nothing(self):
        """The list is refused before the read, so a code that means many things and no rows isn't enough."""
        codes = Codes({"unknown_choice": ["unknown_choice", "does_not_fit"], "check": "check_failed"})
        made = case("alter table Item add unique (n); select n from Item")
        for code in ("unknown_choice", "check", "unique_clash"):
            with self.subTest(code):
                self.assertNotIsInstance(self.told(made, code, codes=codes), Outcome)

    def test_a_list_of_meanings_still_works(self):
        found = {"table": "Item", "count": 1, "first": [generate.row_id(2)]}
        made = case("alter table Item alter column size drop optional")
        for ours, fine in (["unknown_choice", "does_not_fit"], True), ("does_not_fit", True), (["unknown_choice", "check_failed"], False), ("check_failed", False):
            with self.subTest(ours):
                self.assertEqual(isinstance(self.told(made, "odd", codes=Codes({"odd": ours}), misfits=found), Outcome), fine)

    def test_a_smaller_case_keeps_the_same_problem(self):
        """Two problems that `compare_program` finds are apart, though the same line passes both of them on."""
        def kinds(made, *replies):
            found = set()
            for reply, rows in replies:
                checks = Checks()
                checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: reply, dump=lambda: rows, close=lambda: None)
                try:
                    checks.compare_program(made, checks.play(made))
                except Different as error:
                    found.add(generate.kind_of(error))
            return len(found)
        made = case("update Item set n = 2 where true")
        self.assertEqual(kinds(made, ({"changed": 2}, {}), ({"changed": 1}, Checks().play(made)[0].dump)), 2)
        made, columns = case("select n, size from Item"), [["n", "int"], ["size", "decimal(2)"]]
        missing, wrong, other = ({"columns": columns, "rows": rows, "changed": 0} for rows in ([[1, None]], [[1, None], [1, "2.50"]], [[1, "3.50"], [1, None]]))
        self.assertEqual((kinds(made, (missing, {}), (wrong, {})), kinds(made, (wrong, {}), (other, {}))), (2, 1))

    def test_a_check_that_makes_no_sense_can_go_again(self):
        """By itself it's refused, and in a list that drops it again nobody ever reads it. The same goes for one that a later change gives
        a field to read."""
        schema = "create table Trip (shop references Trip optional, n int); create table Note (src references Trip, dst references Trip, between src and dst inverse friends)"
        for check, code in (("friends >= bytes 'ff'", "many_rows"), ("shop", "whole_row"), ("shop = shop", "same_both_sides"), ("n = null", "use_is_null"),
                            ("nothing > 1", "unknown_field"), ("n > 'a'", "type_mismatch"), ("n + true > 1", "type_mismatch")):
            for add in f"alter table Trip add check ({check})", f"alter table Trip add column c int optional check ({check})":
                made, checks = case(f"{add}, drop check ({check})", schema=schema, rows={}), Checks()
                with self.subTest(add):
                    self.assertEqual(checks.play(case(add, schema=schema, rows={}))[0].code, code)
                    self.assertIsNone(checks.check(made)[0][0].code)
        self.assertIsNone(Checks().check(case("alter table Trip add check (m > 1), add column m int", schema=schema, rows={}))[0][0].code)

    def test_only_a_check_can_come_right_like_that(self):
        """Anything else that's wrong with the change stays wrong, whatever becomes of the check."""
        schema = "create table Item (n int, m int, s enum('a', 'b'), check (n > m), check (s = 'a')); alter table Item add constraint k check (n < 9)"
        first, rest = (tuple(t.parse(part)) for part in schema.split(";"))
        for change, fine in [("alter table Item add check (n = null)", True), ("alter table Item add constraint j check (n = null)", True), ("alter table Item add constraint k check (n = null)", False),
                             ("alter table Item add column p int optional check (p = null)", True), ("alter table Item add column n int optional check (n = null)", False),
                             ("create table New (n int check (n = null), check (m > 1))", True), ("create table Item (n int check (n = null))", False),
                             ("alter table Item drop column n", False), ("alter table Item alter column s drop value 'a'", False), ("alter table Item drop constraint j", False),
                             ("alter table Item alter column s type enum('b', 'a')", None), ("alter table Item alter column n type decimal(1)", None),
                             ("alter table Item alter column n type float", True)]:
            db = opened(Shape.of((*first, *rest)), {"Item": []})
            code = ask(db, t.parse(change), {}).code
            with self.subTest(change):
                self.assertEqual(None if code is None else changes.only_a_check(db, t.parse(change)[0], code, {}), fine, code)

    def test_a_zero_is_the_same_with_a_minus(self):
        """The reference drops the check, so the second model has to as well."""
        schema = "create table Item (size float)"
        for zero in ("0", "0.0", "0e0", "0.00E5"):
            for one, two in ((zero, f"-{zero}"), (f"-{zero}", zero)):
                for named in ("", "constraint k "):
                    made = case(f"alter table Item add {named}check (size > {one})", f"alter table Item drop {'constraint k' if named else f'check (size > {two})'}", schema=schema, rows={})
                    self.assertEqual([one.code for one in Checks().check(made)[0]], [None, None], (one, two))
        for keep, drop in (("-1.0", "1.0"), ("1.0", "-1.0")):       # The minus of any other number counts.
            self.assertIsNone(Checks().check(case(f"alter table Item add check (size > {keep}), add check (size > {drop}), drop check (size > {drop})", schema=schema, rows={}))[0][0].code)
        apart = Checks().check(case("alter table Item add check (size > 1.0)", "alter table Item drop check (size > 1.00)", "alter table Item drop check (size > -1.0)", schema=schema, rows={}))[0]
        self.assertEqual([one.code for one in apart], [None, "unknown_rule", "unknown_rule"])

    def test_the_rows_in_a_refusal_have_to_be_the_same(self):
        request = case("alter table Item add check (n > 1)").requests[0]
        asked = Asked("check_failed", misfits={"table": "Item", "count": 1, "first": [generate.row_id(1)]})
        for wrong in (None, {**asked.misfits, "count": 2}, {**asked.misfits, "count": True}, {**asked.misfits, "count": 1.0}, {**asked.misfits, "first": []}, {**asked.misfits, "pairs": []}):
            got = {"error": {"code": "check_failed", "message": "", **({"misfits": wrong} if wrong else {})}}
            self.assertRaises(Different, Checks().compare_reply, request, asked, got)

    def test_a_part_that_is_not_built_is_counted_and_the_case_ends_there(self):
        checks = Checks()
        checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: {"error": {"code": "not_built", "message": ""}}, close=lambda: None)
        made = case("alter table Item add unique (size)", "select n from Item")
        self.assertEqual([o.skipped for o in checks.compare_program(made, checks.play(made))], ["the program hasn't built it", "an earlier request was skipped"])

    def test_unsupported_only_counts_as_not_built_if_you_say_so(self):
        got, request = {"error": {"code": "unsupported", "message": ""}}, case("select n from Item").requests[0]
        for ours in (None, "unknown_table"):
            self.assertIn("--allow-unsupported", Checks(allow_unsupported=True).compare_reply(request, Asked(ours), got).skipped)
        self.assertRaises(Different, Checks().compare_reply, request, Asked(None), got)
        self.assertEqual(Checks(allow_unsupported=True).compare_reply(request, Asked("unsupported"), got), Outcome(placeless="unsupported"))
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
            found = next((rows for start, rows in (replies or {}).items() if sql.startswith(start)), None)
            if isinstance(found, SqlError):
                raise found
            return found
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

    def test_a_delete_rule_on_a_link_to_several_tables_is_skipped(self):
        """There's no foreign key to give it to, so nothing in Postgres would follow it."""
        for change, at in [("alter table D alter column p set on delete cascade", 0), ("alter table D alter column p type references T, alter column p set on delete cascade", None),
                           ("alter table D alter column q set on delete cascade", None), ("alter table D alter column q set on delete cascade, alter column q type references T | U", 0),
                           ("alter table D add column n int optional, alter column p set on delete cascade, rename column p to r, rename to E", 1)]:
            side, _ = self.side({"select": []})
            side.db, side.absent = None, {}
            shape = Shape.of(t.parse("create table T (n int); create table U (n int); create table D (p references T | U, q references T)"))
            side.list(shape, atoms(t.parse(change)), 0)
            with self.subTest(change):
                self.assertEqual(side.absent, {} if at is None else {at: SEVERAL_TABLES})

    def test_a_delete_rule_is_not_checked_by_a_copied_delete(self):
        """An empty table with a reference to several is enough for the delete to be copied. Then Postgres didn't follow p's rule."""
        second, first = generate.row_id(2), generate.row_id(1)
        for more, rule, copied in [("; create table E (q references T | U)", {0: COPIED}, 1), ("", {}, 0)]:
            made = case("alter table D alter column p set on delete cascade; delete from T where n = 1", schema=f"create table T (n int); create table U (n int); create table D (p references T){more}",
                        rows={"T": [{"id": first, "n": 1}], "U": [], "D": [{"id": second, "p": first}]})
            side, _ = self.side({"select": []})
            side.compare_rows = lambda *_: None
            with self.subTest(more):
                self.assertEqual(side.compare(made, Checks().play(made)), [Outcome("", rule, copied=copied)])

    def test_a_copied_delete_never_counts_as_agreement(self):
        """The rule can be from long before the request. The reference is wrong here on purpose, and nobody else says which rows go. So the
        request can't count, whether it works in the end or something later in it is refused."""
        shop, other, items = generate.row_id(1), generate.row_id(2), [generate.row_id(i) for i in (3, 4)]
        schema = "create table Shop (n int); create table Bin (n int); create table Item (n int, at references Shop | Bin optional on delete set null)"
        rows = {"Shop": [{"id": shop, "n": 1}, {"id": other, "n": 2}], "Bin": [], "Item": [{"id": id, "n": 5, "at": {"table": "Shop", "id": shop}} for id in items]}
        for more, code in (("", None), ("; alter table Item add unique (n)", "unique_clash")):
            made = case(f"delete from Shop where n = 1{more}", schema=schema, rows=rows)
            side, sent = self.side({"select first": [[items[0], items[1]]], "select": []})
            side.compare_rows = lambda *_: None
            asked, right = Checks().play(made), side.so_far

            def wrong(request, params):         # It takes the items along, instead of clearing their link.
                found = right(request, params)
                return dataclasses.replace(found, dump={**found.dump, "Item": []}) if isinstance(request[-1], t.Delete) and not found.code else found
            side.so_far = wrong
            outcomes = side.compare(dataclasses.replace(made, made=(Made((), None, None),)), asked)
            tally = Tally()
            tally.add(dataclasses.replace(made, made=(Made(("add unique",) if more else (), "add unique" if more else None, code),)), asked, outcomes, 1)
            with self.subTest(more):
                self.assertEqual(asked[0].code, code)
                self.assertTrue(any(sql.startswith('delete from "item" where id in') for sql in sent), sent)
                self.assertEqual((outcomes[0].copied, tally.requests), (1, Counter(copied=1)))
                self.assertIn("1 only copied a delete", tally.show())
                self.assertIn(f"{1 + bool(more)} because {COPIED}: delete 1", tally.show())
                self.assertEqual((tally.worked, tally.rows), (Counter(), Counter()))

    def test_the_kinds_that_postgres_has_nothing_for(self):
        """Only these can go without ever working there. A pair with a unique rule is something it has, so `add between` isn't one."""
        self.assertLessEqual(NEVER_THERE, KINDS.keys())
        schema = "create type S as enum ('a'); create table P (n int); create table L (a references P, b references P{})"
        for kind, change, more, there in [("add between", "alter table L add between a and b", ", unique (a, b)", True), ("add between", "alter table L add between a and b", "", False),
                                          ("drop between", "alter table L drop between a and b", ", unique (a, b), between a and b", True),
                                          ("add from", "alter table L add from a to b", ", unique (a, b)", False), ("create type", "create type T as enum ('b')", "", False),
                                          ("alter type rename to", "alter type S rename to T", "", False), ("drop type", "drop type S", "", False),
                                          ("add named by", "alter table P add named by n", "", False), ("set inverse", "alter table L alter column a set inverse ls", "", False)]:
            side, _ = self.side({"select": []})
            side.db, side.absent = None, {}
            side.list(Shape.of(t.parse(schema.format(more))), atoms(t.parse(change)), 0)
            with self.subTest(change, more=more):
                self.assertEqual(side.absent, {} if there else {0: NOTHING_THERE})
                self.assertEqual(kind in NEVER_THERE, not there and kind != "add between")

    def test_the_pair_of_a_link_only_shows_in_a_unique_rule_at_the_end(self):
        """That's when Postgres gets the rules. One that goes before then, or comes after the ends, still has to count the right way."""
        schema = "create table Shop (n int); create table L (a references Shop, b references Shop, c int{})"
        pair, both, ends = ", unique (a, b)", ", unique (a, b), between a and b", ", between a and b"
        for start, change, absent in [
                (pair, "add between a and b", []), ("", "add between a and b", [0]), (pair, "add between a and b, drop unique (a, b)", [0]), ("", "add between a and b, add unique (a, b)", []),
                ("", "add unique (b, a), add between a and b", []), (", unique (a, b, c)", "add between a and b", []), (pair, "add between a and b, drop unique (a, b), add unique (c)", [0]),
                (both, "drop between a and b", []), (ends, "drop between a and b", [0]), (both, "drop between a and b, drop unique (a, b)", [0]), (ends, "drop between a and b, add unique (a, b)", []),
                (pair, "add between a and b, drop between a and b", [0]), (both, "drop between a and b, add between a and b", [0]), (pair, "add between a and b, rename column a to z, rename to M", []),
                (pair, "add between a and b; drop table L", [0]), (both, "drop between a and b, add from a to b", [1]), (pair, "add from a to b", [0]), (both, "add column d int optional, drop between b and a", [])]:
            side, _ = self.side({"select count": [["0"]], "select": []})
            side.db, side.absent = None, {}
            side.list(Shape.of(t.parse(schema.format(start))), atoms(t.parse(f"alter table L {change}")), 0)
            with self.subTest(change, start=start):
                self.assertEqual(sorted(side.absent), absent)

    def test_a_change_to_a_type_that_nothing_uses_is_absent(self):
        for edit in ("add value 'new'", "rename value 'a' to 'new'", "drop value 'a'", "rename to Other"):
            for schema, absent in (("create type Mood as enum ('a', 'b'); create table Item (n int)", {0: NOTHING_THERE}),
                                   ("create type Mood as enum ('a', 'b'); create table Item (m Mood)", {0: NOTHING_THERE} if "Other" in edit else {})):
                side, _ = self.side({"select": []})
                side.db, side.absent = None, {}
                side.list(Shape.of(t.parse(schema)), atoms(t.parse(f"alter type Mood {edit}")), 0)
                with self.subTest(edit, schema=schema):
                    self.assertEqual(side.absent, absent)

    def test_a_link_to_a_table_that_comes_later(self):
        """There's nothing to point at yet, and Postgres would refuse a foreign key to it."""
        shape = Shape.of(t.parse("create table Shop (n int)"))
        for change, there in (("create table Bag (at references Shop optional)", True), ("create table Bag (at references Van optional)", False)):
            side, sent = self.side({"select": []})
            side.db, side.absent = None, {}
            side.list(shape, atoms(t.parse(change)), 0)
            with self.subTest(change):
                self.assertEqual(any("add foreign key" in sql for sql in sent), there)

    def test_a_new_name_with_other_capitals(self):
        """Postgres gets every name in small letters, so there it's no change. Two names that only differ in capitals can't go there at all."""
        for change, wanted in [("alter table Item rename column n to N", ["", ""]), ("alter table Item rename to ITEM", ["", ""]), ("alter table Item rename column n to m", ["", ""]),
                               ("alter table Item add column N int optional", [ALIKE, ALIKE]), ("create table ITEM (n int)", [ALIKE, ALIKE]),
                               ("alter table Item add column N int optional, drop column N", [ALIKE, ""]), ("alter table Item add column ID int optional", [ALIKE, ALIKE])]:
            side, sent = self.side({"select": []})
            side.compare_rows = lambda *_: None
            made = case(change, "create table Last (n int)", schema="create table Item (n int)", rows={"Item": [{"id": generate.row_id(1), "n": 1}]})
            with self.subTest(change):
                self.assertEqual([one.skipped for one in side.compare(made, Checks().check(made)[0])], wanted)
                self.assertEqual(any("rename" in sql for sql in sent), change.endswith("to m"))
        side, sent = self.side({"select": []})
        made = case("alter table Item add column N int optional", "select n from Item", schema="create table Item (n int)", rows={})
        self.assertEqual([one.skipped for one in side.compare(made, Checks().check(made)[0])], [ALIKE, ALIKE])
        self.assertFalse(any(sql.count('"n" bigint') > 1 for sql in sent), sent)
        side, sent = self.side()
        self.assertEqual({one.skipped for one in side.compare(case("create table Last (n int)", schema="create table Item (n int, N int)", rows={}), [None])}, {ALIKE})
        self.assertEqual(sent, [])

    def test_a_number_too_big_for_hemolith_is_skipped(self):
        """Postgres can work out more digits, so it says the check is false in a row that Hemolith can't work out."""
        shape = Shape.of(t.parse("create table Item (d decimal(2), n int, check (d * d - 1 < 0), check (n * n < 0), check (d < 0))"))
        table = shape.tables["Item"]
        for check, big, raised in [(0, ["x"], Skip), (0, [], Refusal), (1, ["x"], Refusal), (2, ["x"], Refusal)]:
            side, sent = self.side()
            side.column = lambda sql: sent.append(sql) or (big if "abs(" in sql else ["x"])
            with self.subTest(check, big=big):
                self.assertRaises(raised, side.look_check, shape, table, table.checks[check])
                self.assertEqual(sum("abs(" in sql for sql in sent), check == 0)

    def test_only_the_right_error_counts_as_the_same_refusal(self):
        """A mistake in what's sent to Postgres is an error too, and it says nothing about the rows."""
        rows = {"Item": [{"id": generate.row_id(1), "n": 1}]}
        for insert, says, wanted in [
                ("n = 2, m = 1", 'null value in column "k" of relation "Item" violates not-null constraint', None),
                ("n = 2, m = 1", 'duplicate key value violates unique constraint "Item_pkey"', "two reasons"),
                ("n = 2, m = 1", 'new row for relation "Item" violates check constraint "rule 0"', "two reasons"),
                ("n = 2, m = 1", 'column "size" does not exist', "needs a look"), ("n = 2, m = 1", "Postgres didn't reply within 30 seconds.", "needs a look")]:
            side, _ = self.side({"insert into": SqlError(says)})
            made = case(f"alter table Item add column m int default 7, add column k int default 1, alter column k drop default; insert into Item set {insert}",
                        schema="create table Item (n int)", rows=rows)
            asked = Checks().play(made)
            self.assertEqual(asked[0].code, "needs_value")
            side.open = lambda *_: None
            side.engine.send = side.send = lambda sql, send=side.engine.send: send(sql) or ([] if sql.startswith("select") else None)
            with self.subTest(says):
                if wanted == "needs a look":
                    self.assertRaisesRegex(Different, wanted, side.compare, made, asked)
                else:
                    self.assertRegex(side.compare(made, asked)[0].skipped, wanted or "^$")

    def test_what_postgres_says_about_a_row(self):
        for text, codes in [('duplicate key value violates unique constraint "x"', {"unique_clash"}), ('could not create unique index "x"', {"unique_clash"}),
                            ('new row for relation "Item" violates check constraint "rule 0"', {"check_failed"}),
                            ('new row for relation "Item" violates check constraint "choices of s"', {"bad_value"}),
                            ('insert or update on table "Trip" violates foreign key constraint "x"', {"missing_row"}),
                            ('update or delete on table "Item" violates foreign key constraint "x" on table "Trip"', {"delete_blocked"})]:
            self.assertEqual({*refusal(SqlError(text)).codes}, codes, text)
        for text in ('new row for relation "Item" violates check constraint "x"', 'relation "Item" does not exist', 'syntax error at or near "null"', "current transaction is aborted, commands ignored until end of transaction block",
                     'column "n" is of type bigint but expression is of type text', "The psql session stopped."):
            self.assertIsInstance(refusal(SqlError(text)), SqlError, text)
        self.assertLessEqual(SAYS.keys(), changes.RUNNING)

    def test_a_broken_link_is_the_only_error_that_skips_a_list(self):
        shape = Shape.of(t.parse("create table Shop (n int)"))
        for says, raised in [('insert or update on table "Shop" violates foreign key constraint "x"', Skip), ("duplicate key value violates unique constraint", Waits), ("syntax error", SqlError)]:
            side, _ = self.side({"set constraints": SqlError(says)})
            self.assertRaises(raised, side.list, shape, t.parse("alter table Shop add column m int optional"), 0)

    def test_two_unique_rules_that_say_the_same_are_kept_apart(self):
        """Only a rule that's new or built again is looked at when a list ends. One that's gone again leaves the older one as it was."""
        for text, ages in [("add constraint tmp unique (n), drop constraint tmp", [0]), ("add constraint tmp unique (n), drop unique (n)", [1]),
                           ("add unique (m), add constraint tmp unique (n), drop constraint tmp", [0, 1]), ("add unique (n), alter column n type float, drop unique (n)", [2]),
                           ("add constraint tmp unique (n), rename column n to k, add unique (m, k), drop constraint tmp", [0, 3])]:
            side, _ = self.side({"select": []})
            shape, notes = Shape.of(t.parse("create table Item (n int unique, m int)")), Notes()
            for i, change in enumerate(atoms(t.parse(f"alter table Item {text}")), 1):
                side.carry_out(shape, shape := shape.after(change), change, i, notes)
            with self.subTest(text):
                self.assertEqual(notes.ages, {0: ages})
                asked = []
                side.look_unique = lambda table, names: asked.append(names)
                side.look(shape, list(shape.tables.values()), notes)
                self.assertEqual(len(asked), sum(map(bool, ages)))

    def test_two_checks_that_say_the_same_are_kept_apart(self):
        """Each one keeps the time it was first asked for, because that decides which table comes first."""
        both = "alter table T add constraint keep check (n > 1); alter table U add check (n > 1); alter table T "
        for text, times, order in [(both + "add constraint tmp check (n > 1), drop constraint tmp", {0: [1], 1: [2]}, "TU"), (both + "add constraint tmp check (n > 1), drop constraint keep", {0: [3], 1: [2]}, "UT"),
                                   (both + "add constraint tmp check (n > 1), drop check (n > 1)", {0: [3], 1: [2]}, "UT"), (both + "alter column n type decimal(1)", {0: [1], 1: [2]}, "TU"),
                                   ("alter table T alter column x rename value 'a' to 'a'; alter table U add check (n > 1); alter table T add check (x = y)", {0: [0, 2], 1: [1]}, "UT"),
                                   ("alter table T alter column x rename value 'a' to 'c'; alter table U add check (n > 1); alter table T add check (x != y)", {0: [1, 3], 1: [2]}, "TTU")]:
            side, _ = self.side({"select": []})
            schema = "create table T (n int{}); create table U (n int)".format(", x enum('a', 'b'), y enum('a', 'b'), check (x > y)" if " x " in text else "")
            shape, notes, asked = Shape.of(t.parse(schema)), Notes(), []
            for i, change in enumerate(atoms(t.parse(text)), 1):
                side.carry_out(shape, shape := shape.after(change), change, i, notes)
            with self.subTest(text):
                self.assertEqual(notes.checks, times)
                side.look_check = lambda shape, table, check: asked.append(table.name)
                side.look(shape, list(shape.tables.values()), notes)
                self.assertEqual("".join(asked), order)

    def test_a_check_between_two_enums_is_asked_again(self):
        """Taking a choice away or renaming it moves the others, unless both fields use the same type."""
        for text, asked in [("alter table T alter column x drop value 'a'", 1), ("alter table T alter column x rename value 'a' to 'c'", 1), ("alter table T alter column x type enum('b')", 1),
                            ("alter table T alter column x rename value 'a' to 'a'", 0),
                            ("alter table T alter column x add value 'c'", 0), ("alter table T alter column x type enum('a', 'b', 'c')", 0),
                            ("alter table T alter column z drop value 'a'", 0), ("alter type S drop value 'a'", 1)]:
            side, _ = self.side({"select": []})
            before, notes = Shape.of(t.parse("create type S as enum ('a', 'b'); create table T (x enum('a', 'b'), y enum('a', 'b'), z enum('a', 'b'), v S, w S, check (x > y), "
                                             "check (v > w), check (v = y))")), Notes()
            change = t.parse(text)[0]
            side.carry_out(before, before.after(change), change, 1, notes)
            with self.subTest(text):
                self.assertEqual(sum(map(bool, notes.checks[0])), asked)

    def test_an_empty_choice_can_go_too(self):
        for text, asked in [("alter table T alter column x drop value ''", 1), ("alter table T alter column x rename value '' to 'c'", 1), ("alter table T alter column x rename value '' to ''", 0),
                            ("alter table T alter column x add value 'c'", 0)]:
            side, _ = self.side({"select": []})
            before, notes, change = Shape.of(t.parse("create table T (x enum('a', ''), y enum('a', ''), check (x > y))")), Notes(), t.parse(text)[0]
            side.carry_out(before, before.after(change), change, 1, notes)
            with self.subTest(text):
                self.assertEqual(sum(map(bool, notes.checks[0])), asked)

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
        """It drops a field with values in it, and nobody has to say so. It's asked before the list starts, so by the names from then."""
        shape = Shape.of(t.parse(SCHEMA + "; create table Bag (at references Item | Trip optional, n int)"))
        size, item, trip, at = 'count("size") from "item"', 'count(*) from "item"', 'count(*) from "trip"', 'count("at_table") from "bag"'
        for text, asked in [("alter table Item drop column size", {size}), ("alter table Item drop column size with data", set()), ("drop table Trip", {trip}), ("drop table Trip with data", set()),
                            ("alter table Item rename to Thing, rename column size to big, drop column big", {size}), ("alter table Bag drop column at", {at}),
                            ("alter table Item drop column size, add column size int default 1, drop column size with data", {size}),
                            ("alter table Item drop column size with data, add column size int default 1, drop column size", set()),
                            ("alter table Item add column c int default 1, rename column c to d, drop column d", set()), ("alter table Bag drop column at; drop table Bag with data", set()),
                            ("alter table Item drop column size; drop table Item; drop table Trip with data", {item}), ("create table New (n int); alter table New drop column n; drop table New", set())]:
            changes = [x for tree in t.parse(text) for x in atoms((tree,))]
            steps = [shape]
            for change in changes:
                steps.append(steps[-1].after(change))
            for count in "0", "2":
                side, sent = self.side({"select count": [[count]]})
                with self.subTest(text, count=count):
                    if asked and count == "2":
                        self.assertRaises(Refusal, side.losing, steps, changes)
                    else:
                        side.losing(steps, changes)
                    self.assertEqual({x.removeprefix("select ") for x in sent}, asked)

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
        tally, made = Tally(), dataclasses.replace(case("alter table Item add unique (n), add check (n > 0)", "drop table Trip"),
                                                   made=(Made(("add unique", "add check"), None, None), Made(("drop table",), "drop table", "loses_data")))
        asked = [Asked(None), Asked("loses_data")]
        tally.add(made, asked, [Outcome("it's a test"), Outcome()], 1)
        self.assertEqual((tally.worked.total(), tally.rows), (0, Counter({"drop table": 1})))
        self.assertIn("  2 because it's a test: add unique 1, add check 1\n", tally.show())
        tally.add(made, asked, [Outcome(absent={1: "nothing is like it"}), Outcome()], 2)
        self.assertEqual((tally.worked, tally.skipped["add check", "nothing is like it"]), (Counter({"add unique": 1}), 1))

    def test_a_copied_delete_counts_for_no_change(self):
        """The rows after it come from the reference, so neither a change that works on them nor one that's refused was checked."""
        tally, made = Tally(), case("delete from Item where true; alter table Item add unique (n)", "delete from Item where true; alter table Item add unique (n)")
        made = dataclasses.replace(made, made=(Made(("add unique",), None, None), Made(("add unique",), "add unique", "unique_clash")))
        tally.add(made, [Asked(None), Asked("unique_clash", misfits={"table": "Item"})], [Outcome(copied=1), Outcome(copied=1)], 1)
        self.assertEqual((tally.worked, tally.rows, tally.words), (Counter(), Counter(), Counter()))
        self.assertEqual((tally.skipped["add unique", COPIED], tally.skipped["delete", COPIED]), (2, 2))

    def test_a_request_with_only_absent_changes_was_not_compared(self):
        for text, absent, counts in [("alter table Item add named by n", {0: NOTHING_THERE}, "skipped"), ("alter table Item add named by n, drop named by n", {0: NOTHING_THERE, 1: NOTHING_THERE}, "skipped"),
                                     ("alter table Item add named by n, drop column size with data", {0: NOTHING_THERE}, "agreed"), ("alter table Item add named by n; update Item set n = 2 where true", {0: NOTHING_THERE}, "agreed")]:
            tally, made = Tally(), case(text)
            kinds = tuple(x.edits[0].what for x in atoms(made.requests[0]) if hasattr(x, "edits"))
            tally.add(dataclasses.replace(made, made=(Made(kinds, None, None),)), [Asked(None)], [Outcome(absent=absent)], 1)
            with self.subTest(text):
                self.assertEqual(tally.requests, Counter([counts]))

    def test_refusals_without_a_place_are_counted(self):
        tally, made = Tally(), dataclasses.replace(case("alter table Item add unique (n)"), made=(Made(("add unique",), "add unique", "unique_clash"),))
        for code in ("unique_clash", "clash", "unique_clash", ""):
            tally.add(made, [Asked("unique_clash", misfits={})], [Outcome(placeless=code)], 1)
        self.assertIn("\n3 refusals from the program didn't say where they were, so only the code and the rows were compared: unique_clash 2, clash 1\n", tally.show())
        self.assertNotIn("didn't say where", Tally().show())

    def test_too_little_coverage_fails_a_full_run(self):
        code, out = run("--count", "2")
        self.assertEqual(code, 0, out)
        self.assertIn(f"With fewer than {changes.ENOUGH} cases", out)
        with mock.patch.object(changes, "ENOUGH", 2):
            code, out = run("--count", "2")
        self.assertEqual(code, 1)
        self.assertIn("This proves too little, because:\n", out)

    def test_a_quiet_run_needs_as_much(self):
        """A program that hasn't built anything opens every case and is never wrong."""
        def not_built(checks, case):
            asked = checks.play(case)
            return asked, [Outcome("the program hasn't built it")] * len(asked)
        with mock.patch.object(Checks, "check", autospec=True, side_effect=not_built):
            for enough in (2, changes.ENOUGH):
                for quiet in ([], ["--quiet"]):
                    with mock.patch.object(changes, "ENOUGH", enough), self.subTest(enough=enough, quiet=quiet):
                        code, out = run("--count", "2", *quiet)
                        self.assertEqual(code, 1, out)
                        self.assertIn("This proves too little, because:\n  not one request was compared\n", out)
                    code, out = run("--count", "2", "--case", "1", *quiet)
                    self.assertEqual((code, "This proves too little, because:\n  not one request was compared\n" in out), (1, True), out)
        with mock.patch.object(changes, "ENOUGH", 2):
            self.assertEqual(run("--count", "2", "--quiet")[0], 1)
        self.assertEqual(run("--count", "2", "--quiet"), (0, ""))

    def test_one_skip_does_not_excuse_a_kind(self):
        """Postgres sometimes has something for `add between`, so that has to work there at least once."""
        for kind, excused in (("add between", False), ("add named by", True), ("add unique", False)):
            tally = self.full()
            tally.worked[kind], tally.skipped[kind, NOTHING_THERE] = 0, 5
            self.assertEqual(tally.missing(sql=True), [] if excused else [f"{kind} never worked"])

    def test_one_case_of_a_seed(self):
        with mock.patch.object(Checks, "check", autospec=True, side_effect=Different("It differs.")) as check:
            code, out = run("--count", "9", "--case", "4", "--quiet")
        self.assertEqual((code, out, check.call_count), (1, "Found: It differs.\n", 1))
        self.assertEqual(run("--count", "9", "--case", "4", "--quiet"), (0, ""))
        for case in ("10", "0"):
            code, out = run("--count", "9", "--case", case, "--quiet")
            self.assertEqual((code, "not one request was compared" in out), (1, True), out)
        self.assertEqual(run("--against", "sqlite"), (1, "SQLite can't change most of a table's structure, so use --against postgres.\n"))

    def test_no_docker_is_not_a_pass(self):
        with mock.patch.dict(os.environ, {"PATH": "/nowhere"}):
            code, out = run("--count", "1", "--against", "postgres")
        self.assertEqual(code, 1)
        self.assertIn("Can't start.", out)


if __name__ == "__main__":
    unittest.main()
