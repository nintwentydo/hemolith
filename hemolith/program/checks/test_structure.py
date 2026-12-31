#!/usr/bin/env python3
"""Tests of structure.py itself, with a stand-in for the server: does it notice a lost change, and does it know when it saw too little?

    python3 hemolith/program/checks/test_structure.py
"""

import sys
import threading
import types
import unittest
import unittest.mock

sys.dont_write_bytecode = True

import structure
from again import Bad

# What the stand-in's rows were and are, for the cut that this thread is doing.
now_here = threading.local()


def remember(rows, real=structure.before_and_after):
    now_here.states = real(rows)
    return now_here.states


class StandIn:
    """A server that says a change is done, either after a while or at the very moment that its power goes."""

    def __init__(self, *_, **__):
        self.was, self.now = now_here.states
        self.is_done, self.is_cut, self.is_later, self.answers = False, False, False, threading.Event()

    def start(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def client(self, **_):
        return self

    def odd_lines(self):
        return []

    def ask(self, query, **_):
        return {"rows": self.now if self.is_done else self.was}

    def value(self, query):
        return sum(row[3] == "mid" for row in self.was)

    def send(self, _):
        if not self.is_cut:
            self.answers.wait(0.1)
        self.is_done = self.is_done or not self.is_cut or self.survives()
        return 200, b"{}"

    def pull_plug(self, _):
        if not self.is_cut:
            self.is_cut = True
            self.answers.set()

    def survives(self):
        """The first answer after the cut is the one that was still on its way, and that change is gone. Every later one is from after a new start."""
        is_later, self.is_later = self.is_later, True
        return is_later


class Honest(StandIn):
    def survives(self):
        return True


def cuts(server, count=6):
    made = []

    def make(*given, **more):
        made.append(server(*given, **more))
        return made[-1]
    with unittest.mock.patch.multiple(structure, Real=make, before_and_after=remember):
        try:
            return structure.cuts("", types.SimpleNamespace(seed=1, cuts=count)), len(made)
        except Bad as e:
            return e, len(made)


class Cuts(unittest.TestCase):
    def test_a_change_is_lost_though_its_answer_was_on_its_way(self):
        got, _ = cuts(StandIn)
        self.assertIsInstance(got, Bad)
        self.assertIn("the server said it was done, and it's gone", str(got))

    def test_too_few_kinds_of_cuts_are_no_answer(self):
        # This one never loses a change, so there's never a cut before it. It goes on four times as long, and then says that it saw too little.
        got, made = cuts(Honest)
        self.assertIsInstance(got, structure.TooLittle)
        self.assertEqual(made, 24)

    def test_a_check_that_saw_too_little_says_that_it_broke(self):
        with unittest.mock.patch.object(structure, "cuts", side_effect=structure.TooLittle("only one kind"), __name__="cuts"), unittest.mock.patch("builtins.print") as said:
            with unittest.mock.patch.object(structure, "ALL", [structure.cuts]), unittest.mock.patch.object(sys, "argv", ["structure.py", "--program", "x"]):
                with self.assertRaises(SystemExit) as end:
                    structure.main()
        self.assertTrue(end.exception.code)
        self.assertIn("PROBLEM  cuts broke: only one kind", said.call_args.args[0])


class CarryOn(unittest.TestCase):
    def carry_on(self, enough):
        tried = []

        def once(_, rows):
            tried.append(len(rows))
            if len(rows) < enough:
                raise structure.TooLittle("only 2 reads")
            return "fine"
        with unittest.mock.patch.object(structure, "carry_on_with", once), unittest.mock.patch("builtins.print"):
            try:
                return structure.carry_on("", types.SimpleNamespace(seed=1, rows=100)), tried
            except structure.TooLittle as e:
                return e, tried

    def test_it_tries_with_more_rows(self):
        self.assertEqual(self.carry_on(100), ("fine", [100]))
        self.assertEqual(self.carry_on(400), ("fine", [100, 200, 400]))

    def test_it_gives_up(self):
        got, tried = self.carry_on(401)
        self.assertIsInstance(got, structure.TooLittle)
        self.assertEqual(tried, [100, 200, 400])


if __name__ == "__main__":
    unittest.main()
