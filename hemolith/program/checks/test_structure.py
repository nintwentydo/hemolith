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
        self.is_done, self.is_cut, self.is_later, self.answers, self.env = False, False, False, threading.Event(), {}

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

    def wait_for_log(self, folder, write_id, is_over):
        return True

    def pull_plug(self, _, how=None):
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


class Narrow(StandIn):
    """A server that's so quick that only a cut during a slowed flush comes before its answer. Then the change is there if nothing was lost."""

    def pull_plug(self, _, how=None):
        if not self.is_cut and "PLUG_SLOW" in self.env:
            self.is_done = how == "none"
        super().pull_plug(_)

    def send(self, _):
        if not self.is_cut and "PLUG_SLOW" in self.env:
            self.answers.wait(5)
            raise ConnectionError
        self.is_done = True
        return 200, b"{}"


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

    def test_six_cuts_are_enough_even_if_two_kinds_need_the_right_moment(self):
        got, _ = cuts(Narrow)
        # Four run at once, so a few more have begun by the time that the sixth is over.
        self.assertRegex(str(got), "^[1-3] before, 1 after, [4-7] after a reply$")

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


class Quick(StandIn):
    """A server whose change takes as long as it likes. It refuses to drop an index that isn't there."""

    def client(self, *_, **__):
        return self

    def ask(self, query, **_):
        if query == "drop index on Item (grade)":
            raise structure.Refused(404, {"code": "unknown_index", "message": ""})
        if query == structure.CHANGE:
            self.is_done = True
        elif query.startswith("alter table"):
            self.is_done = False
        return super().ask(query)

    def send(self, _):
        self.is_done = True
        return 200, b"{}"


class CutShort(unittest.TestCase):
    def cut_short(self, takes):
        """The change takes this share of the time that it took at first. Returns what the check says, and each cut's share."""
        cuts, first = [], []

        def cut(_server, _id, seconds):
            first.append(seconds / 0.02)
            cuts.append(seconds / first[0])
            return cuts[-1] < takes(len(cuts))
        with unittest.mock.patch.multiple(structure, Real=Quick, before_and_after=remember, fill=lambda *_: None):
            try:
                return structure.cut_short("", types.SimpleNamespace(seed=1, rows=40), cut), cuts
            except Bad as e:
                return e, cuts

    def test_five_are_enough_if_three_were_in_time(self):
        got, cuts = self.cut_short(lambda _: 0.3)
        self.assertTrue(str(got).startswith("3 of 5 were cut short"), got)
        self.assertEqual(len(cuts), 5)

    def test_it_goes_on_if_the_change_got_quicker(self):
        got, cuts = self.cut_short(lambda _: 0.05)
        self.assertRegex(str(got), "^3 of [0-9]+ were cut short")
        self.assertGreater(len(cuts), 5)
        self.assertLess(max(cuts[5:]), 0.1)

    def test_it_gives_up(self):
        got, cuts = self.cut_short(lambda n: 1 if n < 3 else 0)
        self.assertIsInstance(got, structure.TooLittle)
        self.assertEqual(len(cuts), 20)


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
