#!/usr/bin/env python3
"""Tests how the questions are asked over HTTP, with wrong answers that have to be noticed. It needs no server.

    python3 hemolith/program/checks/test_questions.py
"""

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import over_http
import questions
from real import WORKSPACE

from conformance import run
from conformance.reader import BadQuestion, Codes, Reader, known_codes
from conformance.tests.test_structure import Reference

SCHEMA = """create type Status as enum ('open');
create table Shop (n int);
create table Knows (a references Shop, b references Shop, between a and b);
create table Item (n int, s Status, d decimal(2) default 1.25)"""
QUESTION = """=== One
why: By hand.
--- schema
{schema}
--- rows
table Shop n
p [1]
q [2]
--- ask
{ask}
"""


def answer(ask, change=lambda message, reply: reply, codes=None):
    """Asks one question the way it's done over HTTP, of a reference whose replies `change` can spoil. Gives nothing if it passes."""
    with tempfile.TemporaryDirectory() as folder:
        (Path(folder) / "questions").mkdir()
        (Path(folder) / "questions" / "one.txt").write_text(QUESTION.format(schema=SCHEMA, ask=ask))
        found, problems = Reader(folder).read_all()
    assert not problems, problems
    if codes:
        codes.find_exact(found)
    with mock.patch.object(run, "Expected", questions.Pairs):
        (_, _, said), = run.ask_all(found, Reference(change), codes)
    return said


def turned(message, reply):
    """Every link the other way round."""
    for row in reply.get("tables", {}).get("Knows", ()):
        row["a"], row["b"] = row["b"], row["a"]
    return reply


class Ends(unittest.TestCase):
    LINK = "insert into Knows set a = one(Shop where n = 2), b = one(Shop where n = 1)"
    NEW = '+ Knows {"a": "@q", "b": "@p"}\n'

    def test_a_link_can_be_either_way_round_while_it_goes_both_ways(self):
        for change in (lambda _, reply: reply, turned):
            self.assertEqual(answer(f"{self.LINK}\n--- changed 1\n--- after\n{self.NEW}", change), "")

    def test_its_ends_count_once_it_stops_going_both_ways(self):
        drop = "alter table Knows drop between a and b"
        for text in (f"{self.LINK};\n{drop}\n--- changed 1\n--- after\n{self.NEW}", f"{drop};\n{self.LINK}\n--- changed 1\n--- after\n{self.NEW}",
                     f"{drop}\n--- changed 0\n--- after\n--- ask\n{self.LINK}\n--- changed 1\n--- after\n{self.NEW}"):
            with self.subTest(text):
                self.assertEqual(answer(text), "")
                self.assertIn("Knows should have a new row", answer(text, turned))

    def test_two_links_that_only_differ_in_their_ends_need_ids(self):
        """Both can come back the same way round, in any order. The runner would pair them up as it likes, and once the link stops going both
        ways, a right answer could look wrong."""
        def alike(message, reply):
            for row in reply.get("tables", {}).get("Knows", ()):
                if not dropped:
                    row["a"], row["b"] = sorted((row["a"], row["b"]))
            for rows in reply.get("tables", {}).values():
                rows.reverse()
            dropped.extend(["drop"] * ("drop between" in str(message.get("ask"))))
            return reply

        def text(*ids):
            links = [(ids[:1], 2, 1), (ids[1:], 1, 2)]
            asked = ";\n".join(f"insert into Knows set {''.join(f"id = '{i}', " for i in id)}a = one(Shop where n = {a}), b = one(Shop where n = {b})" for id, a, b in links)
            rows = "".join(f"+ Knows {json.dumps({**{'id': i for i in id}, 'a': '@' + ' pq'[a], 'b': '@' + ' pq'[b]})}\n" for id, a, b in links)
            return f"{asked}\n--- changed 2\n--- after\n{rows}--- ask\nalter table Knows drop between a and b\n--- changed 0\n--- after\n"
        for ids in ((), ("019b0000-0000-7000-8000-000000000001", "019b0000-0000-7000-8000-000000000002"), ("019b0000-0000-7000-8000-000000000001",)):
            for change in (lambda _, reply: reply, alike):
                dropped = []
                with self.subTest(ids=ids, change=change.__name__):
                    found = answer(text(*ids), change)
                    self.assertIn("give them IDs", found) if not ids else self.assertEqual(found, "")
        dropped = []
        named = text().replace("drop between a and b", "set inverse others")
        self.assertEqual(answer(named, alike), "")      # They're no trouble while the link goes both ways.
        self.assertEqual(answer(text().replace("@q", "@p").replace("n = 2", "n = 1")), "")      # A row with itself is the same either way.

    def test_they_stop_counting_once_it_goes_both_ways_again(self):
        text = f"alter table Knows drop between a and b;\nalter table Knows add between a and b;\n{self.LINK}\n--- changed 1\n--- after\n{self.NEW}"
        self.assertEqual(answer(text, turned), "")


