#!/usr/bin/env python3
"""Tests how the questions are asked over HTTP, with wrong answers that have to be noticed. It needs no server.

    python3 hemolith/program/checks/test_questions.py
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import questions
from real import WORKSPACE

from conformance import run
from conformance.reader import Codes, Reader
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

    def test_they_stop_counting_once_it_goes_both_ways_again(self):
        text = f"alter table Knows drop between a and b;\nalter table Knows add between a and b;\n{self.LINK}\n--- changed 1\n--- after\n{self.NEW}"
        self.assertEqual(answer(text, turned), "")


class Translations(unittest.TestCase):
    """What codes.json lets a code stand for."""

    def said(self, ask, code, theirs):
        def change(message, reply):
            if "ask" not in message:
                return reply
            assert reply["error"]["code"] == code, reply
            return {"error": {"code": theirs, "message": ""}}
        return answer(f"{ask}\n--- refuse {code}\n", change, Codes(json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text())))

    def test_each_one_only_goes_with_its_own_requests(self):
        for ask, code, theirs, fits in [
                ("alter table Item alter column d type int", "does_not_fit", "bad_default", True), ("alter table Item alter column d type int", "does_not_fit", "unknown_choice", False),
                ("alter type Status drop value 'open'", "bad_rule", "no_choices", True), ("alter type Status drop value 'open'", "bad_rule", "unknown_choice", False),
                ("alter type Status drop value 'shut'", "unknown_choice", "unknown_choice", True), ("alter type Status drop value 'shut'", "unknown_choice", "no_choices", False),
                ("alter table Item alter column s set default 'shut'", "bad_rule", "unknown_choice", True), ("alter table Item alter column d set default 'x'", "bad_rule", "bad_default", True),
                ("alter table Item alter column n add value 'x'", "bad_field_option", "unknown_type", True), ("alter type Nothing add value 'x'", "unknown_type", "unknown_type", True),
                ("alter table Item alter column s add value 'x'", "bad_field_option", "choices_are_shared", True), ("alter table Item alter column n set inverse items", "bad_field_option", "not_reference", True),
                ("create table New ()", "syntax", "no_fields", True), ("create table New (n decimal)", "syntax", "bad_decimal_places", True), ("create table New (n decimal)", "syntax", "no_fields", False),
                ("create table New (n decimal(29))", "bad_rule", "bad_decimal_places", True), ("create index on Item (id)", "bad_rule", "undeclared_field", True)]:
            with self.subTest(ask, theirs=theirs):
                found = self.said(ask, code, theirs)
                self.assertEqual(found == "", fits, found)

    def test_the_doubtful_ones_are_told_from_a_file_that_passes(self):
        codes = Codes({"odd": {"bad_rule": "", "syntax": "x"}})
        for ours in ("bad_rule", "bad_rule", "syntax"):
            codes.count("odd", ours)
        said = f"31 passed, 0 failed\n{codes.report()}\n"
        self.assertEqual(questions.doubtful(said), {("odd", "bad_rule"): 2, ("odd", "syntax"): 1})
        self.assertEqual(questions.doubtful("31 passed, 0 failed\n"), {})


if __name__ == "__main__":
    unittest.main()
