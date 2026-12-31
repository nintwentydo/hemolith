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
from conformance.reference.errors import Refused
from conformance.shape import Shape, atoms, write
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

    def test_the_reason_for_a_refused_list_has_to_be_the_same(self):
        """A row change can be refused for the first of two reasons, and so can the words. A list's rows only have one, and what comes
        after the list makes no difference."""
        found = {"table": "Item", "count": 1, "first": [generate.row_id(1)]}
        for ours, theirs, misfits, ends_in_change, fine in [
                ("unique_clash", "unique_clash", found, True, True), ("unique_clash", "check_failed", found, True, False),
                ("unique_clash", "check_failed", found, False, False), ("unique_clash", "check_failed", None, False, True),
                ("unknown_field", "bad_rule", None, True, True), ("unknown_field", "check_failed", None, True, False),
                ("loses_data", "not_empty", None, True, False), ("loses_data", "not_empty", None, False, False),
                ("does_not_fit", "unique_clash", None, False, False), ("does_not_fit", "loses_data", None, False, False)]:      # a default
            with self.subTest(ours, theirs=theirs, misfits=bool(misfits), ends_in_change=ends_in_change):
                got = {"error": {"code": theirs, "message": "", **({"misfits": misfits} if misfits else {})}}
                asked = Asked(ours, misfits=misfits)
                if fine:
                    self.assertEqual(Checks().compare_reply(asked, got, ends_in_change).other, () if ours == theirs else (ours, theirs))
                else:
                    self.assertRaises(Different, Checks().compare_reply, asked, got, ends_in_change)

    def test_a_program_that_refuses_a_good_list_is_not_right_about_a_later_row(self):
        """The first statement works, and the insert clashes. A program that never got past the first one has another reason, and its reply
        can say so in two ways: by its code, or by the saved rows it blames."""
        made = case("alter table Item add column c int default 7; insert into Item set n = 1", schema="create table Item (n int unique)", rows={"Item": [{"id": generate.row_id(1), "n": 1}]})
        found = {"table": "Item", "count": 1, "first": [generate.row_id(1)]}
        for code, misfits, fine in [("unique_clash", None, True), ("check_failed", None, True), ("not_empty", None, False), ("loses_data", None, False), ("does_not_fit", None, False),
                                    ("check_failed", found, False), ("unique_clash", found, False), ("divide_by_zero", found, False)]:
            checks = Checks()
            checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: {"error": {"code": code, "message": "", **({"misfits": misfits} if misfits else {})}},
                                             dump=lambda: made.rows, close=lambda: None)
            asked = checks.play(made)
            self.assertEqual((asked[0].code, asked[0].misfits), ("unique_clash", None))
            with self.subTest(code, misfits=bool(misfits)):
                if fine:
                    checks.compare_program(made, asked)
                else:
                    self.assertRaises(Different, checks.compare_program, made, asked)

    def test_a_code_with_several_meanings_needs_the_right_words(self):
        checks = Checks(codes=Codes({"odd": {"unknown_choice": "", "bad_rule": "default '"}}))
        for ours, text, fine in [("bad_rule", "alter table Item alter column s set default 'x'", True), ("bad_rule", "alter table Item alter column s drop value 'x'", False),
                                 ("unknown_choice", "alter table Item alter column s drop value 'x'", True), ("does_not_fit", "alter table Item alter column s set default 'x'", False)]:
            with self.subTest(ours, text=text):
                if fine:
                    checks.compare_reply(Asked(ours), {"error": {"code": "odd", "message": ""}}, True, text)
                elif ours == "bad_rule":        # Two mistakes in the words can still come in any order, and then both codes are listed.
                    self.assertEqual(checks.compare_reply(Asked(ours), {"error": {"code": "odd", "message": ""}}, True, text).other, (ours, "odd"))
                else:
                    self.assertRaises(Different, checks.compare_reply, Asked(ours), {"error": {"code": "odd", "message": ""}}, True, text)
        self.assertEqual(checks.codes.needed, {("odd", "bad_rule"): 1, ("odd", "unknown_choice"): 1})

    def test_a_smaller_case_keeps_the_same_problem(self):
        """Two problems that `compare_program` finds are apart, though the same line passes both of them on."""
        made, kinds = case("update Item set n = 2 where true"), set()
        for changed, rows in [(2, {}), (1, Checks().play(made)[0].dump)]:
            checks = Checks()
            checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: {"changed": changed}, dump=lambda: rows, close=lambda: None)
            try:
                checks.compare_program(made, checks.play(made))
            except Different as error:
                kinds.add(generate.kind_of(error))
        self.assertEqual(len(kinds), 2)

    def test_a_read_after_a_refused_list_hides_nothing(self):
        """The list is refused before the read, so a code that means many things and no rows isn't enough."""
        codes = Codes({"unknown_choice": ["unknown_choice", "does_not_fit"], "check": "check_failed"})
        made = case("alter table Item add unique (n); select n from Item")
        for code in ("unknown_choice", "check", "unique_clash"):
            checks = Checks(codes=codes)
            checks.program = SimpleNamespace(open=lambda *_: None, ask=lambda *_: {"error": {"code": code, "message": ""}}, close=lambda: None)
            with self.subTest(code):
                self.assertRaises(Different, checks.compare_program, made, checks.play(made))

    def test_a_code_that_means_many_things_is_counted(self):
        misfits = {"table": "Item", "count": 1, "first": [generate.row_id(1)]}
        checks = Checks(codes=Codes({"odd": ["unknown_choice", "does_not_fit"], "clash": "unique_clash"}))
        for code, ours in ("odd", "does_not_fit"), ("clash", "unique_clash"):
            checks.compare_reply(Asked(ours, misfits=misfits), {"error": {"code": code, "message": "", "misfits": misfits}}, True)
        self.assertEqual(checks.codes.needed, {("odd", "does_not_fit"): 1})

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
        asked = Asked("check_failed", misfits={"table": "Item", "count": 1, "first": [generate.row_id(1)]})
        for wrong in (None, {**asked.misfits, "count": 2}, {**asked.misfits, "count": True}, {**asked.misfits, "count": 1.0}, {**asked.misfits, "first": []}, {**asked.misfits, "pairs": []}):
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
            tally.add(SimpleNamespace(made=(Made(("add unique",) if more else (), "add unique" if more else None, code),)), asked, outcomes, 1)
            with self.subTest(more):
                self.assertEqual(asked[0].code, code)
                self.assertTrue(any(sql.startswith('delete from "item" where id in') for sql in sent), sent)
                self.assertEqual((outcomes[0].copied, tally.requests), (1, Counter(copied=1)))
                self.assertIn("1 only copied a delete", tally.show())
                self.assertIn(f"1 because {COPIED}: delete 1", tally.show())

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
            shape, tree = Shape.of(t.parse(schema.format(more))), t.parse(change)[0]
            with self.subTest(change, more=more):
                self.assertEqual(bool(side.carry_out(shape, shape.after(tree), tree, 1, Notes())), there)
                self.assertEqual(kind in NEVER_THERE, not there and kind != "add between")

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
        self.assertEqual(run("--against", "sqlite"), (1, "SQLite can't change most of a table's structure, so use --against postgres.\n"))

    def test_no_docker_is_not_a_pass(self):
        with mock.patch.dict(os.environ, {"PATH": "/nowhere"}):
            code, out = run("--count", "1", "--against", "postgres")
        self.assertEqual(code, 1)
        self.assertIn("Can't start.", out)


if __name__ == "__main__":
    unittest.main()