class Translations(unittest.TestCase):
    """Which of Hemolith's codes a refusal takes."""

    def said(self, ask, code, exact, theirs):
        def change(message, reply):
            if "ask" not in message:
                return reply
            assert reply["error"]["code"] == code, reply
            return {"error": {"code": theirs, "message": ""}}
        codes = json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text())
        return answer(f"{ask}\n--- refuse {code}\n", change, Codes(codes, {"some": {"one.txt": {"One": [exact]}}}))

    def test_what_a_request_says_makes_no_difference(self):
        """Each of these once took a code that belongs to something else in the request, or refused its own."""
        for ask, code, exact, *others in [
                ("alter table Item add column a int default 'x'", "bad_rule", "bad_default", "unknown_choice", "number_out_of_range", "bad_rule"),
                ("create table New (n int, named by id)", "bad_rule", "undeclared_field", "one_end_unique", "bad_rule"), ("create table New (named by n)", "syntax", "no_fields", "expected", "unknown_type"),
                ("create table New (n decimal (29))", "bad_rule", "bad_decimal_places", "bad_rule", "bad_places"), ("create table New (n decimal(10,2))", "syntax", "bad_decimal_places", "syntax", "expected"),
                ("alter type Status drop value 'open'", "bad_rule", "no_choices", "unknown_choice", "bad_rule"), ("alter table Item alter column d type int", "does_not_fit", "bad_default", "does_not_fit", "unknown_choice")]:
            for theirs in (exact, *others):
                with self.subTest(ask, theirs=theirs):
                    found = self.said(ask, code, exact, theirs)
                    self.assertEqual(found == "", theirs == exact, found)

    def test_every_refused_change_takes_one_code(self):
        """The real list, over the real questions."""
        codes, (asked, _) = Codes.read(WORKSPACE / "hemolith/conform/codes.json"), Reader(WORKSPACE / "conformance").read_all()
        codes.find_exact(asked)
        steps = [(q.title, step) for q in asked if q.file == "17-structure.txt" for step in q.steps if step.code]
        self.assertGreater(len(steps), 480)

        def passes(step, code):
            try:
                run.check_reply(step, {"error": {"code": code, "message": ""}}, None, codes)
            except run.Wrong as error:
                return not str(error).startswith("It should be refused with ")      # The message, the blockers and the rows can still be wrong.
            return True
        for title, step in steps:
            with mock.patch.object(run, "relabel", lambda value, _: value), mock.patch.object(step, "misfits", None):
                fit = [code for code in sorted({*codes.given, *known_codes()}) if passes(step, code)]
            self.assertEqual(len(fit), 1, (title, step.line, fit))


    def test_a_code_can_have_a_meaning_that_only_the_list_gives_it(self):
        """codes.json says that bad_default is bad_rule. The list has it for does_not_fit too, so each refusal with that one needs a code."""
        codes, (asked, _) = Codes.read(WORKSPACE / "hemolith/conform/codes.json"), Reader(WORKSPACE / "conformance").read_all()
        del codes.every["17-structure.txt"]["Fewer places need zeros at the end"]
        with self.assertRaisesRegex(BadQuestion, "bad_default, does_not_fit can all mean does_not_fit"):
            codes.find_exact(asked)


