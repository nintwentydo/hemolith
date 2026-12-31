#!/usr/bin/env python3
"""Checks that `runner.py` notices wrong answers about writes that come again, with a small program that only keeps replies.

    python3 hemolith/tables-check/test_runner.py

It needs nothing built.
"""
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runner import DAY, START, Runner, Wrong, id_ms, make_id  # noqa: E402


class Replies:
    """Keeps replies the way the tables on the disk do. One that `forgets` clears old replies, and doesn't save the floor."""

    def __init__(self, forgets):
        self.forgets, self.clock, self.replies, self.floor = forgets, START, {}, ""

    def ask(self, what, key=None, **_):
        if what != "Earlier":
            return "Done", {}
        id = key["id"]
        if id in self.replies:
            return "Done", {"word": "same", "reply": self.replies[id]}
        if id_ms(id) < self.clock - DAY or id <= self.floor:
            return "Refused", {"why": {"code": "expired"}}
        return "Done", {"word": "new"}

    def save(self, id, reply):
        self.replies[id] = reply
        old = sorted(id for id in self.replies if id_ms(id) < self.clock - DAY)[:32]
        for id in old:
            del self.replies[id]
        if old and not self.forgets:
            self.floor = old[-1]


class Writes:
    """Sends writes to such a program through the runner, and moves both clocks."""

    def __init__(self, forgets):
        self.program = Replies(forgets)
        self.runner = Runner(self.program, "", {"expiry": "made"}, 1)

    def move(self, ms):
        self.runner.clock += ms
        self.runner.latest = max(self.runner.latest, self.runner.clock)
        self.program.clock = self.runner.clock

    def send(self, name, at=0):
        id = self.runner.keys.setdefault(name, make_id(self.runner.clock + at, name))
        got = self.runner.ask_earlier(id, 1)
        if got == "new":
            self.program.save(id, name)
            self.runner.save_reply({"id": id, "print": 1}, name)
        return got

    def up_to_the_last(self):
        """The reply to `above` is cleared away. Then the clock goes back, and a write with an ID just below it comes."""
        heard = [self.send("above")]
        self.move(2 * DAY)
        heard.append(self.send("later"))
        self.move(-2 * DAY)
        heard.append(self.send("below", at=-1))
        self.move(2 * DAY)
        return heard + [self.send("above")]


class TheFloor(unittest.TestCase):
    def test_a_program_that_forgets_the_floor_is_wrong(self):
        """It took `below` as new, though nobody could tell whether it ran before. So it can't give that write's reply once the floor is known."""
        writes = Writes(forgets=True)
        self.assertEqual(writes.up_to_the_last(), ["new", "new", "new", "expired"])
        with self.assertRaisesRegex(Wrong, "was told same, and it should have been expired"):
            writes.send("below")

    def test_a_program_that_keeps_it_is_right(self):
        writes = Writes(forgets=False)
        self.assertEqual(writes.up_to_the_last(), ["new", "new", "expired", "expired"])
        self.assertEqual(writes.send("below"), "expired")


if __name__ == "__main__":
    unittest.main()