class Files(unittest.TestCase):
    """What `main` does with what the runner said about each file."""

    def main(self, said, *args):
        """Runs it with `said` as the runner's output for some files. The others pass. Gives the exit code and what's printed."""
        output = io.StringIO()
        with mock.patch.object(questions, "ask", lambda program, folder, name: (name, said.get(name, "9 passed, 0 failed\n"), 1)), \
                mock.patch.object(sys, "argv", ["questions.py", "--program", "x", *args]), contextlib.redirect_stdout(output):
            return questions.main(), output.getvalue()

    def test_it_adds_them_up_and_shows_what_failed(self):
        fine = {"17-structure": "187 passed, 0 failed\n"}
        code, out = self.main(fine, "--file", "17-str")
        self.assertEqual((code, out), (0, "17-structure: 187 passed, 0 failed, in 1 s\n187 passed, 0 failed\n"))
        code, out = self.main({"17-structure": "✗ One\n  It should be refused.\n\n186 passed, 1 failed\n"}, "--file", "17-str")
        self.assertEqual(code, 1)
        self.assertIn("✗ One\n  It should be refused.\n", out)
        self.assertTrue(out.endswith("\n186 passed, 1 failed\n"), out)
        code, out = self.main({"17-structure": "Traceback\n"}, "--file", "tr")      # and two files that pass
        self.assertEqual(code, 1)
        self.assertIn("Traceback\n\n17-structure: 0 passed, 0 failed, and it broke, in 1 s\n", out)
        self.assertTrue(out.endswith("\n18 passed, 0 failed, 1 files broke\n"), out)

    def test_none_is_a_failure(self):
        self.assertEqual(self.main({}, "--file", "no such file")[0], 1)
        self.assertEqual(self.main({"17-structure": "0 passed, 0 failed\n"}, "--file", "17-str")[0], 1)

    def test_what_the_server_cannot_do_yet_has_to_be_exactly_those_questions(self):
        """One too few means that the server can do it by now, or got something else wrong. One too many is another gap."""
        def said(*titles):
            return "".join(f"– {title}: not built\n" for title in titles) + "9 passed, 0 failed" + (f", {len(titles)} not built\n" if titles else "\n")
        with mock.patch.object(questions, "not_yet", lambda name: {"One", "Two: more"}):
            self.assertEqual(self.main({"17-structure": said("One", "Two: more")}, "--file", "17-str")[0], 0)
            for titles in ((), ("One",), ("One", "Three"), ("One", "Two: more", "Three"), ("One", "One")):
                with self.subTest(titles):
                    self.assertEqual(self.main({"17-structure": said(*titles)}, "--file", "17-str")[0], 1)
            self.assertIn("✗ Two: more\n    This makes a text index, and", self.main({"17-structure": said("One")}, "--file", "17-str")[1])
            for wrong in (said("One", "Two: more").replace("0 failed", "1 failed"), said("One", "Two: more").replace("2 not built", "3 not built"), said("One", "Two: more").replace(", 2 not built", "")):
                with self.subTest(wrong):
                    self.assertEqual(self.main({"17-structure": wrong}, "--file", "17-str")[0], 1)
        self.assertEqual(self.main({"17-structure": said("One")}, "--file", "17-str")[0], 1)

    def test_the_questions_it_cannot_do_are_the_ones_that_make_a_text_index(self):
        found = questions.not_yet("18-vectors")
        self.assertIn("Words and distance in one order", found)
        self.assertNotIn("Each measure puts the same rows in another order", found)
        self.assertEqual(questions.not_yet("01-design"), set())
        with mock.patch.object(questions, "ANSWERED", questions.ANSWERED | {"Words and distance in one order"}):
            self.assertEqual(questions.not_yet("18-vectors"), found - {"Words and distance in one order"})

    def test_the_runner_gets_hemoliths_own_list(self):
        """The codes go to it in a copy, so the list has to go with them."""
        def main(args):
            read.append(Codes.read(args[args.index("--codes") + 1]))
            return 0
        read = []
        with mock.patch.object(run, "main", main), mock.patch.object(run, "Expected", run.Expected):
            questions.ask_here("x", "17-structure")
        self.assertIn("17-structure.txt", read[0].every)
        self.assertEqual(read[0].meanings("overflow"), ("bad_value",))


class Asking(unittest.TestCase):
    """What the server is sent, and what the runner hears of its refusals."""

    def target(self, *replies):
        """An adapter for a server that has these answers ready, and a list of what it's sent."""
        sent, left = [], list(replies)

        class Client:
            def send(self, body):
                sent.append(json.loads(body))
                return left.pop(0)
        with mock.patch.object(over_http, "Databases", lambda server: None):
            target = over_http.Target(mock.Mock(client=lambda timeout: Client()))
        target.schema = over_http.add_tables(over_http.Schema(), "create table Spot (a vector(2), b vector(2) optional, j json optional, body text optional)")
        return target, sent

    def test_only_a_list_becomes_a_vector(self):
        target, sent = self.target(*[(200, '{"changed":1,"complete":true}')] * 4)
        for given, wanted in (({"a": [1, 2], "b": None}, {"a": "[1, 2]", "b": None}), ({"a": [1, 2], "b": "[3,4]"}, {"a": "[1, 2]", "b": "[3,4]"}),
                              ({"a": "[1,2]", "b": [3, 4.5]}, {"a": "[1,2]", "b": "[3, 4.5]"})):
            target.ask("insert into Spot set a = $a, b = $b", given)
            self.assertEqual(sent[-1]["parameters"], wanted)
        target.ask("insert into Spot set a = $a, j = $j", {"a": [1, 2], "j": [3, 4]})
        self.assertEqual(sent[-1]["parameters"], {"a": "[1, 2]", "j": {"json": [3, 4]}})

    def refused(self, text, status=400, code="no_text_indexes", more=(), rows=([["r1", "blue"]], [["r1", "blue"]]), there=(), looks=None, params=None):
        """What the runner hears if the server refuses this request. `rows` are the ones there before and after it. `there` is what it made all the
        same: a table, a field such as `Note.tag`, or a text index such as `matches(Note.body)`. `looks` is what it says to every look for one of those."""
        left = list(rows)

        def reply(asked):
            if asked == "select id, body as c0 from Note":
                return 200, {"rows": left.pop(0) if len(left) > 1 else left[0], "complete": True}
            for form, name, no in ((r"select id from (\w+)", "{}", "unknown_table"), (r"select id from (\w+) where (\w+) is null", "{}.{}", "unknown_field"),
                                   (r"select id from (\w+) where matches\((\w+), 'x'\)", "matches({}.{})", "no_text_index")):
                if found := re.fullmatch(form, asked):
                    return (200, {"rows": [], "complete": True}) if name.format(*found.groups()) in there else (400, {"error": {"code": looks or no}})
            return status, {"error": {"code": code, "message": "No."}, **dict(more)}
        client = mock.Mock(send=lambda body: (lambda got: (got[0], json.dumps(got[1])))(reply(json.loads(body)["query"])))
        with mock.patch.object(over_http, "Databases", lambda server: None):
            target = over_http.Target(mock.Mock(client=lambda timeout: client))
        target.schema = over_http.add_tables(over_http.Schema(), "create table Note (body text)")
        with self.assertRaises(over_http.Refused) as raised:
            target.ask(text, params)
        return over_http.refusal(raised.exception)["error"]["code"]

    INDEX = "create  text\nindex on Note (body)"

    def test_only_a_request_that_leaves_a_text_index_can_be_marked(self):
        drop, other = "drop text index on Note (body)", "create table Other (t text); create text index on Other (t)"
        for text in (self.INDEX, f"{self.INDEX}; select 1 / 0 as x from Note", f"insert into Note set body = 'x'; {self.INDEX}", other,
                     f"{self.INDEX}; select 1 as x from Note; {drop}"):
            with self.subTest(text):
                self.assertEqual(self.refused(text), "not_built")
        for text in ("select body from Note where body = 'create text index on Note (body)'", "select body from Note -- create text index on Note (body)",
                     f"{self.INDEX}; {drop}", "create text index on Note (title, body)", "create text index on Note (title)", "create text index on Gone (body)",
                     "create index on Note (body)", "select body from Note where matches(body, 'x')"):
            with self.subTest(text):
                self.assertEqual(self.refused(text), "no_text_indexes")
        self.assertEqual(self.refused(f"insert into Note set body = $b; {self.INDEX}", params={"b": "x"}), "not_built")

    def test_a_request_that_would_be_refused_anyway_is_never_marked(self):
        """The right refusal is about the other part, wherever that is in the request."""
        for text in (f"select bogus from Note; {self.INDEX}", f"{self.INDEX}; select bogus from Note", f"{self.INDEX}; select body from Gone", f"{self.INDEX}; create index on Note (bogus)",
                     f"insert into Note set body = $b; {self.INDEX}", "create table Z (who references Gone, body text); create text index on Z (body)", f"{self.INDEX}; {self.INDEX}"):
            with self.subTest(text):
                self.assertEqual(self.refused(text), "no_text_indexes")

    def test_a_mark_needs_the_right_refusal_and_nothing_else(self):
        for given, wanted in (({"code": "no_text_index"}, "no_text_index"), ({"status": 500}, "no_text_indexes"), ({"code": "not_built"}, "not_built, says the server"),
                              ({"more": {"changed": 1}}, "no_text_indexes"), ({"more": {"rows": [[123]]}}, "no_text_indexes")):
            with self.subTest(given):
                self.assertEqual(self.refused(self.INDEX, **given), wanted)

    def test_a_marked_refusal_leaves_everything_as_it_was(self):
        blue, green = ["r1", "blue"], ["r2", "green"]
        self.assertEqual(self.refused(self.INDEX, rows=([blue, green], [green, blue])), "not_built")
        for after in ([blue], [blue, ["r2", "red"]], [blue, green, ["r3", "red"]], []):
            with self.subTest(after), self.assertRaisesRegex(ValueError, "the rows changed"):
                self.refused(self.INDEX, rows=([blue, green], after))
        for after in ([blue, blue], [["r1", "red"], blue]):
            with self.subTest(after), self.assertRaisesRegex(ValueError, "Note has two rows with one ID"):
                self.refused(self.INDEX, rows=([blue], after))

    def test_what_a_refused_request_made_is_looked_for(self):
        """Also what a later part of it takes away again."""
        z = "create table Z (body text); create text index on Z (body)"
        for text, there in ((z, "Z"), (f"{z}; select body from Z; drop table Z", "Z"), (f"{z}; select body from Z; alter table Z rename to W", "Z"),
                            (f"{z}; select body from Z; alter table Z rename to W", "W"), (self.INDEX, "matches(Note.body)"), (f"{self.INDEX}; select 1 / 0 as x from Note", "matches(Note.body)"),
                            (f"alter table Note add column tag text optional; {self.INDEX}", "Note.tag"), (f"{self.INDEX}; select 1 as x from Note; alter table Note rename column body to words", "Note.words")):
            with self.subTest(text, there=there):
                self.assertEqual(self.refused(text), "not_built")
                with self.assertRaisesRegex(ValueError, "what it made is there"):
                    self.refused(text, there=(there,))
        with self.assertRaisesRegex(ValueError, "what it made is there"):
            self.refused(self.INDEX, looks="work_limit")    # That doesn't say that it's gone.

    def test_a_server_that_takes_a_text_index_is_never_excused_after_that(self):
        with mock.patch.object(over_http, "Databases", lambda server: None):
            target = over_http.Target(mock.Mock(client=lambda timeout: None))
        target.schema = over_http.add_tables(over_http.Schema(), "create table Note (body text, title text); create text index on Note (body)")
        self.assertFalse(target.made_with_a_text_index("create text index on Note (title)", {}))


if __name__ == "__main__":
    unittest.main()
