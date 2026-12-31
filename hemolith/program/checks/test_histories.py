#!/usr/bin/env python3
"""Tests of the check itself, with no server: does it notice each kind of fault, and does it leave good histories alone?

    python3 hemolith/program/checks/test_histories.py

  Hand-written   One small history for each kind of fault, and a good one beside it that differs in as little as possible.
  Recording      The part that writes histories down, with stand-ins for the server, the network and the clock. Also what a run has to
                 have, at each level of Postgres too, and what counts as noticing a planted mistake.
  Every order    Small random histories from a pretend database that sometimes gets it wrong. For each, this tries every order there is,
                 with every choice of which unknown writes happened. The check has to come to the same verdict.
  Damaged        Good histories with one thing changed. Each kind of damage has to be noticed every time. With HISTORY=FILE:FILE it
                 also damages those, which can be from the real server.
"""

import collections
import concurrent.futures
import contextlib
import copy
import heapq
import http.client
import io
import itertools
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path

sys.dont_write_bytecode = True

import histories
import history_ledger
import history_lists
import history_mistakes
import history_postgres
from history_order import NO_ORDER, NOT_IN_TIME, TOO_LITTLE, WRONG, Found, History, circular, pad_of

import client as client_module  # It comes from the server's own checks, and `histories` knows where those are.

S = 1_000_000_000
TRIES = 20
SMALL, PARTS = int(os.environ.get("SMALL", 8000)), 4  # how many small histories, and in how many processes


def any_time():
    """For histories where a write gives up on the structure long before it really could."""
    return unittest.mock.patch.object(history_ledger, "LEAST_TIME", 0)


def whole(rows, changed=0):
    return json.dumps({"rows": rows, "changed": changed, "complete": True}, separators=(",", ":"))


def refusal(code, settled=False, maybe_done=False, blockers=None):
    """`blockers` are (table, field, how many)."""
    details = {} if blockers is None else {"details": {"blockers": [{"table": t, "field": f, "count": n, "first": [str(i) for i in range(min(n, 3))]} for t, f, n in blockers], "hidden_blockers": False}}
    return json.dumps({"error": {"code": code, "message": "No.", "settled": settled, "maybe_done": maybe_done, **details}}, separators=(",", ":"))


def rows_it_changes(wants):
    """For workload 1. Lists 0 and 1 of each group have a counter that's raised."""
    return len(wants.get("members", ())) + bool(wants.get("claim")) + sum(1 + sum(k % 10 in (0, 1) for k in ends) for _, *ends, _ in wants.get("links", ()))


def verdict(found):
    """The three things that a check can say about whether an order fits."""
    said = found.verdicts()
    return "no" if said & {NO_ORDER, WRONG} else "late" if NOT_IN_TIME in said else "yes"


class Story:
    """A history that's written by hand. Times are in seconds."""

    def __init__(self, workload="lists"):
        self.lines = [{"what": "settings", "at": 0, "workload": workload, "seed": 0, "seconds": 1}]
        self.units = 0

    def next(self):
        self.units += 1
        return self.units

    def answer(self, wants, answer):
        """Fills in how many rows it changed, if whoever wrote this answer left that at 0."""
        return answer.replace('"changed":0', f'"changed":{rows_it_changes(wants)}') if answer and self.lines[0]["workload"] == "lists" else answer

    def unit(self, wants, sent, answered, answer, write_id=None, server=1, number=None, wrong=None):
        number, answer = number or self.next(), self.answer(wants, answer)
        self.lines.append({"what": "try", "unit": number, "client": number, "copy": 0, "wants": wants, "body": str(number), "write_id": write_id, "server": server,
                           "sent": int(sent * S), "answered": None if answered is None else int(answered * S), "answer": answer, "wrong": wrong})
        return number

    def again(self, unit, sent, answered, answer, server=1):
        first = next(line for line in self.lines if line.get("unit") == unit)
        answer = self.answer(first["wants"], answer)
        self.lines.append({**first, "copy": first["copy"] + 1, "sent": int(sent * S), "answered": None if answered is None else int(answered * S), "answer": answer, "server": server})

    def ended(self, server, at):
        self.lines.append({"what": "server", "did": "ended", "how": "killed", "server": server, "at": int(at * S)})

    def write_to(self, path, finish=True, clients=0):
        """The whole recording, as a run would leave it. The units go round among this many clients."""
        lines = [{**self.lines[0], "clients": clients}, *({**line, "client": line["unit"] % clients + 1} if clients and line["what"] == "try" else line for line in self.lines[1:])]
        lines += [{"what": "client", "did": "finished", "client": n, "at": 0} for n in range(1, clients + 1)]
        lines += [{"what": "finished", "at": 0, "lines": len(lines)}] * finish
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        return path

    # Lists 12 and 13 count their links, so their counters stay at 0.
    def write(self, value, a, b, sent, answered, saw, cost=5, **more):
        """A link from a to b. `saw` is what it read, or the whole answer, or none."""
        wants = {"links": [[value, a, b, cost]], "read": {"lists": sorted(saw) if isinstance(saw, dict) else [a], "names": []}}
        return self.unit(wants, sent, answered, seen(saw) if isinstance(saw, dict) else saw, **more)

    def read(self, sent, answered, saw, **more):
        return self.unit({"read": {"lists": sorted(saw), "names": []}}, sent, answered, seen(saw), **more)

    def claim(self, name, value, sent, answered, answer, **more):
        return self.unit({"links": [], "claim": [name, value], "read": {"lists": [12], "names": []}}, sent, answered, answer, **more)

    def found(self):
        return histories.judge(History(copy.deepcopy(self.lines)))


def seen(lists):
    """An answer that shows these lists: list -> (the values that left, the values that came), each with its place, and cost 5."""
    return whole([[k, 0, 0, *([[v, p, 5] if isinstance(v, int) else v for p, v in enumerate(side, 1)] for side in sides)] for k, sides in sorted(lists.items())])


class HandWritten(unittest.TestCase):
    def expect(self, story, wanted, *kinds):
        found = story.found()
        self.assertEqual(verdict(found), wanted, found.problems)
        self.assertEqual({kind for _, kind, _ in found.problems} & set(kinds), set(kinds), found.problems)
        if wanted == "yes":
            self.assertEqual(found.problems, [])
        for _, kind, text in found.problems:
            self.assertIn("unit ", text, f"{kind} has no evidence")
        return found

    def test_stale_read(self):
        for sent, wanted, kinds in ((3, "late", ["a saved write is missing from what was read later"]), (1.9, "yes", [])):
            with self.subTest(sent=sent):
                s = Story()
                s.write(1, 12, 12, 1, 2, {12: ([1], [1])})
                s.read(sent, 4, {12: ([], [])})
                self.expect(s, wanted, *kinds)

    def test_both_at_once_took_the_same_place(self):
        for second, wanted, kinds in (({12: ([[2, 1, 5]], [[2, 1, 5]])}, "no", []), ({12: ([1, 2], [1, 2])}, "yes", [])):
            with self.subTest(second=second):
                s = Story()
                s.write(1, 12, 12, 1, 3, {12: ([1], [1])})
                s.write(2, 12, 12, 1, 3, second)
                self.expect(s, wanted, *kinds)

    def test_lost_update(self):
        s = Story()
        s.write(1, 12, 12, 1, 3, {13: ([], [])})
        s.write(2, 12, 12, 1, 3, {13: ([], [])})
        s.read(4, 5, {12: ([[1, 1, 5], [2, 1, 5]], [[1, 1, 5], [2, 1, 5]])})
        self.expect(s, "no", "a lost update, where two writes took the same place")

    def test_half_a_transaction(self):
        for saw, wanted, kinds in (({12: ([1], []), 13: ([], [])}, "no", ["one transaction was seen in part"]), ({12: ([1], []), 13: ([], [1])}, "yes", []),
                                   ({12: ([], []), 13: ([], [])}, "yes", [])):
            with self.subTest(saw=saw):
                s = Story()
                s.write(1, 12, 13, 1, 3, {12: ([1], [])})
                s.read(1, 3, saw)
                self.expect(s, wanted, *kinds)

    def test_write_skew(self):
        for saw, wanted, kinds in (([], "no", ["write skew, where each missed what the other did"]), ([1], "yes", [])):
            with self.subTest(saw=saw):
                s = Story()
                s.write(1, 12, 12, 1, 3, {12: ([1], [1]), 13: ([], [])})
                s.write(2, 13, 13, 1, 3, {12: (saw, saw), 13: ([2], [2])})
                self.expect(s, wanted, *kinds)

    def test_unknown_can_go_either_way(self):
        for saw in ([], [1]):
            with self.subTest(saw=saw):
                s = Story()
                s.write(1, 12, 12, 1, None, None)
                s.read(3, 4, {12: (saw, saw)})
                self.expect(s, "yes")

    def test_unknown_that_was_seen_has_to_stay(self):
        for later, wanted in (([], "late"), ([1], "yes")):
            with self.subTest(later=later):
                s = Story()
                s.write(1, 12, 12, 1, None, None)
                s.read(3, 4, {12: ([1], [1])})
                s.read(5, 6, {12: (later, later)})
                self.expect(s, wanted)

    def test_unknown_seen_in_part(self):
        s = Story()
        s.write(1, 12, 13, 1, None, None)
        s.read(3, 4, {12: ([1], []), 13: ([], [])})
        self.expect(s, "no", "one transaction was seen in part")

    def test_unknown_cannot_start_after_its_server_ended(self):
        for ended, wanted in ((2, "late"), (3.5, "yes")):
            with self.subTest(ended=ended):
                s = Story()
                s.write(1, 12, 12, 1, None, None)
                s.ended(1, ended)
                s.read(3, 4, {12: ([], [])}, server=2)
                s.read(5, 6, {12: ([1], [1])}, server=2)
                self.expect(s, wanted)

    def test_an_error_that_does_not_know(self):
        for answer, wanted in ((refusal("stopping", maybe_done=True), "yes"), (refusal("stopping"), "no"), (refusal("stopping", settled=True), "no")):
            with self.subTest(answer=answer):
                s = Story()
                s.write(1, 12, 12, 1, 2, answer, write_id="w")
                s.read(3, 4, {12: ([1], [1])})
                self.expect(s, wanted, *(["a write that didn't happen was seen"] if wanted == "no" else []))

    def test_an_error_after_the_rows(self):
        cut = '{"columns":[],"rows":[[1],"error":{"code":"x","message":"","settled":false,"maybe_done":%s}}'
        for maybe, wanted in (("true", "yes"), ("false", "no")):
            with self.subTest(maybe=maybe):
                s = Story()
                s.write(1, 12, 12, 1, 2, (cut % maybe).replace('"x"', '"stopping"'), wrong="cut off")
                s.read(3, 4, {12: ([1], [1])})
                self.expect(s, wanted)

    def test_being_cut_short_is_never_settled(self):
        kind = "an error about one try was settled, so the write can never be sent again"
        for code, took in (("stopping", 1), ("out_of_time", 31), ("structure_changed", 1)):
            for settled in (True, False):
                with self.subTest(code=code, settled=settled):
                    s = Story()
                    s.write(1, 12, 12, 1, 1 + took, refusal(code, settled=settled), write_id="w")
                    self.assertEqual(kind in {k for _, k in s.found().kinds()}, settled)
        s = Story()  # What it came to is.
        s.claim(7, 100, 1, 2, seen({12: ([], [])}))
        s.claim(7, 101, 3, 4, refusal("unique_clash", settled=True), write_id="w")
        self.expect(s, "yes")

    def test_repeats(self):
        first, other = seen({12: ([1], [1])}), seen({12: ([1, 2], [1, 2])})
        for second, wanted, kinds in ((first, "yes", []), (other, "no", ["a repeat got a different answer"]), (refusal("not_one", settled=True), "no", ["a write was answered as done, and also as never done"]),
                                      (refusal("stopping"), "yes", []), (refusal("write_id_reused"), "no", ["a write had its final answer, and a repeat was refused"])):
            with self.subTest(second=second):
                s = Story()
                n = s.write(1, 12, 12, 1, 2, {12: ([1], [1])}, write_id="w")
                s.again(n, 3, 4, second)
                self.expect(s, wanted, *kinds)

    def test_a_refusal_that_is_not_settled(self):
        for write_id, settled, wanted in (("w", True, "yes"), ("w", False, "no"), (None, False, "yes")):
            with self.subTest(write_id=write_id, settled=settled):
                s = Story()
                s.claim(7, 100, 1, 2, seen({12: ([], [])}))
                s.claim(7, 101, 3, 4, refusal("unique_clash", settled), write_id=write_id)
                self.expect(s, wanted, *(["a refusal of a write with an ID wasn't settled"] if wanted == "no" else []))

    def test_a_repeat_with_the_first_answer_after_another_write(self):
        s = Story()
        n = s.write(1, 12, 12, 1, 2, {12: ([1], [1])}, write_id="w")
        s.write(2, 12, 12, 3, 4, {12: ([1, 2], [1, 2])})
        s.again(n, 5, 6, seen({12: ([1], [1])}))
        self.expect(s, "yes")

    def test_a_write_that_got_no_answer_first_ran_in_between(self):
        # It ran after its second try was sent, so the first try's time doesn't make it late.
        s = Story()
        n = s.write(1, 12, 12, 1, None, None, write_id="w")
        s.read(2, 3, {12: ([], [])})
        s.lines[1]["wants"]["read"]["lists"] = [12]
        s.again(n, 4, 5, seen({12: ([1], [1])}))
        self.expect(s, "yes")

    def test_a_try_that_changed_nothing_is_not_when_it_ran(self):
        s = Story()
        n = s.write(1, 12, 12, 1, 2, refusal("stopping"), write_id="w")
        s.read(2.2, 3, {12: ([1], [1])})
        s.again(n, 4, 5, seen({12: ([1], [1])}))
        self.expect(s, "late", "something was seen before it was sent")

    def test_one_id_for_two_writes(self):
        saw, reused = {12: ([1], [1])}, refusal("write_id_reused")
        for first, second, wanted in ((saw, reused, "yes"), (saw, {12: ([1, 2], [1, 2])}, "no"), (reused, reused, "no"), (saw, refusal("not_one"), "no"), (saw, None, "yes")):
            with self.subTest(first=first, second=second):
                s = Story()
                s.write(1, 12, 12, 1, 2, first, write_id="w")
                s.write(2, 12, 12, 3, None if second is None else 4, second, write_id="w")
                self.expect(s, wanted)

    def test_the_other_write_with_that_id_was_seen(self):
        s = Story()
        s.write(1, 12, 12, 1, 2, {12: ([1], [1])}, write_id="w")
        s.write(2, 12, 12, 1, None, None, write_id="w")
        s.read(3, 4, {12: ([1, 2], [1, 2])})
        self.expect(s, "no", "a write that didn't happen was seen")

    def test_names(self):
        got, taken = seen({12: ([], [])}), refusal("unique_clash")
        for first, second, times, wanted, kinds in ((got, taken, (1, 2, 3, 4), "yes", []), (got, got, (1, 2, 3, 4), "no", ["two writes got the same name"]),
                                                    (taken, taken, (1, 2, 3, 4), "no", ["a name was refused, and nobody has it"]), (None, taken, (1, None, 3, 4), "yes", []),
                                                    (got, taken, (3, 4, 1, 2), "late", ["something was seen before it was sent"]), (got, taken, (1, 4, 2, 3), "yes", [])):
            with self.subTest(first=first, second=second, times=times):
                s = Story()
                s.claim(7, 100, *times[:2], first)
                s.claim(7, 101, *times[2:], second)
                self.expect(s, wanted, *kinds)

    def test_a_refusal_says_that_the_unknown_one_happened(self):
        for saw, wanted in (([], "late"), ([1], "yes")):
            with self.subTest(saw=saw):
                s = Story()
                s.unit({"links": [[1, 12, 12, 5]], "claim": [7, 100], "read": {"lists": [12], "names": []}}, 1, None, None)
                s.claim(7, 101, 2, 3, refusal("unique_clash"))
                s.read(4, 5, {12: (saw, saw)})
                self.expect(s, wanted)

    def test_a_name_that_was_seen_as_free(self):
        for names, wanted in (([], "late"), ([[7, 100]], "yes")):
            with self.subTest(names=names):
                s = Story()
                s.claim(7, 100, 1, 2, seen({12: ([], [])}))
                s.unit({"read": {"lists": [12], "names": [7]}}, 3, 4, whole([[12, 0, 0, [], [], names]]))
                self.expect(s, wanted)

    def test_a_name_that_was_refused_and_then_nobody_has(self):
        # It was refused because of a write that wasn't safe yet, and a kill took that away. Any number of claims can be unknown.
        for unknown in (1, 2, 3):
            for sent, wanted in ((6, "late"), (4.5, "yes")):  # It was refused at 5.
                with self.subTest(unknown=unknown, sent=sent):
                    s = Story()
                    for n in range(unknown):
                        s.claim(7, 100 + n, 1, None, None)
                    s.claim(7, 110, 3, 5, refusal("unique_clash"))
                    s.unit({"read": {"every_name": True}}, sent, 7, whole([]))
                    self.expect(s, wanted)

    def test_which_of_two_has_gone(self):
        """Two reads disagree about place 1. Whichever isn't in the last read has gone, even if a longer read had it."""
        saved, seen = ("a saved write is gone, and another took its place", "something that was seen is gone, and another took its place")
        for last, wanted in (([3], {seen}), ([1, 2], {saved}), ([4], {saved, seen}), ([3, 1], set())):
            with self.subTest(last=last):
                s = Story()
                for value in (1, 2, 4):
                    s.write(value, 12, 13, 1, None, None)
                s.read(2, 2.5, {12: ([1, 2], [])})
                s.ended(1, 3)
                s.write(3, 12, 13, 4, 5, {12: ([3], [])}, server=2)
                s.read(8, 9, {12: (last, [])}, server=2)
                self.assertEqual({kind for _, kind in s.found().kinds() if "gone" in kind}, wanted)
                self.assertEqual((NO_ORDER, "two reads of a list don't agree on what came first") in s.found().kinds(), not wanted)

    def test_inside_one_answer(self):
        for saw, kind in (({12: ([9], [])}, "a value that nobody sent"), ({12: ([[1, 1, 6]], [[1, 1, 5]])}, "a value isn't as it was sent"), ({13: ([1], [])}, "a value isn't as it was sent"),
                          ({12: ([1, 1], [1])}, "a write happened twice"), ({12: ([[1, 2, 5]], [1])}, "a list has a gap")):
            with self.subTest(kind=kind):
                s = Story()
                s.write(1, 12, 12, 1, 4, {12: ([1], [1])})
                s.read(2, 3, saw)
                self.expect(s, "no", kind)

    def test_a_write_sees_its_own_changes(self):
        s = Story()
        s.write(1, 12, 12, 1, 4, {12: ([], [])})
        self.expect(s, "no", "a write didn't see what it did itself")

    def test_a_counter(self):
        for gone, came, wanted in ((1, 1, "yes"), (0, 1, "no"), (1, 2, "no")):
            with self.subTest(gone=gone, came=came):
                s = Story()
                s.unit({"links": [[1, 10, 10, 5]], "read": {"lists": [10], "names": []}}, 1, 2, whole([[10, gone, came, [[1, 1, 5]], [[1, 1, 5]]]]))
                self.expect(s, wanted, *(["a counter doesn't match its list"] if wanted == "no" else []))

    def test_three_sides(self):
        links = [[1, 12, 13, 1, 1, 5], [2, 13, 12, 1, 1, 6]]
        lists = [[12, 0, 0, [[1, 1, 5]], [[2, 1, 6]]], [13, 0, 0, [[2, 1, 6]], [[1, 1, 5]]]]
        for steps, rows, wanted, kinds in (
                (1, [[[1], 5, 13, 11, links, lists]], "yes", []), (2, [[[1, 2], 11, 12, 11, links, lists]], "yes", []),
                ("reachable", [[13, 1, 11, links, lists], [12, 2, 11, links, lists]], "yes", []), (None, [[11, links, lists]], "yes", []),
                ("reachable", [[13, 1, 11, links, lists]], "no", ["a walk doesn't match the links in the same answer"]),
                (1, [[[2], 6, 12, 11, links, lists]], "no", ["a walk doesn't match the links in the same answer"]),
                (None, [[10, links, lists]], "no", ["a total doesn't match its rows"]), (None, [[5, links[:1], lists]], "no", ["the table and its links don't agree in one answer"]),
                (1, [], "late", []), (2, [], "late", ["a saved write is missing from what was read later"])):
            with self.subTest(steps=steps, rows=rows):
                s = Story()
                s.unit({"make": 1, "members": [2, 3]}, 0.1, 0.2, whole([[12]]))
                s.write(1, 12, 13, 1, 2, {12: ([1], []), 13: ([], [1])})
                s.write(2, 13, 12, 3, 4, {12: ([1], [[2, 1, 6]]), 13: ([[2, 1, 6]], [1])}, cost=6)
                s.unit({"read": {"group": 1, "walk": steps, "from": 12, "table": False}}, 5, 6, whole(rows))
                self.expect(s, wanted, *kinds)

    def test_a_list_that_goes_missing(self):
        s = Story()
        s.unit({"read": {"lists": [12, 13], "names": []}}, 1, 2, whole([[12, 0, 0, [], []]]))
        self.expect(s, "no", "a list that was there isn't")

    def test_an_error_that_nobody_expected(self):
        for code in ("unknown_field", "database_unavailable", "out_of_time", "too_busy"):
            with self.subTest(code=code):
                s = Story()
                s.write(1, 12, 12, 1, 2, refusal(code))
                self.expect(s, "no", f"nobody expected {code}")

    def test_a_crash_of_the_checker_is_a_problem(self):
        s = Story()
        s.lines.append({"what": "problem", "at": 5, "text": "client 3 crashed at unit 4"})
        self.expect(s, "no", "the run itself")

    def test_a_run_that_did_too_little(self):
        """A good history with hardly anything in it isn't a pass, and neither is one where nobody knows what happened."""
        for unknown, kills, wanted in ((0, 0, {"units that happened"}), (0, 5, {"units that happened", "ends"}), (3, 0, {"units that happened", "answers"})):
            with self.subTest(unknown=unknown, kills=kills):
                s = Story()
                for n in range(10):
                    s.write(n, 12, 12, 1, *((None, None) if n < unknown else (2, refusal("stopping"))))
                found = s.found()
                self.assertEqual(found.problems, [])
                histories.enough({"seconds": 20, "kills": kills}, found, history_lists.NEEDS)
                kinds = {kind for verdict, kind, _ in found.problems if verdict == TOO_LITTLE}
                self.assertEqual(kinds & {"units that happened", "ends", "answers"}, wanted)
                self.assertGreaterEqual(kinds, set(history_lists.NEEDS) - {"tries with no whole answer"})

    def test_a_write_ends_at_its_first_whole_answer(self):
        """It was answered at 2, and it's sent again much later. That doesn't excuse a read in between that hasn't got it."""
        for saw, wanted, kinds in (([], "late", ["a saved write is missing from what was read later"]), ([1], "yes", [])):
            with self.subTest(saw=saw):
                s = Story()
                n = s.write(1, 12, 12, 1, 2, {12: ([1], [1])}, write_id="w")
                s.read(3, 4, {12: (saw, saw)})
                s.again(n, 5, 6, seen({12: ([1], [1])}))
                self.expect(s, wanted, *kinds)

    def test_who_has_a_name(self):
        """Name 7 is claimed with 100 and saved, 101 is refused it, and 102 gets name 8."""
        for names, wanted, kinds in (([[7, 100]], "yes", []), ([[7, 101]], "no", ["a write that didn't happen was seen"]), ([[7, 999]], "no", ["a value that nobody sent"]),
                                     ([[7, 102]], "no", ["a value that nobody sent"]), ([[7, 100], [7, 100]], "no", [])):
            for read, rows, twice in (({"lists": [12], "names": [7]}, [[12, 0, 0, [], [], names]], "one answer doesn't agree with itself"), ({"every_name": True}, [*names, [8, 102]], "a name is there twice")):
                with self.subTest(names=names, read=read):
                    s, got = Story(), seen({12: ([], [])})
                    s.claim(7, 100, 1, 2, got)
                    s.claim(7, 101, 3, 4, refusal("unique_clash"))
                    s.claim(8, 102, 3, 4, got)
                    s.unit({"read": read}, 5, 6, whole(rows))
                    self.expect(s, wanted, *kinds, *([twice] if len(names) > 1 else []))

    def test_the_last_count(self):
        for n, total, wanted in ((1, 5, "yes"), (0, 5, "no"), (1, 6, "no")):
            with self.subTest(n=n, total=total):
                s = Story()
                s.write(1, 12, 12, 1, 2, {12: ([1], [1])})
                s.unit({"read": {"count": True}}, 5, 6, whole([[n, total]]))
                self.expect(s, wanted, *(["a total doesn't match its rows"] if wanted == "no" else []))

    def test_a_write_sees_its_own_links_in_order(self):
        for order, wanted, kinds in (([1, 2], "yes", []), ([2, 1], "no", ["a write didn't see what it did itself"])):
            with self.subTest(order=order):
                s = Story()
                s.unit({"links": [[1, 12, 12, 5], [2, 12, 12, 5]], "read": {"lists": [12], "names": []}}, 1, 2, seen({12: (order, order)}))
                self.expect(s, wanted, *kinds)

    def test_a_counter_that_nobody_raises(self):
        for gone, wanted, kinds in ((0, "yes", []), (3, "no", ["a counter doesn't match its list"])):
            with self.subTest(gone=gone):
                s = Story()
                s.unit({"read": {"lists": [12], "names": []}}, 3, 4, whole([[12, gone, 0, [], []]]))
                self.expect(s, wanted, *kinds)

    def test_a_link_of_a_list_that_is_not_there(self):
        link, other = [1, 12, 13, 1, 1, 5], [2, 14, 14, 1, 1, 5]
        for links, wanted, kinds in (([link], "yes", []), ([link, other], "no", ["the table and its links don't agree in one answer"])):
            with self.subTest(links=links):
                s = Story()
                s.unit({"make": 1, "members": [2, 3]}, 0.1, 0.2, whole([[12]]))
                s.write(1, 12, 13, 1, 2, {12: ([1], []), 13: ([], [1])})
                s.unit({"read": {"group": 1, "walk": None, "from": 12, "table": False}}, 5, 6, whole([[5 * len(links), links, [[12, 0, 0, [[1, 1, 5]], []], [13, 0, 0, [], [[1, 1, 5]]]]]]))
                self.expect(s, wanted, *kinds)

    def test_a_big_row(self):
        pad = pad_of(4)
        for came, wanted, kinds in ((pad, "yes", []), (pad[:-1], "no", ["a big row isn't as it was sent"]), (pad_of(3), "no", ["a big row isn't as it was sent"]), (None, "no", ["a big row isn't as it was sent"])):
            with self.subTest(came=str(came)[:20]):
                s = Story()
                s.unit({"make": 1, "members": [2, 3]}, 0.1, 0.2, whole([[12]]))
                s.write(4, 12, 13, 1, 2, {12: ([4], [])})
                s.unit({"read": {"group": 1, "walk": None, "from": 12, "table": False, "pads": True}}, 5, 6, whole([[5, [[4, 12, 13, 1, 1, 5, came]], [[12, 0, 0, [[4, 1, 5]], []], [13, 0, 0, [], [[4, 1, 5]]]]]]))
                self.expect(s, wanted, *kinds)

    def test_every_row_says_the_same_about_the_rest(self):
        """Each row of a walk has the whole table beside it, and each list has the names. They're from one moment, so they can't differ."""
        link, lists = [1, 12, 13, 1, 1, 5], [[12, 0, 0, [[1, 1, 5]], []], [13, 0, 0, [], [[1, 1, 5]]]]
        two, both = [2, 13, 12, 1, 1, 5], [[12, 0, 0, [[1, 1, 5]], [[2, 1, 5]]], [13, 0, 0, [[2, 1, 5]], [[1, 1, 5]]]]
        full = [10, [link, two], both]
        for beside, wanted, kinds in ((full, "yes", []), ([5, [link], lists], "no", ["one answer doesn't agree with itself"])):
            with self.subTest(beside=beside):
                s = Story()
                s.unit({"make": 1, "members": [2, 3]}, 0.1, 0.2, whole([[12]]))
                s.unit({"links": [[1, 12, 13, 5], [2, 13, 12, 5]], "read": {"lists": [10], "names": []}}, 1, 4, seen({10: ([], [])}))
                s.unit({"read": {"group": 1, "walk": "reachable", "from": 12, "table": False}}, 1, 4, whole([[13, 1, *full], [12, 2, *beside]]))
                self.expect(s, wanted, *kinds)
        for second, wanted, kinds in (([[7, 100]], "yes", []), ([], "no", ["one answer doesn't agree with itself"])):
            with self.subTest(second=second):
                s = Story()
                s.claim(7, 100, 1, 4, seen({12: ([], [])}))
                s.unit({"read": {"lists": [12, 13], "names": [7]}}, 1, 4, whole([[12, 0, 0, [], [], [[7, 100]]], [13, 0, 0, [], [], second]]))
                self.expect(s, wanted, *kinds)

    def test_a_group_always_has_a_row(self):
        for rows, wanted, kinds in (([[0, [], [[12, 0, 0, [], []]]]], "yes", []), ([], "no", ["a list that was there isn't"])):
            with self.subTest(rows=rows):
                s = Story()
                s.unit({"make": 1, "members": [2]}, 0.1, 0.2, whole([[12]]))
                s.unit({"read": {"group": 1, "walk": None, "from": 12, "table": False}}, 5, 6, whole(rows))
                self.expect(s, wanted, *kinds)

    def test_a_refusal_that_this_request_cannot_get(self):
        """A name can only be taken for someone who wants one."""
        for claim, wanted, kinds in (([7, 101], "yes", []), (None, "no", ["nobody expected unique_clash"])):
            with self.subTest(claim=claim):
                s = Story()
                s.claim(7, 100, 1, 2, seen({12: ([], [])}))
                s.unit({"links": [[1, 12, 13, 5]], "claim": claim, "read": {"lists": [12], "names": []}}, 3, 4, refusal("unique_clash"))
                self.expect(s, wanted, *kinds)

    def test_making_lists_says_which(self):
        for rows, wanted, kinds in (([[12]], "yes", []), ([], "no", ["a write didn't see what it did itself"]), ([[13]], "no", ["a write didn't see what it did itself"])):
            with self.subTest(rows=rows):
                s = Story()
                s.unit({"make": 1, "members": [2, 3]}, 1, 2, whole(rows))
                self.expect(s, wanted, *kinds)

    def test_nothing_runs_between_two_servers(self):
        """The first server ended at 2, and the write was sent again at 7. So a read that has it was over after 7, or began before 2."""
        for reads, wanted, kinds in ((((3, 4, []), (5, 6, [1])), "late", ["a write had to run when no try of it was going on"]), (((3, 4, []), (5, 7.5, [1])), "yes", []),
                                     (((1.5, 4, []), (5, 6, [1])), "yes", []), (((3, 4, [1]), (5, 6, [1])), "yes", []), (((3, 4, []), (5, 6, [])), "yes", [])):
            with self.subTest(reads=reads):
                s = Story()
                n = s.write(1, 12, 12, 1, None, None, write_id="w")
                s.ended(1, 2)
                for sent, answered, saw in reads:
                    s.read(sent, answered, {12: (saw, saw)}, server=2)
                s.again(n, 7, 8, seen({12: ([1], [1])}), 2)
                self.expect(s, wanted, *kinds)

    def test_gaps_in_a_chain(self):
        """Nobody goes round in a circle here. Each of three comes after the one before, and the last one's only try is over too early."""
        for over, wanted in ((6, "late"), (7.5, "yes")):
            with self.subTest(over=over):
                s = Story()
                one, two = s.write(1, 12, 12, 1, None, None, write_id="v"), s.write(2, 12, 13, 1, None, None, write_id="w")
                s.ended(1, 2)
                s.read(3, 4, {12: ([], [])}, server=2)
                s.read(5, over, {13: ([], [2])}, server=2)
                s.again(two, 5, 9, seen({12: ([1, 2], [1])}), 2)
                s.again(one, 7, 8, seen({12: ([1], [1])}), 2)
                self.expect(s, wanted)

    def test_an_answer_that_came_from_nowhere(self):
        for ended, wanted, kinds in ((0.5, "no", ["an answer came from a server that had ended before it was asked"]), (1.5, "yes", [])):
            with self.subTest(ended=ended):
                s = Story()
                s.ended(1, ended)
                s.read(1, 2, {12: ([], [])})
                self.expect(s, wanted, *kinds)

    def test_two_unknown_writes_with_one_id(self):
        for saw, wanted, kinds in (([1, 2], "no", ["two different writes have one write ID"]), ([1], "yes", []), ([2], "yes", []), ([], "yes", [])):
            with self.subTest(saw=saw):
                s = Story()
                s.write(1, 12, 13, 1, None, None, write_id="w")
                s.write(2, 12, 13, 1, None, None, write_id="w")
                s.ended(1, 3)
                s.read(4, 5, {12: (saw, []), 13: ([], saw)}, server=2)
                self.expect(s, wanted, *kinds)

    def test_who_can_be_told_that_an_id_is_used(self):
        reused, saw = refusal("write_id_reused"), {12: ([1], [])}
        for (first, second), wanted, kinds in ((((1, 2), (3, 4)), "no", ["a write ID was refused as used, and nobody else can have had it by then"]), (((1, 2), (1.5, 4)), "yes", []), (((3, 4), (1, 2)), "yes", [])):
            with self.subTest(first=first, second=second):
                s = Story()
                s.write(2, 12, 13, *first, reused, write_id="w")
                s.write(1, 12, 13, *second, saw, write_id="w")
                self.expect(s, wanted, *kinds)
        for write_id, kind in ((None, "something without a write ID was told that its ID was used"), ("w", "a write ID was refused as used, and nobody else can have had it by then")):
            s = Story()
            s.write(1, 12, 13, 1, 2, reused, write_id=write_id)
            self.expect(s, "no", kind)

    def test_too_many_who_could_have_an_id(self):
        """The recorder never gives an ID to more than two. With three, nobody can tell whose it is, so that's never a pass."""
        s = Story()
        for n in range(1, 3):
            s.write(n, 12, 13, 1, None, None, write_id="w")
        s.write(3, 12, 13, 2, 3, refusal("write_id_reused"), write_id="w")
        self.assertEqual(s.found().kinds(), {(TOO_LITTLE, "who has a write ID")})

    def test_an_id_that_only_one_that_never_ran_can_have_had(self):
        """The first was told that nothing had changed, so the ID was free. If its server ended first, it may have run all the same."""
        for answer, named, wanted in ((refusal("stopping"), True, "no"), (refusal("stopping"), False, "yes"), (None, True, "yes")):
            with self.subTest(answer=answer, named=named):
                s = Story()
                s.write(1, 12, 13, 1, answer and 2, answer, write_id="w")
                s.lines[-1]["named"] = named
                s.write(2, 12, 13, 3, 4, refusal("write_id_reused"), write_id="w")
                self.expect(s, wanted, *(["a write ID was refused as used, and nobody else can have had it by then"] if wanted == "no" else []))

    def test_the_owner_of_an_id_is_never_refused_it(self):
        for answer, wanted, kinds in ((refusal("write_id_reused"), "no", ["the write that has an ID was told that another one has it"]), (refusal("stopping"), "yes", [])):
            with self.subTest(answer=answer):
                s = Story()
                n = s.write(1, 12, 13, 1, 4, {12: ([1], [])}, write_id="w")
                s.again(n, 2, 3, answer)
                s.write(2, 12, 13, 1.5, None, None, write_id="w")
                self.expect(s, wanted, *kinds)

    def test_a_reused_id_says_that_the_other_write_happened(self):
        """Nobody heard back from the first one, and by 3 its ID was used. It has no claim, so nothing can have refused it."""
        for sent, saw, wanted, kinds in ((4, [], "late", ["something that was seen is missing from what was read later"]), (4, [1], "yes", []), (2.5, [], "yes", [])):
            with self.subTest(sent=sent, saw=saw):
                s = Story()
                s.write(1, 12, 13, 1, None, None, write_id="w")
                s.write(2, 12, 13, 2, 3, refusal("write_id_reused"), write_id="w")
                s.read(sent, 5, {12: (saw, [])})
                self.expect(s, wanted, *kinds)

    def test_a_reused_id_of_a_claim(self):
        """The first one can have been refused, but only if someone else can have had the name by then."""
        for other, names, wanted in ((None, [], "late"), (None, [[7, 100]], "yes"), ((1, 1.5), [[7, 102]], "yes"), ((1, 1.5), [[7, 100]], "no"), ((3.5, 3.8), [[7, 102]], "late")):
            with self.subTest(other=other, names=names):
                s = Story()
                if other:
                    s.claim(7, 102, *other, seen({12: ([], [])}))
                s.claim(7, 100, 1, None, None, write_id="w")
                s.write(2, 12, 13, 2, 3, refusal("write_id_reused"), write_id="w")
                s.unit({"read": {"every_name": True}}, 4, 5, whole(names))
                self.expect(s, wanted)

    def test_a_reused_id_of_a_claim_and_a_link(self):
        """Nobody else wants the name, so nothing can have refused it, and its link has to be there. Reads that don't look at the name say so."""
        for other, saw, wanted in ((False, [], "late"), (False, [1], "yes"), (True, [], "yes")):
            with self.subTest(other=other, saw=saw):
                s = Story()
                s.unit({"links": [[1, 12, 13, 5]], "claim": [7, 100], "read": {"lists": [12], "names": []}}, 1, None, None, "w")
                if other:
                    s.claim(7, 102, 1, None, None)
                s.write(2, 12, 13, 2, 3, refusal("write_id_reused"), write_id="w")
                s.read(4, 5, {12: (saw, [])})
                self.expect(s, wanted)

    def test_a_name_was_taken_by_the_time_that_a_claim_had_run(self):
        """Two claims with no answer. The one with the ID had run by 3, so by then one of them had the name."""
        for sent, wanted in ((4, "late"), (2.5, "yes")):
            with self.subTest(sent=sent):
                s = Story()
                s.claim(7, 102, 1, None, None)
                s.claim(7, 100, 1, None, None, write_id="w")
                s.write(2, 12, 13, 2, 3, refusal("write_id_reused"), write_id="w")
                s.unit({"read": {"lists": [12], "names": [7]}}, sent, 5, whole([[12, 0, 0, [], [], []]]))
                self.expect(s, wanted)

    def test_a_walk_that_missed_what_someone_had_seen(self):
        """Nobody heard back from the write. So only whoever saw its links says that they were there by then, at either end."""
        for ended, saw, wanted in ((3, {12: ([1], [2]), 13: ([2], [1])}, "late"), (3, {12: ([1], [2])}, "late"), (4.5, {12: ([1], [2]), 13: ([2], [1])}, "yes"), (3, {12: ([], []), 13: ([], [])}, "yes")):
            with self.subTest(ended=ended, saw=saw):
                s = Story()
                s.unit({"links": [[1, 12, 13, 5], [2, 13, 12, 5]], "read": {"lists": [12], "names": []}}, 1, None, None)
                s.read(2, ended, saw)
                s.unit({"read": {"group": 1, "walk": 2, "from": 12, "table": False}}, 4, 5, whole([]))
                self.expect(s, wanted, *(["a saved write is missing from what was read later"] if wanted == "late" else []))

    def test_a_walk_that_missed_what_had_to_be_there(self):
        """Nobody heard back from the write, and nobody saw both of its links. Something else says that it had run by then."""
        both, walk = [[1, 12, 13, 5], [2, 13, 10, 5]], {"read": {"group": 1, "walk": 2, "from": 12, "table": False}}

        def write(s, sent, answered, links, answer=None, claim=None, write_id=None):
            s.unit({"links": links, "read": {"lists": [11], "names": []}, **({"claim": claim} if claim else {})}, sent, answered, answer, write_id)

        def one_list(s):
            s.read(2, 3, {12: ([1], [])})

        def name(s):
            s.claim(7, 101, 2, 3, refusal("unique_clash"))

        def write_id(s):
            write(s, 2, 3, [[3, 12, 12, 5]], refusal("write_id_reused"), write_id="w")

        def one_after_it(s):
            s.write(3, 12, 12, 2, 3, {12: ([1, 3], [3])})

        def still_going(s):
            s.read(2, 9, {12: ([1], [])})

        def nobody(s):
            s.read(2, 3, {12: ([], [])})

        for what, wanted in ((one_list, "late"), (name, "late"), (write_id, "late"), (one_after_it, "late"), (still_going, "yes"), (nobody, "yes")):
            with self.subTest(what=what.__name__):
                s = Story()
                write(s, 1, None, both, claim=[7, 100] if what is name else None, write_id="w" if what is write_id else None)
                what(s)
                s.unit(walk, 6, 7, whole([]))
                self.expect(s, wanted)

    def test_a_walk_that_missed_what_ran_before_a_gap(self):
        """The write ran on the first server or on the second, and someone saw it before the second try was sent. So it was the first."""
        for walked, wanted in ((6, "late"), (1.5, "yes")):
            with self.subTest(walked=walked):
                s = Story()
                n = s.unit({"links": [[1, 12, 13, 5], [2, 13, 10, 5]], "read": {"lists": [11], "names": []}}, 1, None, None, "w")
                s.unit({"read": {"group": 1, "walk": 2, "from": 12, "table": False}}, walked, walked + 0.4, whole([]), server=2 if walked > 2 else 1)
                s.ended(1, 2)
                s.again(n, 7, 8, seen({11: ([], [])}), 2)
                s.read(5, 6.5, {12: ([1], [])}, server=2)
                self.expect(s, wanted)

    def test_a_disk_that_stalls_for_as_long_as_a_request_may_take(self):
        for workload in ("lists", "ledger"):
            for took, wanted in ((30.2, "yes"), (5, "no")):
                with self.subTest(workload=workload, took=took):
                    s = Story(workload)
                    if workload == "lists":
                        s.write(1, 12, 12, 1, 1 + took, refusal("out_of_time"))
                    else:
                        s.unit({"do": [["parent", 1, 2, 3]], "read": ["n"]}, 1, 1 + took, refusal("out_of_time"))
                        s.unit({"read": ["ledger"]}, 50, 51, whole([[0, []]]))
                    self.expect(s, wanted, *(["nobody expected out_of_time"] if wanted == "no" else []))

    def test_how_long_anyone_waited(self):
        for answered, ended, wrong, wanted in ((9, None, None, 8), (None, 6, None, 5), (None, 6, "hung up after 0.01 s", 1), (None, None, None, 1)):
            with self.subTest(answered=answered, ended=ended, wrong=wrong):
                s = Story()
                s.write(1, 12, 12, 1, answered, answered and {12: ([1], [1])}, wrong=wrong)
                s.read(10, 11, {12: ([1], [1])}, server=2)
                if ended:
                    s.ended(1, ended)
                self.assertEqual(s.found().counts["seconds that anyone waited at most"], wanted)

    def test_links_that_come_in_another_order(self):
        """The table is read by value."""
        for turned, wanted in ((False, "yes"), (True, "no")):
            with self.subTest(turned=turned):
                s = Story()
                s.unit({"make": 1, "members": [0, 1, 2, 3]}, 0.1, 0.2, whole([[10]]))
                s.unit({"links": [[1, 12, 13, 5], [2, 12, 13, 5]], "read": {"lists": [10], "names": []}}, 1, 2, seen({10: ([], [])}))
                there, none = [[1, 1, 5], [2, 2, 5]], []
                links = [[1, 12, 13, 1, 1, 5], [2, 12, 13, 2, 2, 5]]
                s.unit({"read": {"group": 1, "walk": None, "from": 10, "table": True}}, 3, 4,
                       whole([[10, links[::-1] if turned else links, [[10, 0, 0, none, none], [11, 0, 0, none, none], [12, 0, 0, there, none], [13, 0, 0, none, there]]]]))
                self.expect(s, wanted, *(["rows aren't in the order that was asked for"] if turned else []))

    def test_a_walk_never_uses_a_link_twice(self):
        for links, wanted in (([(12, 12)], "yes"), ([(12, 13)], "yes"), ([(12, 12), (12, 12)], "late"), ([(12, 13), (13, 13)], "late"), ([(13, 12), (13, 13)], "yes")):
            with self.subTest(links=links):
                s = Story()
                s.unit({"links": [[n, a, b, 5] for n, (a, b) in enumerate(links, 1)], "read": {"lists": [10], "names": []}}, 1, 2, seen({10: ([], [])}))
                s.unit({"read": {"group": 1, "walk": 2, "from": 12, "table": False}}, 3, 4, whole([]))
                self.expect(s, wanted, *(["a saved write is missing from what was read later"] if wanted == "late" else []))

    def test_one_write_adds_its_links_in_order(self):
        kind = "one write's links aren't together in a list, in the order it added them"
        for left, came, wanted, kinds in (([1, 2], [1, 2], "yes", []), ([2, 1], [2, 1], "no", [kind]), ([2, 1], [1, 2], "no", [kind]), ([1], [1], "no", ["one transaction was seen in part"])):
            with self.subTest(left=left, came=came):
                s = Story()
                s.unit({"links": [[1, 12, 13, 5], [2, 12, 13, 5]], "read": {"lists": [10], "names": []}}, 1, 2, seen({10: ([], [])}))
                s.read(3, 4, {12: (left, []), 13: ([], came)})
                self.expect(s, wanted, *kinds)
        for order, wanted, kinds in (([1, 2, 3], "yes", []), ([1, 3, 2], "no", [kind])):  # Someone else's is in between.
            with self.subTest(order=order):
                s = Story()
                s.unit({"links": [[1, 12, 13, 5], [2, 12, 13, 5]], "read": {"lists": [10], "names": []}}, 1, 3, seen({10: ([], [])}))
                s.write(3, 12, 13, 1, 3, {10: ([], [])})
                s.read(4, 5, {12: (order, []), 13: ([], order)})
                self.expect(s, wanted, *kinds)

    def test_a_claim_sees_its_own_name(self):
        for names, wanted, kinds in (([[7, 100]], "yes", []), ([], "no", ["a write didn't see what it did itself"]), ([[7, 101]], "no", [])):
            with self.subTest(names=names):
                s = Story()
                s.unit({"claim": [7, 100], "links": [], "read": {"lists": [12], "names": [7]}}, 1, 2, whole([[12, 0, 0, [], [], names]]))
                self.expect(s, wanted, *kinds)

    def test_a_name_that_nobody_asked_for(self):
        for asked, wanted, kinds in (([7, 8], "yes", []), ([7], "no", ["a name that nobody asked for"])):
            with self.subTest(asked=asked):
                s = Story()
                s.claim(8, 100, 1, 2, seen({12: ([], [])}))
                s.unit({"read": {"lists": [12], "names": asked}}, 3, 4, whole([[12, 0, 0, [], [], [[8, 100]]]]))
                self.expect(s, wanted, *kinds)

    def test_a_group_with_lists_missing(self):
        lists = [[10 + i, 0, 0, [], []] for i in range(4)]
        for there, wanted, kinds in ((lists, "yes", []), (lists[:2], "no", ["a list that was there isn't"]), (lists[:2] + lists[3:], "no", ["a list that was there isn't"])):
            with self.subTest(there=len(there)):
                s = Story()
                s.unit({"make": 1, "members": [0, 1, 2, 3]}, 1, 2, whole([[10]]))
                s.unit({"read": {"group": 1, "walk": None, "from": 10, "table": True}}, 3, 4, whole([[0, [], there]]))
                self.expect(s, wanted, *kinds)

    def test_the_number_of_changed_rows(self):
        for changed, wanted, kinds in ((3, "yes", []), (2, "no", ["the number of changed rows is wrong"])):  # The link, and a counter at each end.
            with self.subTest(changed=changed):
                s = Story()
                s.write(1, 10, 11, 1, 2, whole([[10, 1, 0, [[1, 1, 5]], []]], changed))
                self.expect(s, wanted, *kinds)
        s = Story()
        s.unit({"read": {"lists": [12], "names": []}}, 1, 2, whole([[12, 0, 0, [], []]], 1))
        self.expect(s, "no", "the number of changed rows is wrong")

    def test_values_of_another_kind(self):
        """Python thinks that `false` is 0, and that 1.0 is 1."""
        good, kind = '{"rows":[[12,0,0,[[1,1,5]],[]]],"changed":1,"complete":true}', "an answer doesn't have the form that was asked for"
        for old, new, wanted in (("", "", "yes"), ("[12,0,0", "[12,false,0", "no"), ("[1,1,5]", "[1,true,5]", "no"), ("[1,1,5]", "[1,1.0,5]", "no"), ('"changed":1', '"changed":true', "no"),
                                 ("[12,0,0,[[1,1,5]],[]]", "12", "no"), ("[[12,0,0,[[1,1,5]],[]]]", "{}", "no"), ("0,0,", "0,", "no")):
            with self.subTest(new=new):
                s = Story()
                s.write(1, 12, 13, 1, 2, good.replace(old, new) if old else good)
                self.expect(s, wanted, *([kind] if wanted == "no" else []))

    def test_answers_that_the_format_does_not_allow(self):
        good, kind = seen({12: ([1], [])}).replace('"changed":0', '"changed":1'), "an answer that the format doesn't allow"
        for answer, wrong, wanted, kinds in (
                (good, None, "late", []), (good + "\n", None, "late", []), (good + " ", None, "late", []), (good[:-9], None, "no", [kind]), ("", None, "no", [kind]), ("null", None, "no", [kind]),
                (good[:-9], "cut off", "yes", []), ("", "cut off", "yes", []), (None, "it hung up", "yes", []), ('{"error":{"code":"stopping"}}', None, "no", [kind]),
                (refusal("stopping", True, True), None, "no", [kind]), (refusal("unique_clash", maybe_done=True), None, "no", ["an error says why it was refused, and also that it may have happened"])):
            with self.subTest(answer=answer, wrong=wrong):
                s = Story()
                s.write(1, 12, 13, 1, None if answer is None else 2, answer, wrong=wrong)
                s.read(3, 4, {12: ([], [])})
                self.expect(s, wanted, *kinds)

    def test_something_without_an_id_is_never_settled(self):
        for write_id, wanted in (("w", "yes"), (None, "no")):
            with self.subTest(write_id=write_id):
                s = Story()
                s.claim(7, 100, 1, 2, seen({12: ([], [])}))
                s.claim(7, 101, 3, 4, refusal("unique_clash", settled=True), write_id=write_id)
                self.expect(s, wanted, *(["something without a write ID was settled"] if wanted == "no" else []))

    def test_the_last_look_at_everything(self):
        """Without all of it after the last write, nobody would know who got some of the names."""
        lists, looks = [[12, 0, 0, [], []]], ("group", "every_name", "count")
        for left_out in (None, *looks, "too early"):
            with self.subTest(left_out=left_out):
                s = Story()
                s.unit({"make": 1, "members": [2]}, 1, 2, whole([[12]]))
                s.claim(7, 100, 3, 9 if left_out == "too early" else 4, seen({12: ([], [])}))
                for at, (what, read, rows) in enumerate((("group", {"group": 1, "walk": None, "from": 12, "table": True}, [[0, [], lists]]), ("every_name", {"every_name": True}, [[7, 100]]), ("count", {"count": True}, [[0, 0]])), 5):
                    if what != left_out:
                        s.unit({"read": read}, at, at + 0.5, whole(rows))
                found = s.found()
                self.assertEqual(found.problems, [])
                histories.enough({"seconds": 20}, found, {"last looks at everything": 1})
                self.assertEqual({kind for _, kind, _ in found.problems}, set() if left_out is None else {"last looks at everything"})

    def test_circles_of_a_graph(self):
        """Against going from every node to every other one, on random graphs."""
        rng = random.Random(5)
        for _ in range(300):
            n = rng.randint(1, 9)
            out = [[b for b in range(n) if b != a and rng.random() < 0.18] for a in range(n)]
            reach = [{a} for a in range(n)]
            for _ in range(n):
                for a in range(n):
                    reach[a] = reach[a].union(*(reach[b] for b in out[a]))
            wanted = {frozenset(b for b in reach[a] if a in reach[b]) for a in range(n)}
            self.assertEqual({frozenset(g) for g in circular(out)}, {g for g in wanted if len(g) > 1})


class HandWrittenLedger(unittest.TestCase):
    """The ledger's answers, by hand. Each write is [change, sent, answered, ticket it was told], and a ledger is read at the end."""

    PARENT, OTHER, KID, GO = ["parent", 1, 5, 6], ["parent", 2, 7, 8], ["kid", "Child", 1, 9, 1], ["delete parent", 1]

    def expect(self, wanted, entries, *units, clock=None, kinds=()):
        """`units` are (what it does, what it reads, sent, answered, its rows or its refusal). `entries` are the units in the ledger."""
        s = Story("ledger")
        for do, read, sent, answered, got in units:
            answer = got if isinstance(got, str) or got is None else whole(got, 2 + (do[0] not in history_ledger.RESTRUCTURES) if do else 0)
            s.unit({"do": [do] if do else [], "read": read}, sent, answered, answer)
        s.unit({"read": ["ledger"]}, 100, 101, whole([[len(entries) if clock is None else clock, [[n, u] for n, u in enumerate(entries, 1)]]]))
        found = s.found()
        self.assertEqual(verdict(found), wanted, found.problems)
        self.assertEqual({kind for _, kind, _ in found.problems} & set(kinds), set(kinds), found.problems)
        if wanted == "yes":
            self.assertEqual(found.problems, [])

    def test_tickets(self):
        a, b = (self.PARENT, ["n"], 1, 2, [[1]]), (self.OTHER, ["n"], 3, 4, [[2]])
        self.expect("yes", [1, 2], a, b)
        self.expect("no", [2, 1], a, b, kinds=["a write was told another ticket than it has"])
        self.expect("no", [1, 1, 2], a, b, kinds=["a write happened twice"])
        self.expect("no", [1, 2], a, b, clock=3, kinds=["the ledger doesn't run from 1 to the clock"])
        self.expect("no", [1, 2], a, (*b[:4], [[1]]))
        self.expect("late", [1], a, b, kinds=["a saved write is gone"])
        self.expect("no", [2], a, b)
        self.expect("no", [1, 2, 9], a, b, kinds=["a value that nobody sent"])

    def test_tickets_in_real_time(self):
        for sent, wanted in ((3, "late"), (1.5, "yes")):
            self.expect(wanted, [2, 1], (self.PARENT, ["n"], 1, 2, [[2]]), (self.OTHER, ["n"], sent, 4, [[1]]))
            # With no answer, nobody knows when the first one ended.
            self.expect("yes", [2, 1], (self.PARENT, ["n"], 1, None, None), (self.OTHER, ["n"], sent, 4, [[1]]))

    def test_unknown_and_refused(self):
        self.expect("yes", [1], (self.PARENT, ["n"], 1, None, None))
        self.expect("yes", [], (self.PARENT, ["n"], 1, None, None))
        self.expect("no", [1], (self.PARENT, ["n"], 1, 2, refusal("stopping")), kinds=["a write that didn't happen was seen"])

    def test_reads(self):
        parent, tables = (self.PARENT, ["n"], 1, 2, [[1]]), ["tables", False]
        for sent, n, parents, wanted in ((3, 1, [[1, 5, 6]], "yes"), (3, 0, [], "late"), (1.5, 0, [], "yes"), (3, 1, [], "no"), (3, 1, [[1, 6, 5]], "no"), (3, 2, [[1, 5, 6]], "late")):
            with self.subTest(sent=sent, n=n, parents=parents):
                self.expect(wanted, [1], parent, ([], tables, sent, 4, [[n, parents, [], [], [], []]]))

    def test_two_reads_go_one_way(self):
        # The write is still going on. Once someone has seen it, a later read has to see it too.
        for second, wanted in ((0, "late"), (1, "yes")):
            self.expect(wanted, [1], (self.PARENT, ["n"], 1, 9, [[1]]), ([], ["n"], 2, 3, [[1]]), ([], ["n"], 4, 5, [[second]]))

    def test_a_refusal_that_only_the_second_try_can_have_got(self):
        """The parent is there while the first try can run. So it was the second, once the parent had gone, and the one after that waited."""
        s = Story("ledger")

        def do(what, sent, answered, answer, server=1, write_id=None):
            return s.unit({"do": [what], "read": ["n"]}, sent, answered, answer, write_id, server)

        first = do(self.PARENT, 1, 2, whole([[1]], 3))
        unlucky = do(["delete one parent", 1], 2.5, None, None, write_id="w")
        s.ended(1, 4)
        gone = do(self.GO, 5, 6, whole([[2]], 3), 2)
        back = do(self.PARENT, 7, 20, whole([[3]], 3), 2)
        s.again(unlucky, 9, 10, refusal("not_one", settled=True), 2)
        s.unit({"read": ["ledger"]}, 30, 31, whole([[3, [[1, first], [2, gone], [3, back]]]]), server=2)
        self.assertEqual(s.found().problems, [])

    def test_how_often_the_structure_changes(self):
        for restructure, low, high in ((1, 0.04, 0.1), (8, 0.3, 0.42)):
            with self.subTest(restructure=restructure):
                shared, rng = history_ledger.Ledger(restructure), random.Random(1)
                part = sum(shared.change(rng)[0] in history_ledger.RESTRUCTURES for _ in range(3000)) / 3000
                self.assertTrue(low < part < high, part)

    def test_names_are_looked_at_before_anything_runs(self):
        """A field that isn't there is the reason, even if a strict row would also be in the way."""
        before = [(self.PARENT, ["n"], 1, 2, [[1]]), (["kid", "Strict", 1, 9, 1], ["n"], 3, 4, [[2]])]
        for code, wanted in (("unknown_field", "yes"), ("delete_blocked", "no"), ("missing_row", "no")):
            with self.subTest(code=code):
                self.expect(wanted, [1, 2], *before, (self.GO, ["tables", True], 5, 6, refusal(code)))
        # A field that this same request adds is there by the time it's read. One that it drops isn't.
        add, drop = ["add extra", 7], ["drop extra"]
        self.expect("yes", [1, 2], before[0], (add, ["tables", True], 3, 4, [[2, [[1, 5, 6, 7]], [], [], [], []]]))
        self.expect("no", [1], before[0], (add, ["tables", True], 3, 4, refusal("unknown_field")))
        self.expect("yes", [1, 2], before[0], (add, ["n"], 3, 4, [[2]]), (drop, ["tables", True], 5, 6, refusal("unknown_field")))

    def test_a_refused_look_at_the_ledger(self):
        """Nothing can refuse that, and the check has to say so."""
        for read in (["pads", 0], ["ledger"]):
            self.expect("no", [1], (self.PARENT, ["n"], 1, 2, [[1]]), ([], read, 3, 4, refusal("unknown_field")), kinds=["nobody expected unknown_field"])

    def test_a_cascade(self):
        before = [(self.PARENT, ["n"], 1, 2, [[1]]), (self.KID, ["n"], 3, 4, [[2]]), (self.GO, ["n"], 5, 6, [[3]])]
        for children, wanted in (([], "yes"), ([[1, 9, None]], "no"), ([[1, 9, 1]], "no")):
            with self.subTest(children=children):
                self.expect(wanted, [1, 2, 3], *before, ([], ["tables", False], 7, 8, [[3, [], children, [], [], []]]))

    def test_refusals(self):
        parent = (self.PARENT, ["n"], 1, 2, [[1]])
        for do, sent, code, wanted, kinds in ((self.PARENT, 3, "unique_clash", "yes", []), (self.OTHER, 3, "unique_clash", "no", ["an answer fits no state at all"]), (self.KID, 1.5, "not_one", "yes", []),
                                              (self.KID, 3, "not_one", "late", ["an answer fits only another time"]), (["kid", "Child", 1, 9, 2], 3, "unique_clash", "no", ["an answer fits no state at all"])):
            with self.subTest(do=do, sent=sent):
                self.expect(wanted, [1], parent, (do, ["n"], sent, 4, refusal(code)), kinds=kinds)

    @any_time()
    def restructured(self, wanted, do, sent, answered, changes=1, read=("n",), later=None, change=("swap",), over=10, kinds=None):
        """Some changes that go on from 1 to `over`, and a write that's told that the structure keeps changing. `later` is what a read from 20 on sees."""
        first = (["add extra", 1], ["n"], 0.1, 0.2, [[1]])
        units = [(list(change) if change[0] != "parent" else ["parent", n, 5, 6], ["n"], 1, over, [[n + 2]]) for n in range(changes)]
        reads = [([], ["n"], later[0], later[0] + 0.5, [[later[1]]])] if later else []
        kinds = ["the structure didn't keep changing"] if kinds is None and wanted != "yes" else kinds or []
        self.expect(wanted, range(1, changes + 2), first, *units, (do, list(read), sent, answered, refusal("structure_changed")), *reads, kinds=kinds)

    def test_a_structure_that_keeps_changing(self):
        self.restructured("yes", self.PARENT, 2, 3)
        self.restructured("yes", self.PARENT, 2, 3, changes=5)
        self.restructured("no", self.PARENT, 2, 3, changes=0)
        self.restructured("no", self.PARENT, 2, 3, change=("parent",))  # Ordinary writes don't change the structure.
        self.restructured("no", self.PARENT, 11, 12)  # They were all over by then.
        self.restructured("yes", self.PARENT, 9, 12)
        self.restructured("no", self.PARENT, 0.5, 0.9)  # None had begun.

    def test_a_write_that_gives_up_on_the_structure_has_no_time_left(self):
        soon = {"a write gave up on the structure too soon"}
        # The last one got its answer in time, from a server that had ended before that.
        for took, ended, wanted, kinds in ((0.001, None, "no", soon), (29.8, None, "no", soon), (29.95, None, "yes", set()), (31, None, "yes", set()), (31, 31.8, "no", soon)):
            with self.subTest(took=took, ended=ended):
                s = Story("ledger")
                for n in range(1, 6):
                    s.unit({"do": [["swap"]], "read": ["n"]}, 1, 40, whole([[n]], 2))
                s.unit({"do": [self.PARENT], "read": ["n"]}, 2, 2 + took, refusal("structure_changed"))
                if ended:
                    s.ended(1, ended)
                s.unit({"read": ["ledger"]}, 50, 51, whole([[5, [[i, i] for i in range(1, 6)]]]), server=2 if ended else 1)
                self.assertEqual((verdict(found := s.found()), {kind for _, kind, _ in found.problems}), (wanted, kinds), found.problems)

    def test_nobody_looked_at_the_ledger(self):
        for looked, wanted in ((True, "yes"), (False, "no")):
            with self.subTest(looked=looked):
                s = Story("ledger")
                s.unit({"do": [["swap"]], "read": ["n"]}, 1, 2, whole([[1]], 2))
                if looked:
                    s.unit({"read": ["ledger"]}, 9, 10, whole([[1, [[1, 1]]]]))
                self.assertEqual(verdict(found := s.found()), wanted, found.problems)
                self.assertEqual({kind for _, kind, _ in found.problems}, set() if looked else {"nobody looked at the ledger"})

    def test_changes_to_the_structure_are_there_for_later_reads(self):
        """It was told at 3, so by then one had been made, and the first change was another one."""
        for n, wanted, kinds in ((6, "yes", []), (2, "yes", []), (1, "no", None)):
            with self.subTest(n=n):
                self.restructured(wanted, self.PARENT, 2, 3, changes=5, later=(4, n), kinds=kinds)
        self.restructured("yes", self.PARENT, 2, 5, changes=5, later=(4, 1))  # It wasn't over yet.

    @any_time()
    def test_a_structure_that_never_had_the_field(self):
        self.restructured("yes", ["set extra", 1, 9], 2, 3)
        # The first change here takes the field away, and the others don't bring it back.
        first, swaps = (["swap"], ["n"], 0.1, 0.2, [[1]]), [(["swap"], ["n"], 1, 10, [[n]]) for n in range(2, 8)]
        for code, wanted in (("structure_changed", "no"), ("unknown_field", "yes")):
            with self.subTest(code=code):
                self.expect(wanted, range(1, 8), first, *swaps, (["set extra", 1, 9], ["n"], 2, 3, refusal(code)))
        # The field comes and goes. A start needs it, and then another change.
        for n, wanted in ((0, "no"), (1, "yes"), (5, "yes")):
            with self.subTest(n=n):
                units = [((["drop extra"] if i % 2 else ["add extra", 1]), ["n"], 1, 10, [[i + 1]]) for i in range(n + 1)]
                self.expect(wanted, range(1, n + 2), *units, (["set extra", 1, 9], ["n"], 2, 3, refusal("structure_changed")))

    @any_time()
    def test_each_try_that_blames_the_structure(self):
        """It happened in the end, and one try before that was told that the structure keeps changing."""
        for changes, maybe, write_id, wanted, kinds in ((5, True, "w", "yes", []), (1, True, "w", "yes", []), (0, True, "w", "no", ["the structure didn't keep changing"]),
                                                        (5, False, "w", "no", ["a write with an ID was told that it didn't happen, and nobody had looked"]),
                                                        (5, False, None, "yes", []), (5, True, None, "no", ["an error says why it was refused, and also that it may have happened"])):
            with self.subTest(changes=changes, maybe=maybe, write_id=write_id):
                s = Story("ledger")
                for n in range(1, changes + 1):
                    s.unit({"do": [["swap"]], "read": ["n"]}, 1, 10, whole([[n]], 2))
                n = s.unit({"do": [self.PARENT], "read": ["n"]}, 2, 3, refusal("structure_changed", maybe_done=maybe), write_id)
                if write_id:
                    s.again(n, 11, 12, whole([[changes + 1]], 3))
                there = [*range(1, changes + 1), *([n] if write_id else [])]
                s.unit({"read": ["ledger"]}, 20, 21, whole([[len(there), [[i, u] for i, u in enumerate(there, 1)]]]))
                self.assertEqual((verdict(found := s.found()), {kind for _, kind, _ in found.problems}), (wanted, set(kinds)))

    @any_time()
    def test_a_write_that_gave_up_on_the_structure_never_happened(self):
        """With an ID the answer says `maybe_done`, but that's about copies sent before it, and here there are none."""
        for write_id in ("w", None):
            with self.subTest(write_id=write_id):
                s = Story("ledger")
                s.unit({"do": [["swap"]], "read": ["n"]}, 1, 10, whole([[1]], 2))
                s.unit({"do": [self.PARENT], "read": ["n"]}, 2, 3, refusal("structure_changed", maybe_done=write_id is not None), write_id)
                s.unit({"read": ["ledger"]}, 20, 21, whole([[2, [[1, 1], [2, 2]]]]))
                self.assertEqual((verdict(found := s.found()), {kind for _, kind, _ in found.problems}), ("no", {"a write that didn't happen was seen"}), found.problems)

    def test_a_blocked_delete(self):
        # It's only blocked once the last statement has run. Reading a strict row's parent comes before that, and the parent is gone.
        before = [(self.PARENT, ["n"], 1, 2, [[1]]), (["kid", "Strict", 1, 9, 1], ["n"], 3, 4, [[2]])]
        for read, right in ((["n"], "delete_blocked"), (["ends"], "delete_blocked"), (["tables", False], "missing_row")):
            for code in ("delete_blocked", "missing_row"):
                with self.subTest(read=read, code=code):
                    self.expect("yes" if code == right else "no", [1, 2], *before, (self.GO, read, 5, 6, refusal(code, blockers=[("Strict", "parent", 1)] if code == "delete_blocked" else None)))
        self.expect("no", [1], before[0], (self.GO, ["tables", False], 5, 6, refusal("missing_row")), kinds=["an answer fits no state at all"])

    def test_what_blocks_a_delete(self):
        before = [(self.PARENT, ["n"], 1, 2, [[1]]), (["kid", "Loose", 1, 9, 1], ["n"], 3, 4, [[2]]), *((["kid", "Strict", n, 9, 1], ["n"], 3 + 2 * n, 4 + 2 * n, [[2 + n]]) for n in range(1, 6))]
        right = refusal("delete_blocked", blockers=[("Strict", "parent", 5)])
        for answer, wanted in ((right, "yes"), (right.replace('"count":5', '"count":4'), "late"), (right.replace('"count":5', '"count":6'), "no"), (right.replace("Strict", "Loose"), "no"), (right.replace('"parent"', '"size"'), "no"),
                               (right.replace('"hidden_blockers":false', '"hidden_blockers":true'), "no"), (right.replace('"first":["0","1","2"]', '"first":[]'), "no"),
                               (right.replace('"first":["0","1","2"]', '"first":["0","0"]'), "no"), (refusal("delete_blocked"), "no"), (refusal("delete_blocked", blockers=[("Strict", "parent", 5), ("Loose", "parent", 1)]), "no")):
            with self.subTest(answer=answer):
                self.expect(wanted, range(1, 8), *before, (self.GO, ["n"], 20, 21, answer), kinds={"no": ["an answer fits no state at all"], "late": ["an answer fits only another time"], "yes": []}[wanted])

    def test_nothing_runs_between_two_servers(self):
        for (first, second), wanted in ((((3, 4, 0), (5, 6, 1)), "late"), (((3, 4, 0), (5, 7.5, 1)), "yes"), (((1.5, 4, 0), (5, 6, 1)), "yes"), (((3, 4, 1), (5, 6, 1)), "yes")):
            with self.subTest(first=first, second=second):
                s = Story("ledger")
                n = s.unit({"do": [self.PARENT], "read": ["n"]}, 1, None, None, "w")
                s.ended(1, 2)
                for sent, answered, ticket in (first, second):
                    s.unit({"read": ["n"]}, sent, answered, whole([[ticket]]), server=2)
                s.again(n, 7, 8, whole([[1]], 3), 2)
                s.unit({"read": ["ledger"]}, 9, 10, whole([[1, [[1, n]]]]), server=2)
                self.assertEqual(verdict(found := s.found()), wanted, found.problems)

    def test_a_refusal_between_two_servers(self):
        """The same, with a refusal that says that the parent is there. It says no ticket."""
        for (first, second), wanted in ((((3, 4), (5, 6)), "late"), (((3, 4), (5, 7.5)), "yes"), (((1.5, 4), (5, 6)), "yes")):
            with self.subTest(first=first, second=second):
                s = Story("ledger")
                n = s.unit({"do": [self.PARENT], "read": ["n"]}, 1, None, None, "w")
                s.ended(1, 2)
                s.unit({"do": [self.KID], "read": ["n"]}, *first, refusal("not_one"), server=2)
                s.unit({"do": [self.PARENT], "read": ["n"]}, *second, refusal("unique_clash"), server=2)
                s.again(n, 7, 8, whole([[1]], 3), 2)
                s.unit({"read": ["ledger"]}, 9, 10, whole([[1, [[1, n]]]]), server=2)
                self.assertEqual(verdict(found := s.found()), wanted, found.problems)

    def test_the_owner_of_an_id(self):
        """Nobody heard back from the first one, and its ID was used by 3. Nothing can refuse a swap, so it's in the ledger by then.
        A parent can have been refused, but only if there was one with its name."""
        reused = (self.OTHER, ["n"], 2, 3, refusal("write_id_reused"))
        for do, entries, sent, ticket, before, wanted in ((["swap"], [], 4, 0, 0, "no"), (["swap"], [1], 4, 0, 0, "late"), (["swap"], [1], 4, 1, 0, "yes"), (["swap"], [1], 2.5, 0, 0, "yes"),
                                                          (self.PARENT, [], 4, 0, 0, "no"), (self.PARENT, [4], 4, 1, 0.5, "yes"), (self.PARENT, [4], 4, 1, 3.5, "late")):
            with self.subTest(do=do, entries=entries, sent=sent, before=before):
                s = Story("ledger")
                s.unit({"do": [do], "read": ["n"]}, 1, None, None, "w")
                s.unit({"do": [reused[0]], "read": ["n"]}, 2, 3, reused[4], "w")
                s.unit({"read": ["n"]}, sent, 5, whole([[ticket]]))
                if before:
                    s.unit({"do": [self.PARENT], "read": ["n"]}, before, before + 0.3, whole([[1]], 3))
                s.unit({"read": ["ledger"]}, 9, 10, whole([[len(entries), [[i, u] for i, u in enumerate(entries, 1)]]]))
                self.assertEqual(verdict(found := s.found()), wanted, found.problems)

    def test_two_writes_with_one_id(self):
        for entries, wanted in (([1, 2], "no"), ([1], "yes"), ([2], "yes")):
            with self.subTest(entries=entries):
                s = Story("ledger")
                for do in (self.PARENT, self.OTHER):
                    s.unit({"do": [do], "read": ["n"]}, 1, None, None, "w")
                s.unit({"read": ["ledger"]}, 9, 10, whole([[len(entries), [[i, u] for i, u in enumerate(entries, 1)]]]))
                self.assertEqual(verdict(found := s.found()), wanted, found.problems)
                if wanted == "no":
                    self.assertIn((WRONG, "two different writes have one write ID"), found.kinds())

    def test_answers_that_are_not_about_a_write(self):
        parent, tables = (self.PARENT, ["n"], 1, 2, [[1]]), ["tables", False]
        changed, form, nothing = "the number of changed rows is wrong", "an answer doesn't have the form that was asked for", "an answer has no rows, and it always has one"
        for read, answer, wanted, kinds in ((["walk", 1, 1], whole([]), "yes", []), (["walk", 1, 1], whole([], 7), "no", [changed]), (["n"], whole([[1]]), "yes", []), (["n"], whole([[1]], 7), "no", [changed]),
                                            (["n"], whole([[True]]), "no", [form]), (["n"], whole([]), "no", [nothing]), (tables, whole([[1, [[1, 5, 6]], [], [], [], []]]), "yes", []),
                                            (tables, whole([[1, [[1, 5, 6.0]], [], [], [], []]]), "no", [form]), (tables, whole([[1]]), "no", []), (["pads", 1], whole([[1, [[1, 1, pad_of(1, history_ledger.BIG)]]]]), "yes", []),
                                            (["pads", 1], whole([]), "no", [nothing]), (["ledger"], whole([[1, [[1, 1]]]]), "yes", []), (["ledger"], whole([[1, [[1, 99]]]]), "no", ["an answer doesn't match the state it's about, in the ledger"]),
                                            (["ledger"], whole([[1, [[1, 1]]]], 9), "no", [changed])):
            with self.subTest(read=read, answer=answer[:80]):
                self.expect(wanted, [1], parent, ([], read, 3, 4, answer), kinds=kinds)

    def test_a_refusal_because_of_a_write_that_was_lost(self):
        # Whatever a lost write would have explained is a fault. The parent never got a ticket, so nothing had its name.
        self.expect("no", [], (self.PARENT, ["n"], 1, None, None), (self.PARENT, ["n"], 2, 3, refusal("unique_clash")), kinds=["an answer fits no state at all"])

    def test_refusals_go_one_way(self):
        # Two refusals while a parent is added and nobody has heard back: the child had a parent, and later there was none.
        kid = (self.KID, ["n"])
        for first, second, wanted in (("unique_clash", "not_one", "late"), ("not_one", "unique_clash", "yes")):
            with self.subTest(first=first):
                parents = {"unique_clash": self.PARENT, "not_one": self.KID}
                self.expect(wanted, [1], (self.PARENT, ["n"], 1, 9, [[1]]), (parents[first], ["n"], 2, 3, refusal(first)), (parents[second], kid[1], 4, 5, refusal(second)))

    def test_a_write_that_had_to_be_refused(self):
        self.expect("no", [1, 2], (self.PARENT, ["n"], 1, 2, [[1]]), (self.PARENT, ["n"], 3, 4, [[2]]), kinds=["a write went ahead that had to be refused"])

    def test_a_field_that_comes_and_goes(self):
        swap, add = (["swap"], ["n"], 1, 2, [[1]]), ["add extra", 3]
        self.expect("yes", [1], swap, ([], ["tables", True], 3, 4, refusal("unknown_field")))
        self.expect("no", [1], swap, (["drop extra"], ["n"], 3, 4, refusal("field_taken")))
        self.expect("late", [1], (add, ["n"], 1, 2, None), ([], ["tables", True], 3, 4, [[1, [], [], [], [], []]]), ([], ["tables", True], 5, 6, refusal("unknown_field")))

    def test_a_read_of_a_field_that_is_not_there(self):
        # With no parents, nothing in the rows shows that the field was read.
        parent, swap = (self.PARENT, ["n"], 1, 2, [[1]]), (["swap"], ["n"], 1, 2, [[1]])
        for first, parents in ((parent, [[1, 5, 6, 3]]), (parent, [[1, 5, 6, None]]), (swap, [])):
            with self.subTest(parents=parents):
                self.expect("no", [1], first, ([], ["tables", True], 3, 4, [[1, parents, [], [], [], []]]), kinds=["a read went ahead that had to be refused"])


# A pretend database.


class Pretend:
    """The lists of workload 1 in plain Python, written apart from the check. `state` is (list -> [left, came], name -> value)."""

    @staticmethod
    def empty():
        return {}, {}

    @staticmethod
    def copy(state):
        lists, names = state
        return {k: [list(left), list(came)] for k, (left, came) in lists.items()}, dict(names)

    @staticmethod
    def run(state, wants, _unit=None):
        """Does it to `state`, and gives the answer. After a refusal, the state is no good any more."""
        lists, names = state
        if "make" in wants:
            for i in wants["members"]:
                lists[wants["make"] * 10 + i] = [[], []]
            return whole([[wants["make"] * 10 + wants["members"][0]]], len(wants["members"]))
        changed = 0
        if wants.get("claim"):
            name, value = wants["claim"]
            if name in names:
                return refusal("unique_clash")
            names[name] = value
            changed += 1
        for value, a, b, cost in wants.get("links", ()):
            changed += 1 + (a % 10 < 2) + (b % 10 < 2)
            lists[a][0].append((value, b, cost))
            lists[b][1].append((value, a, cost))

        def row(k):
            left, came = lists[k]
            counts = [len(left), len(came)] if k % 10 < 2 else [0, 0]
            return [k, *counts, *[[[value, place, cost] for place, (value, _, cost) in enumerate(side, 1)] for side in (left, came)]]

        read = wants["read"]
        if "lists" in read:
            seen_names = [[[n, names[n]] for n in read["names"] if n in names]] if read["names"] else []
            return whole([row(k) + seen_names for k in read["lists"]], changed)
        if "every_name" in read:
            return whole([[n, names[n]] for n in sorted(names)])
        if "count" in read:
            costs = [cost for left, _ in lists.values() for _, _, cost in left]
            return whole([[len(costs), sum(costs)]])
        inside = [k for k in sorted(lists) if k // 10 == read["group"]]
        links = sorted([value, k, b, place, 1 + [v for v, _, _ in lists[b][1]].index(value), cost, *([pad_of(value)] if read.get("pads") else [])] for k in inside for place, (value, b, cost) in enumerate(lists[k][0], 1))
        beside = [sum(link[5] for link in links), links, [row(k) for k in inside]]
        go = {None: lambda: [[]], 1: lambda: [[[x[0]], x[5], x[2]] for x in links if x[1] == read["from"]],
              2: lambda: [[[x[0], y[0]], x[5] + y[5], y[2]] for x in links for y in links if x[1] == read["from"] and y[1] == x[2] and x != y]}
        if read["walk"] == "reachable":
            near, hops = {read["from"]}, {}
            for n in range(1, len(links) + 1):
                near = {x[2] for x in links if x[1] in near}
                for k in near:
                    hops.setdefault(k, n)
            return whole([[k, n, *beside] for k, n in hops.items()])
        return whole([row + beside for row in go[read["walk"]]()])


class PretendLedger:
    """Workload 2, one request at a time. It uses the model of the check, which SQLite is compared with below."""

    @staticmethod
    def empty():
        return [history_ledger.EMPTY, []]

    @staticmethod
    def copy(state):
        return [state[0], list(state[1])]

    @staticmethod
    def run(state, wants, unit):
        try:
            state[0], changed = history_ledger.after(state[0], wants)
            if wants.get("do"):
                state[1].append(unit)
            n = len(state[1])
            if wants["read"] == ["ledger"]:
                return whole([[n, [[i, u] for i, u in enumerate(state[1], 1)]]])
            if wants["read"][0] == "pads":
                return whole([[n, [[i, u, pad_of(u, history_ledger.BIG)] for i, u in enumerate(state[1], 1) if u % history_ledger.PARTS == wants["read"][1]]]])
            return whole(history_ledger.look(state[0], n, wants["read"]), changed)
        except history_ledger.No as no:
            return refusal(no.code, blockers=no.blockers if no.code == "delete_blocked" else None)


def pretend_history(seed, turns=600, clients=6, workload="lists"):
    """A good history: clients that overlap, repeats, tries with no answer, one ID for two writes, and servers that end."""
    rng = random.Random(seed)
    make, module = histories.WORKLOADS[workload]
    model, shared = MODELS[workload], make()
    state, story, now = model.empty(), Story(workload), 0
    line, order, server, writes = [], itertools.count(), 1, []

    def act(at, do):
        heapq.heappush(line, (at, next(order), do))

    def do(wants, unit):
        nonlocal state
        trial = model.copy(state)
        answer = model.run(trial, wants, unit)
        if not answer.startswith('{"error"'):
            state = trial
        return answer

    def begin(left):
        nonlocal server
        if left <= 0:
            return
        wants = shared.choose(rng)
        sent, pause = now, rng.expovariate(1) * 0.004
        has_id = shared.is_write(wants) and rng.random() < 0.5 or "make" in wants
        write_id, mine, fate, unit = f"w{next(order)}" if has_id else None, server, rng.random(), story.next()

        def ran():
            if mine != server:  # The server ended before it got to this.
                story.unit(wants, sent, None, None, write_id, mine, unit)
                return begin(left - 1)
            answer = do(wants, unit)
            if write_id and answer.startswith('{"error"'):
                answer = answer.replace('"settled":false', '"settled":true')
            back = now + rng.expovariate(1) * 0.004

            def heard():
                if "make" not in wants and fate < 0.05:  # It ran, and the answer was lost.
                    story.unit(wants, sent, None, None, write_id, mine, unit)
                    return begin(left - 1)
                n = story.unit(wants, sent, back, answer, write_id, mine, unit)
                if not answer.startswith('{"error"'):
                    shared.is_there(wants)
                if write_id and fate < 0.5:
                    story.again(n, back + 0.0001, back + 0.0002, answer, mine)
                if write_id and fate > 0.85 and "make" not in wants:
                    story.unit(shared.other_contents(wants, rng), back + 0.0001, back + 0.0003, refusal("write_id_reused"), write_id, mine)
                act(back + 0.0004, lambda: begin(left - 1))

            act(back, heard)

        act(sent + pause, ran)

    def end_server():
        nonlocal server
        story.ended(server, now)
        server += 1

    for wants in shared.set_up():
        n = story.next()
        story.unit(wants, now, now + 0.001, do(wants, n), f"w{next(order)}", number=n)
        shared.is_there(wants)
        now += 0.002
    for c in range(clients):
        act(now + c * 0.0001, lambda: begin(turns // clients))
    for n in range(3):
        act(now + (n + 1) * turns / clients * 0.002, end_server)
    while line:
        now, _, what = heapq.heappop(line)
        what()
    for wants in shared.last_reads():
        now += 0.002
        n = story.next()
        story.unit(wants, now, now + 0.001, do(wants, n), None, server, n)
    return story


MODELS = {"lists": Pretend, "ledger": PretendLedger}


class Sqlite:
    """The tables of workload 2 in SQLite, to compare the model with."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.executescript("""pragma foreign_keys = on;
            create table parent (name integer primary key, red int, blue int);
            create table child (name int unique, size int, parent int not null references parent on delete cascade);
            create table loose (name int unique, size int, parent int references parent on delete set null);
            create table strict_ (name int unique, size int, parent int not null references parent on delete restrict);
            create table tie (value int, cost int, origin int not null references parent on delete cascade, destination int not null references parent on delete cascade)""")

    def table(self, name):
        return "strict_" if name == "Strict" else name.lower()

    def do(self, what, *w):
        """The code if it's refused, or nothing."""
        ask, there = self.db.execute, lambda table, name: self.db.execute(f"select count(*) from {table} where name = ?", (name,)).fetchone()[0] == 1
        try:
            if what == "parent":
                ask("insert into parent (name, red, blue) values (?, ?, ?)", w)
            elif what == "kid":
                if w[3] is not None and not there("parent", w[3]):
                    return "not_one"
                ask(f"insert into {self.table(w[0])} values (?, ?, ?)", w[1:])
            elif what == "tie":
                ask("insert into tie values (?, ?, ?, ?)", w)
            elif what in ("delete parent", "delete one parent"):
                if what == "delete one parent" and not there("parent", w[0]):
                    return "not_one"
                ask("delete from parent where name = ?", w)
            elif what == "delete kid":
                ask(f"delete from {self.table(w[0])} where name = ?", w[1:])
            elif what == "move":
                if not there(self.table(w[0]), w[1]) or not there("parent", w[2]):
                    return "not_one"
                ask(f"update {self.table(w[0])} set parent = ? where name = ?", (w[2], w[1]))
            elif what == "let go":
                ask("update loose set parent = null where name = ?", w)
            elif what == "dearer":
                ask("update tie set cost = cost + ? where origin = ?", (w[1], w[0]))
            elif what == "untie":
                ask("delete from tie where origin = ?", w)
            elif what == "paint":
                ask(f"update parent set {w[0]} = {w[0]} + ? where name = ?", (w[2], w[1]))
            elif what == "set extra":
                ask("update parent set extra = ? where name = ?", (w[1], w[0]))
            elif what == "swap":
                for a, b in (("red", "spare"), ("blue", "red"), ("spare", "blue")):
                    ask(f"alter table parent rename column {a} to {b}")
            elif what == "add extra":
                ask(f"alter table parent add column extra int default {w[0]}")
            else:
                ask("alter table parent drop column extra")
        except sqlite3.IntegrityError as e:
            return "unique_clash" if "UNIQUE" in str(e) else "not_one" if what == "tie" else "delete_blocked"
        except sqlite3.OperationalError as e:
            return "field_taken" if "duplicate column" in str(e) else "unknown_field" if "no such column" in str(e) else str(e)

    def rows(self, text, *given):
        return [list(row) for row in self.db.execute(text, given)]

    def look(self, n, read):
        ties = self.rows("select value, cost, origin, destination from tie order by value")
        kids = [self.rows(f"select name, size, parent from {self.table(t)} order by name") for t in history_ledger.KIDS]
        if read[0] == "tables":
            return [[n, self.rows(f"select name, red, blue{', extra' * read[1]} from parent order by name"), *kids, ties]]
        if read[0] == "ends":
            def of(table, field, name, end="parent"):
                return [x for (x,) in self.rows(f"select {field} from {table} where {end} = ? order by {field}", name)]

            ends = [[p, *(of(self.table(t), "name", p) for t in history_ledger.KIDS), of("tie", "value", p, "origin"), of("tie", "value", p, "destination")] for (p,) in self.rows("select name from parent order by name")]
            return [[n, ends, *self.rows("select (select count(*) from child), (select coalesce(sum(size), 0) from child), (select count(*) from loose where parent is null), "
                                         "(select coalesce(sum(cost), 0) from tie), (select max(value) from tie)")[0]]]
        _, steps, start = read
        beside = [sum(t[1] for t in ties), ties]
        if steps == "reachable":
            rows = self.rows("with recursive r(z, h) as (select destination, 1 from tie where origin = ? union select destination, h + 1 from r join tie on origin = z where h < 9) "
                             "select z, min(h) from r group by z", start)
            return sorted([n, z, h, *beside] for z, h in rows)
        if steps == 1:
            return sorted([n, z, [v], c, *beside] for z, v, c in self.rows("select destination, value, cost from tie where origin = ?", start))
        return sorted([n, z, [v, w], c, *beside] for z, v, w, c in self.rows("select y.destination, x.value, y.value, x.cost + y.cost from tie x join tie y on y.origin = x.destination and y.value != x.value where x.origin = ?", start))


class PretendClock:
    """Stands in for the module `time`. It only goes on when somebody sleeps, so a busy machine changes nothing."""

    def __init__(self):
        self.now = 0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now

    def monotonic_ns(self):
        return int(self.now * S)


class Recording(unittest.TestCase):
    """The part that writes a history down, with stand-ins for the server and for the network."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="hemolith-recording-", dir=os.environ.get("CHECK_FOLDER"))
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.recorder = histories.Recorder(self.folder / "history.jsonl", workload="lists", seed=0, seconds=1)
        self.addCleanup(self.recorder.close)
        self.place = histories.Place(types.SimpleNamespace(starts=1), self.recorder)

    def lines(self):
        self.recorder.file.flush()
        return list(map(json.loads, self.recorder.path.read_text().splitlines()))

    def problems(self):
        return [line["text"] for line in self.lines() if line["what"] == "problem"]

    def client(self, number=1):
        return histories.Someone(number, 7, self.place, history_lists.Lists(), history_lists)

    def read(self, client):
        return client.send(client.want({"read": {"lists": [12], "names": []}}))

    def patch(self, *where, **more):
        patcher = unittest.mock.patch.object(*where, **more)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_numbers_that_make_an_empty_run(self):
        for option in ("--rounds", "--clients", "--seconds", "--log-mb", "--cache-mb", "--restructure"):
            for text in ("0", "-1", *(["nan", "inf"] if option == "--seconds" else [])):
                with self.subTest(option=option, text=text), unittest.mock.patch.object(sys, "argv", ["histories.py", option, text]), contextlib.redirect_stderr(io.StringIO()) as said:
                    with self.assertRaises(SystemExit) as stopped:
                        histories.main()
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertIn("isn't above 0", said.getvalue())
        self.assertEqual(histories.at_least(float, "above 0", lambda n: n > 0)("0.5"), 0.5)

    def test_each_workload_gets_the_same_options(self):
        words = ["--program", "x", "--seconds", "3.5", "--clients", "5", "--seed", "8", "--kills", "2", "--plug", "--slow-ms", "9", "--restructure", "4", "--log-mb", "3", "--cache-mb", "11", "--keep"]
        given = {}
        for name, said in (("both", words), ("one", None)):
            started = unittest.mock.Mock(return_value=types.SimpleNamespace(communicate=lambda: ("",), returncode=0))
            with unittest.mock.patch.object(histories, "run", lambda options, seed: given.__setitem__(name, {**vars(options), "seed": seed}) or True), contextlib.redirect_stdout(io.StringIO()), \
                    unittest.mock.patch.object(sys, "argv", ["histories.py", *(said or passed_on)]), unittest.mock.patch.dict(os.environ, {histories.INSIDE: "1"}):
                histories.main()
            if said:
                with unittest.mock.patch.object(subprocess, "Popen", started):
                    self.assertTrue(histories.run(types.SimpleNamespace(**given[name]), given[name]["seed"]))
                self.assertEqual(started.call_count, 2)
                passed_on = started.call_args.args[0][2:]
        self.assertEqual(given["one"], {**given["both"], "only": "ledger"})

    def test_a_slow_flush(self):
        for plug, slow_ms, slow, env in ((False, 0, None, {}), (True, 0, None, {}), (False, 7, (7, "databases/"), {}), (True, 7, None, {"PLUG_SLOW": "7 /x/data/databases/"})):
            with self.subTest(plug=plug, slow_ms=slow_ms), unittest.mock.patch.object(histories, "Real") as real:
                real.return_value = types.SimpleNamespace(env={}, data=Path("/x/data"))
                made = histories.set_up("p", types.SimpleNamespace(plug=plug, slow_ms=slow_ms, log_mb=1, cache_mb=8))
                self.assertEqual((made.env, real.call_args.kwargs["plug"], real.call_args.kwargs["slow"]), (env, plug, slow))

    def test_how_a_server_ended(self):
        """Each ending has to be ours. This server is a small script, and `Real` and its log are the usual ones."""
        waits, gone, tough = 'trap "exit 0" TERM; echo; while :; do sleep 0.01; done', "echo; exit 42", 'trap "exit 9" TERM; echo; while :; do sleep 0.01; done'
        for how, script, log, is_right in (("killed", waits, "", True), ("unplugged", waits, "", True), ("stopped", waits, "Stopped\n", True), ("killed", gone, "", False), ("unplugged", gone, "", False),
                                           ("stopped", gone, "Stopped\n", False), ("killed", "echo; exit 0", "", False), ("stopped", "echo; exit 0", "Stopped\n", False), ("stopped", tough, "Stopped\n", False),
                                           ("stopped", waits, "Stopping\n", False), ("killed", "echo; kill -TERM $$", "", False),
                                           ("stopped", waits, "Stopped\nStopping\n", False), ("stopped", waits, "Stopped", False)):
            with self.subTest(how=how, script=script, log=log):
                real, before = histories.Real.__new__(histories.Real), self.recorder.problems
                real.data, real.starts, real.log_path, real.plug = self.folder, 1, self.folder / "log", None
                real.log_path.write_text(log)
                real.process = subprocess.Popen(["sh", "-c", script], stdout=subprocess.PIPE)
                real.process.stdout.readline()
                if script not in (waits, tough):
                    real.process.wait()
                histories.Place(real, self.recorder).end(how, random.Random(7))
                real.process.stdout.close()
                self.assertEqual(self.recorder.problems == before, is_right, self.problems())
        # It can also fall over after we've looked and before the signal gets there. Then only its status says so.
        for how in ("killed", "unplugged"):
            with self.subTest(how=how):
                before, real.process, real.alive = self.recorder.problems, subprocess.Popen(["sh", "-c", "exit 42"]), lambda: True
                real.process.wait()
                histories.Place(real, self.recorder).end(how, random.Random(7))
                self.assertGreater(self.recorder.problems, before)

    def wire(self, client, answer, number=1, at_read=lambda: None, named=True, at_response=lambda: None):
        """Gives a client a connection to a pretend server that always says this. Gives back when it really sent and heard."""
        times = types.SimpleNamespace(sent=None, answered=None)

        class Answer:
            status = 200

            def __init__(self, name):
                self.headers, self.name = self, name

            def get_all(self, _):
                return [self.name] if named else None

            def getheader(self, _):
                return None

            def read(self):
                at_read()
                times.answered = time.monotonic_ns()
                return answer.encode()

        class Http:
            sock, timeout = True, 90

            def request(self, _method, _path, _body, headers):
                times.sent, self.name = time.monotonic_ns(), headers.get("Hemolith-Request")

            def getresponse(self):
                at_response()
                return Answer(self.name)

            def close(self):
                self.sock = None

        connection = histories.Real.client(types.SimpleNamespace(port=1, passwords={"ann": "x"}, look=lambda: "It's fine."))
        connection.http, connection.number = histories.Timed(Http()), number
        client.connections[0] = connection
        return times

    def test_an_answer_without_a_name_settles_nothing(self):
        """The server said that it's stopping before it had read whose request it was. The write is there, and that's allowed."""
        for named, went, wanted in ((True, "nothing", "no"), (False, "maybe", "yes")):
            with self.subTest(named=named):
                self.setUp()
                writer, reader = self.client(1), self.client(2)
                self.wire(writer, refusal("stopping"), named=named), self.wire(reader, seen({12: ([1], [1])}))
                self.assertEqual(writer.send(writer.want({"links": [[1, 12, 12, 5]], "read": {"lists": [12], "names": []}})), went)
                self.read(reader)
                self.assertEqual((verdict(histories.judge(History(self.lines()))), self.recorder.tally["tries with no whole answer"]), (wanted, int(not named)))

    def test_a_server_that_never_got_to_be_up_has_no_moves(self):
        """The log goes on to its other file once. Then two servers are ended while they're starting."""
        folder = self.folder / "databases" / "1"
        folder.mkdir(parents=True)
        for name in ("log0", "log1", "data"):
            (folder / name).write_text("x")

        def touch(name, at):
            os.utime(folder / name, (at, at))

        server = types.SimpleNamespace(starts=0, data=self.folder, process=types.SimpleNamespace(returncode=-9), find_port=lambda: 1, alive=lambda: True, log=lambda: "", stop=lambda *_, **__: None, odd_lines=list)
        server.begin = lambda: setattr(server, "starts", server.starts + 1)
        self.place.server, rng = server, random.Random(1)
        touch("log0", 100), touch("log1", 50)
        self.place.start()
        touch("log1", 200)
        self.place.watch_the_log()
        self.place.end("killed", rng)
        for _ in range(2):
            self.place.began()
            self.place.end("killed", rng)
        self.assertEqual([line["moves"] for line in self.lines() if line.get("did") == "ended"], [1, 0, 0])
        self.assertEqual((self.recorder.tally[histories.MOVES], self.problems()), (1, []))

    def test_times_are_those_of_the_request(self):
        """Another client reads after the write's last byte is in, and before its client has looked at the answer. It has missed the write."""
        for saw, wanted in (([], "late"), ([1], "yes")):
            with self.subTest(saw=saw):
                self.setUp()
                writer, reader = self.client(1), self.client(2)
                wrote, read = self.wire(writer, seen({12: ([1], [1])}).replace('"changed":0', '"changed":1')), self.wire(reader, seen({12: (saw, saw)}))
                look = client_module.check_marks

                def look_slowly(*given):
                    client_module.check_marks = look
                    self.read(reader)
                    look(*given)

                self.addCleanup(setattr, client_module, "check_marks", look)
                client_module.check_marks = look_slowly
                writer.send(writer.want({"links": [[1, 12, 12, 5]], "read": {"lists": [12], "names": []}}))
                self.assertLess(wrote.answered, read.sent)
                (line, _) = sorted((line for line in self.lines() if line["what"] == "try"), key=lambda line: line["sent"])
                self.assertTrue(line["sent"] <= wrote.sent and wrote.answered <= line["answered"], (line, wrote))
                self.assertEqual(verdict(histories.judge(History(self.lines()))), wanted)

    def test_a_request_belongs_to_the_server_of_its_connection(self):
        """The server is started again while a client is about to hang up. The write can't have run on the new one."""
        for later, wanted in (([1], "late"), ([], "yes")):
            with self.subTest(later=later):
                self.setUp()
                writer, readers = self.client(1), [self.client(2), self.client(3)]
                self.wire(writer, "")
                for reader, saw in zip(readers, ([], later)):
                    self.wire(reader, seen({12: (saw, saw)}), number=2)
                pause = time.sleep

                def restart(_):
                    self.recorder.write(what="server", did="ended", how="killed", server=1, at=time.monotonic_ns())
                    self.place.server.starts = 2

                with unittest.mock.patch.object(time, "sleep", restart):
                    writer.send(writer.want({"links": [[1, 12, 12, 5]], "read": {"lists": [12], "names": []}}), hang_up=0.01)
                pause(0.001)
                for reader in readers:
                    self.read(reader)
                self.assertEqual([line["server"] for line in self.lines() if line["what"] == "try"], [1, 2, 2])
                self.assertEqual(verdict(histories.judge(History(self.lines()))), wanted)

    def test_a_connection_that_a_restart_came_between(self):
        """The port can belong to the next server by the time the connection is there."""
        made, server = [], self.place.server

        def client(timeout):
            def connect():
                if len(made) == 1:
                    server.starts += 1
                elif len(made) == 2:
                    self.place.up.clear()  # It's on its way out, and nobody has started the next one yet.
                    threading.Timer(0.05, self.place.up.set).start()

            made.append(unittest.mock.Mock(http=unittest.mock.Mock(sock=True, timeout=timeout)))
            made[-1].http.connect = connect
            return made[-1]

        server.client = client
        self.place.up.set()
        self.assertIs(self.client().connect(0), made[2])
        self.assertEqual((made[2].number, [c.close.called for c in made]), (2, [True, True, False]))

    def test_nobody_waits_for_a_connection_for_ever(self):
        self.patch(histories, "PATIENCE", 0.05)
        self.place.server.client = lambda timeout: unittest.mock.Mock(http=unittest.mock.Mock(connect=unittest.mock.Mock(side_effect=ConnectionRefusedError())))
        for is_up in (True, False):
            with self.subTest(is_up=is_up), self.assertRaisesRegex(RuntimeError, "Nobody could connect"):
                self.place.up.set() if is_up else self.place.up.clear()
                self.client().connect(0)

    def test_whatever_stops_a_client_is_a_problem(self):
        for error in (None, RuntimeError("test"), SystemExit(7), KeyboardInterrupt(), histories.Lost()):
            with self.subTest(error=error):
                client, before = self.client(), len(self.lines())
                self.place.over.clear()

                def turn():
                    self.place.over.set()
                    if error:
                        raise error

                client.turn = turn
                client.run()
                said = self.lines()[before:]
                # If the server is lost, then that has been written down already, by whoever noticed.
                self.assertEqual([line["what"] for line in said], ["client"] if error is None else [] if isinstance(error, histories.Lost) else ["problem"])

    def test_whatever_stops_the_second_of_two_is_a_problem(self):
        for error in (None, RuntimeError("test"), SystemExit(7)):
            with self.subTest(error=error):
                client, before = self.client(), self.recorder.problems

                def send(unit, which=0):
                    if which and error:
                        raise error

                client.connect, client.send = lambda which: None, send
                client.turn = lambda: (self.place.over.set(), client.both(None, None))
                self.place.over.clear()
                client.run()
                self.assertEqual(self.recorder.problems - before, error is not None)

    def test_running_out_of_time_is_always_a_problem(self):
        def fail(error):
            raise error

        client = self.client()
        self.wire(client, "", at_response=lambda: fail(TimeoutError()))
        self.read(client)
        self.assertEqual(len(self.problems()), 1)
        for error, looked, is_problem in ((TimeoutError(), None, True), (TimeoutError(), FileNotFoundError("/proc/1/task"), True), (TimeoutError(), RuntimeError("it broke"), True), (ConnectionResetError(), None, False)):
            with self.subTest(error=error, looked=looked):
                self.setUp()
                client = self.client()
                self.wire(client, "", at_read=lambda: fail(error))
                client.connections[0].server = types.SimpleNamespace(look=lambda: fail(looked) if looked else "It's fine.")
                try:
                    self.read(client)
                except RuntimeError:
                    pass
                self.assertEqual(bool(self.problems()), is_problem)
                self.assertEqual([line["answered"] for line in self.lines() if line["what"] == "try"], [None])

    def test_an_answer_that_was_cut_off(self):
        """What had come by then is kept, with the time, because the rows can end with an error."""
        def cut():
            raise http.client.IncompleteRead(b'{"rows":[')

        client = self.client()
        self.wire(client, "", at_read=cut)
        self.assertEqual(self.read(client), "maybe")
        (line,) = [line for line in self.lines() if line["what"] == "try"]
        self.assertEqual((line["answer"], line["wrong"], line["answered"] > line["sent"]), ('{"rows":[', "cut off", True))

    def test_an_answer_that_was_cut_off_and_has_no_name(self):
        """It can't settle anything either, whatever the error at its end says."""
        def cut():
            raise http.client.IncompleteRead(b'{"rows":[],"error":{"code":"stopping","message":"","settled":false,"maybe_done":false}}')

        for named, wanted in ((True, "nothing"), (False, "maybe")):
            with self.subTest(named=named):
                client = self.client()
                self.wire(client, "", at_read=cut, named=named)
                self.assertEqual(self.read(client), wanted)

    def test_each_request_has_its_own_times_and_answer(self):
        """The second one on the same connection gets nothing. It mustn't look as if it had the first one's answer."""
        def fail():
            if len(said) == 1:
                raise ConnectionResetError
            said.append(1)

        said, client = [], self.client()
        self.wire(client, seen({12: ([], [])}), at_response=fail)
        self.assertEqual([self.read(client), self.read(client)], ["whole", "maybe"])
        first, second = (line for line in self.lines() if line["what"] == "try")
        self.assertEqual((second["answer"], second["answered"], second["status"]), (None, None, None))
        self.assertGreater(second["sent"], first["answered"])

    def test_an_answer_that_the_client_does_not_take_is_a_problem(self):
        client = self.client()
        self.wire(client, refusal("stopping", settled=True, maybe_done=True))
        self.read(client)
        self.assertEqual(len(self.problems()), 1)

    def test_a_disk_that_was_full_for_a_while(self):
        """Two lines can't be written, and then there's room again. The history looks fine, so the run itself has to say so."""
        class Full:
            left = 2

            def __init__(self, file):
                self.file = file

            def __getattr__(self, name):
                return getattr(self.file, name)

            def write(self, text):
                if self.left:
                    self.left -= 1
                    raise OSError(28, "No space left on device")
                return self.file.write(text)

        self.recorder.file, client = Full(self.recorder.file), self.client()
        with self.assertRaises(OSError):
            self.recorder.write(what="try")
        self.assertEqual(self.recorder.problems, 1)
        self.recorder.file.left, self.recorder.problems = 2, 0
        client.turn = lambda: self.recorder.write(what="try")
        with contextlib.redirect_stdout(io.StringIO()):
            client.run()
        self.assertEqual(self.problems(), [])
        self.assertGreater(self.recorder.problems, 0)
        with contextlib.redirect_stdout(io.StringIO()) as said, unittest.mock.patch.object(self.recorder, "file", io.StringIO()) as file:
            before = self.recorder.problems
            file.close = lambda: io.StringIO.close(file) or (_ for _ in ()).throw(OSError(28, "No space left on device"))
            self.recorder.close()
            self.assertEqual((self.recorder.problems - before, "No space left" in said.getvalue()), (1, True))
        given = types.SimpleNamespace(only="lists", program=None, keep=True)
        for problems in (0, 1):
            with self.subTest(problems=problems), contextlib.redirect_stdout(io.StringIO()), unittest.mock.patch.object(histories, "check_folder", lambda: self.folder), \
                    unittest.mock.patch.object(histories, "enough"), unittest.mock.patch.object(histories, "record", lambda _program, _name, path, _given, _seed: pretend_history(1).write_to(path) and problems):
                self.assertEqual(histories.run(given, 1), not problems)

    def test_a_recording_that_was_cut_short(self):
        for workload in MODELS:
            path = pretend_history(1, workload=workload).write_to(self.folder / f"{workload}.jsonl", clients=3)
            lines = path.read_text().splitlines(keepends=True)
            last_try = max(i for i, line in enumerate(lines) if '"what": "try"' in line)
            for left, kinds in ((lines, set()), (lines[:-1], {"the recording"}), (lines[:-2], {"the recording", "clients that finished"}), (lines[:last_try] + lines[last_try + 1:], {"the recording"}),
                                ([line for line in lines if '"client": 2, "at"' not in line], {"the recording", "clients that finished"})):
                with self.subTest(workload=workload, left=len(left)):
                    path.write_text("".join(left))
                    _, found = histories.read_and_judge(path)
                    self.assertEqual({kind for verdict, kind, _ in found.problems if verdict == TOO_LITTLE}, kinds)
                    if left is lines:
                        self.assertEqual(found.problems, [])

    def test_every_client_has_to_do_something(self):
        story = pretend_history(1)
        lines = list(map(json.loads, story.write_to(self.folder / "history.jsonl", clients=3).read_text().splitlines()))
        for line in lines:
            if line["what"] == "try" and line["client"] == 2:
                line["client"] = 0  # That one only sets up, and has the last look.
        path = self.folder / "idle.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        self.assertEqual(histories.read_and_judge(path)[1].kinds(), {(TOO_LITTLE, "clients that did something")})

    def test_what_a_run_rests_on(self):
        """The numbers, for a small history where they're clear."""
        s = Story()
        first, second = s.write(1, 12, 12, 1, 2, {12: ([1], [1])}, write_id="v"), s.write(2, 12, 12, 3, None, None, write_id="w")
        s.again(first, 3, 4, seen({12: ([1], [1])}))
        for server, up in ((1, True), (2, False), (3, True)):
            s.lines += [{"what": "server", "did": "began", "server": server, "at": 5 * S}] + [{"what": "server", "did": "up", "server": server, "at": 5 * S}] * up
            s.ended(server, 5 + server / 10)
        s.again(first, 7, 8, seen({12: ([1], [1])}), 3)
        s.again(second, 7, 8, seen({12: ([1, 2], [1, 2])}), 3)
        s.read(9, 13, {12: ([1, 2], [1, 2])}, server=3)
        counts = s.found().counts
        self.assertEqual(counts["seconds that anyone waited at most"], 4)
        self.assertEqual({k: counts[k] for k in ("units", "units that happened", "units that overlapped an earlier one", "repeats that got the first answer again", "tries with no whole answer", histories.FROM_LATER, histories.CUT_SHORT)},
                         {"units": 3, "units that happened": 3, "units that overlapped an earlier one": 0, "repeats that got the first answer again": 2, "tries with no whole answer": 1, histories.FROM_LATER: 1, histories.CUT_SHORT: 1})

    def test_what_a_run_has_to_have(self):
        """One less than it needs is too little. Two of the endings are ordinary ones, after the clients are done."""
        full = {"servers that were killed": 3, "servers that were stopped": 2, histories.MOVES: 3, histories.CUT_SHORT: 2, histories.FROM_LATER: 5, histories.HARD: 1, "units that happened": 7}
        for less, wanted in ((None, set()), ("servers that were killed", {"ends"}), (histories.MOVES, {histories.MOVES}), (histories.CUT_SHORT, {histories.CUT_SHORT}), (histories.FROM_LATER, {histories.FROM_LATER}), (histories.HARD, {histories.HARD}), ("units that happened", {"units that happened"})):
            with self.subTest(less=less):
                found = Found()
                found.counts.update({**full, "units": 7})
                if less:
                    found.counts[less] -= 1
                histories.enough({"seconds": 20, "kills": 9, "log_mb": 1}, found, {"units that happened": 7})
                self.assertEqual({kind for _, kind, _ in found.problems}, wanted)

    def test_what_a_run_of_postgres_has_to_have(self):
        """Nobody walks there, sends a write twice or kills anything, so `check` can't ask for that."""
        for less in (None, *history_postgres.LEAST):
            with self.subTest(less=less):
                found = Found()
                found.counts.update({**history_postgres.LEAST, "units": 300})
                if less:
                    found.counts[less] -= 1
                histories.enough({"seconds": 8, "level": "serializable"}, found, history_lists.NEEDS)
                self.assertEqual({kind for _, kind, _ in found.problems}, {less} - {None})

    def pace(self, kills=0, fills=lambda at: True, needs=None, died=False):
        """A run of 20 seconds, by a pretend clock. Gives back how long it went on, how much of that was extra, and each ending: when that
        was, and whether the log had filled. `fills` says whether it has, that many seconds after the start."""
        clock, ends, up_since = PretendClock(), [], [0]
        self.recorder.tally.clear()
        self.recorder.extra, self.recorder.waited_for = 0, []

        def watch():
            if not self.place.moves and fills(clock.now - up_since[0]):
                self.place.moves += 1
                self.recorder.tally[histories.MOVES] += 1

        def start():
            self.place.moves, up_since[0] = 0, clock.now

        start()
        self.place.is_lost = False
        self.place.watch_the_log, self.place.start = watch, start
        began, self.cut_short = [0], []  # when the last server began, and how long after that each one was ended that never got to be up

        def begin():
            up_since[0], began[0] = None, clock.now

        def end(*_):
            if up_since[0] is None:
                self.cut_short.append(clock.now - began[0])
            else:
                ends.append((clock.now, self.place.moves))

        self.place.began, self.place.end = begin, end
        self.place.server.alive, self.place.server.process, self.place.server.log = lambda: not died, types.SimpleNamespace(returncode=1), lambda: ""
        with unittest.mock.patch.object(histories, "time", clock):
            histories.break_now_and_then(self.place, self.recorder, random.Random(3), types.SimpleNamespace(seconds=20, plug=False), kills, {histories.MOVES: 1} if needs is None else needs)
        return clock.now, self.recorder.extra, ends

    def test_a_slow_disk_makes_a_run_longer(self):
        for fills, wanted in ((lambda at: True, 20), (lambda at: at > 35, 35), (lambda at: False, 60)):
            took, extra, _ = self.pace(fills=fills)
            self.assertAlmostEqual(took, wanted, delta=0.05)
            self.assertAlmostEqual(extra, wanted - 20, delta=0.05)
            self.assertEqual((extra > 0, self.recorder.waited_for), (wanted > 20, [histories.MOVES] if wanted > 20 else []))
        # What can't be counted on the way is nothing to wait for. Neither is a server that has gone.
        self.assertAlmostEqual(self.pace(needs={"units that overlapped an earlier one": 5})[0], 20, delta=0.05)
        self.assertAlmostEqual(self.pace(needs={"units that happened": 5})[0], 60, delta=0.05)
        self.assertLess(self.pace(needs={"units that happened": 5}, died=True)[0], 1)
        self.assertTrue(self.place.is_lost)

    def test_a_start_is_cut_short_anywhere_in_it(self):
        """The last part of it too, however long that takes. Only a very slow one isn't waited for."""
        for took, longest in ((0.1, 0.1), (1, 1), (100, 3)):
            with self.subTest(took=took):
                self.place.took = took
                self.pace(kills=60)
                self.assertGreater(len(self.cut_short), 10)
                self.assertLess(min(self.cut_short), longest * 0.3)
                self.assertGreater(max(self.cut_short), longest * 0.7)
                self.assertLessEqual(max(self.cut_short), longest + 0.001)

    def test_how_long_a_start_takes_is_measured(self):
        clock, ports = PretendClock(), iter((None, None, 1))
        self.place.server = types.SimpleNamespace(starts=1, begin=lambda: clock.sleep(0.4), find_port=lambda: clock.sleep(0.5) or next(ports), alive=lambda: True, data=self.folder)
        with unittest.mock.patch.object(histories, "time", clock), unittest.mock.patch.object(self.place, "watch_the_log"):
            self.place.start()
        self.assertAlmostEqual(self.place.took, 1.5, delta=0.02)

    def run_with(self, plug=False, kills=6, last="whole", odd=(), up_when=lambda: 1, seed=5):
        """`record`, with a pretend server, no clients and one last read. Gives back its problems, its lines and how each server was ended."""
        clock, hows, gone, folder = PretendClock(), [], [], self.folder / "databases" / "1"
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("log0", "log1", "data"):
            (folder / name).write_text("x")

        class Server:
            starts, data, process, port = 0, self.folder, types.SimpleNamespace(returncode=None), None

            def begin(self):
                self.starts += 1
                self.process.returncode = None

            def end(self, how, code):
                hows.append(how)
                clock.sleep(1)  # It takes a while to go, and it can still do things.
                self.process.returncode = code
                gone.append(clock.monotonic_ns())

            def stop(self, how=signal.SIGTERM, timeout=60):
                self.end(how.name, 0 if how == signal.SIGTERM else -9)

            def pull_plug(self, _):
                self.end("plug", -9)

        server, path = Server(), self.folder / "run.jsonl"
        server.alive, server.log, server.odd_lines, server.find_port = lambda: True, lambda: "Stopped\n", lambda: list(odd), up_when
        server.client = lambda timeout: unittest.mock.Mock()
        workload = types.SimpleNamespace(structure="", set_up=lambda: [], last_reads=lambda: [{"read": {"count": True}}])

        @contextlib.contextmanager
        def set_up(*_):
            yield server

        given = types.SimpleNamespace(seconds=20, clients=0, kills=kills, plug=plug, slow_ms=0, restructure=1, log_mb=1, cache_mb=8)
        with unittest.mock.patch.object(histories, "time", clock), unittest.mock.patch.object(histories, "set_up", set_up), unittest.mock.patch.object(histories, "needs_of", lambda *_: {}), \
                unittest.mock.patch.dict(histories.WORKLOADS, lists=(lambda: workload, history_lists)), unittest.mock.patch.object(histories.Someone, "send", lambda *_, **__: last):
            problems = histories.record("p", "lists", path, given, seed)
        lines = list(map(json.loads, path.read_text().splitlines()))
        ended = [line for line in lines if line.get("did") == "ended"]
        self.assertEqual([line["how"] for line in ended], [{"plug": "unplugged", "SIGKILL": "killed", "SIGTERM": "stopped"}[how] for how in hows])
        self.assertTrue(all(line["at"] >= at for line, at in zip(ended, gone, strict=True)), "Until it has gone, it can still save something.")
        return problems, lines, hows

    def test_how_servers_are_ended_in_a_run(self):
        """With --plug every hard ending is a power cut, and without it none is. The first one is hard. The last two are clean stops."""
        for plug, hard in ((False, "SIGKILL"), (True, "plug")):
            for kills, seed in ((1, 5), *((6, seed) for seed in range(8))):
                with self.subTest(plug=plug, kills=kills, seed=seed):
                    problems, _, hows = self.run_with(plug, kills, seed=seed)
                    self.assertEqual((problems, hows[0], hows[-2:], set(hows)), (0, hard, ["SIGTERM"] * 2, {hard, "SIGTERM"}))
                    self.assertGreaterEqual(len(hows), kills + 2)

    def test_what_a_run_must_not_overlook(self):
        # Two servers are stopped in a run without kills, and each has the odd line in its log.
        for given, wanted in (({}, 0), ({"last": "maybe"}, 1), ({"odd": ["something odd"]}, 2)):
            with self.subTest(given=given):
                self.assertEqual(self.run_with(kills=0, **given)[0], wanted)

    def test_a_server_that_got_up_just_before_its_end(self):
        """It's one that was up, even if nobody had looked yet."""
        server = types.SimpleNamespace(starts=1, begin=lambda: None, alive=lambda: True, log=lambda: "", stop=lambda *_, **__: None, odd_lines=list, data=self.folder, process=types.SimpleNamespace(returncode=-9))
        self.place.server = server
        for port, dids in ((None, ["began", "ended"]), (7, ["began", "up", "ended"])):
            with self.subTest(port=port):
                before, cut_short, hard = len(self.lines()), self.recorder.tally[histories.CUT_SHORT], self.recorder.tally[histories.HARD]
                server.find_port = lambda: port
                self.place.began()
                self.place.end("killed", random.Random(1))
                self.assertEqual([line["did"] for line in self.lines()[before:]], dids)
                self.assertEqual((self.recorder.tally[histories.CUT_SHORT] - cut_short, self.recorder.tally[histories.HARD] - hard), (int(port is None), int(port is not None)))

    def test_a_client_that_never_gets_its_answer_is_a_problem(self):
        for tries, wanted in ((3, 0), (99, 1)):
            with self.subTest(tries=tries):
                client, before = self.client(), len(self.problems())
                unit, sent = client.want({"read": {"lists": [12], "names": []}}, "w"), []

                def send(unit, *_, **__):
                    sent.append(1)
                    unit.went = "whole" if len(sent) == tries else "maybe"

                client.send, client.unanswered = send, [unit]
                self.place.over.set()
                with unittest.mock.patch.object(histories, "time", PretendClock()):
                    client.run()
                self.assertEqual(len(self.problems()) - before, wanted)

    def test_a_problem_makes_the_command_fail(self):
        """From the check of a history up to the exit code."""
        good, bad = pretend_history(1).write_to(self.folder / "good.jsonl", clients=3), pretend_history(1)
        bad.read(2000, 2001, {12: ([], [])}), bad.write(999_999, 12, 12, 2002, 2003, {12: ([], [])})
        bad = bad.write_to(self.folder / "bad.jsonl", clients=3)
        given = types.SimpleNamespace(only="lists", program=None, keep=True)

        def main(*words):
            with unittest.mock.patch.object(sys, "argv", ["histories.py", *map(str, words)]), contextlib.redirect_stdout(io.StringIO()), unittest.mock.patch.dict(os.environ, {histories.INSIDE: "1"}):
                try:
                    histories.main()
                except SystemExit as e:
                    return bool(e.code)
            return False

        with unittest.mock.patch.object(history_lists, "NEEDS", {}):
            for path, fails in ((good, False), (bad, True)):
                with self.subTest(path=path.name):
                    self.assertEqual(main("check", path), fails)
                    with contextlib.redirect_stdout(io.StringIO()), unittest.mock.patch.object(histories, "check_folder", lambda: self.folder), \
                            unittest.mock.patch.object(histories, "record", lambda _program, _name, to, _given, _seed: to.write_text(path.read_text()) and 0):
                        self.assertEqual(histories.run(given, 1), not fails)
        with unittest.mock.patch.object(history_lists, "NEEDS", {"walks": 10 ** 9}):
            self.assertTrue(main("check", good))  # It's sound, and it isn't enough.
        for rounds in ((True, True), (False, True), (True, False)):
            with self.subTest(rounds=rounds), unittest.mock.patch.object(histories, "run", unittest.mock.Mock(side_effect=rounds)):
                self.assertEqual(main("--program", "x", "--rounds", 2), not all(rounds))
        both = types.SimpleNamespace(only=None, program="x", seconds=1, clients=1, log_mb=1, cache_mb=8, slow_ms=0, restructure=1, kills=None, plug=False, keep=False)
        for codes in ((0, 0), (1, 0), (0, 1)):
            with self.subTest(codes=codes), contextlib.redirect_stdout(io.StringIO()), unittest.mock.patch.object(subprocess, "Popen", side_effect=[types.SimpleNamespace(communicate=lambda: ("",), returncode=code) for code in codes]):
                self.assertEqual(histories.run(both, 1), not any(codes))

    def test_a_longer_run_says_so(self):
        for number, (fills, wanted) in enumerate(((lambda at: True, ""), (lambda at: at > 35, f"went on for 15 s after their 20 s, until the run had enough of these: {histories.MOVES}."))):
            self.recorder = histories.Recorder(self.folder / f"{number}.jsonl", workload="lists", seed=0, seconds=20, clients=1)
            self.addCleanup(self.recorder.close)
            self.pace(fills=fills)
            self.recorder.finish()
            self.recorder.close()
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                histories.check_file(self.recorder.path)
            self.assertEqual("The clients went on" in said.getvalue(), bool(wanted))
            self.assertIn(wanted, said.getvalue())

    def test_a_server_can_fill_its_log_in_the_extra_time(self):
        """A log takes 6 s to fill, and there's an ending every 2 s. After the first 20 s, each server lives until its log has filled."""
        took, _, ends = self.pace(kills=10, fills=lambda at: at > 6, needs={histories.MOVES: 4})
        late = [moves for at, moves in ends if at > 26]
        self.assertGreaterEqual(self.recorder.tally[histories.MOVES], 4)
        self.assertLess(took, 60)
        self.assertTrue(late and 0 not in late, ends)

    def test_what_a_run_counts_on_the_way(self):
        """The names are those that the check uses, and the numbers are the same."""
        for name, (make, module) in histories.WORKLOADS.items():
            with self.subTest(name=name):
                story, tally = pretend_history(4, workload=name), histories.Recorder(self.folder / "tally.jsonl")
                units = {}
                for line in sorted((line for line in story.lines if line["what"] == "try"), key=lambda line: line["answered"] or 10 ** 18):
                    unit = units.setdefault(line["unit"], types.SimpleNamespace(wants=line["wants"], module=module, first_server=None, went=None))
                    went, error = histories.how_it_went(line["answer"])
                    tally.count(unit, went, error, line["server"])
                    unit.went = went
                tally.close()
                counts = story.found().counts
                there = module.NEEDS.keys() - histories.NOT_COUNTED
                self.assertGreater(len(there), 5)
                for what in there | {histories.FROM_LATER}:
                    # The check also knows about writes that nobody heard back from, if someone saw them.
                    more = sum(counts[k] for k in ("units with no answer that someone saw",)) if what in ("units that happened", "links added", "changes to the structure", "walks") else 0
                    self.assertTrue(counts[what] - 4 * more <= tally.tally[what] <= counts[what], f"{what}: {tally.tally[what]} on the way, and {counts[what]} in the check, with {more} seen")


class PostgresRuns(unittest.TestCase):
    """What a run at one of Postgres's levels has to have, with no Postgres."""

    def test_when_a_level_is_as_it_should_be(self):
        good, lost, broken = [], (NO_ORDER, "a lost update, where two writes took the same place", ""), (WRONG, "the run itself", "")
        late, short = (NOT_IN_TIME, "a saved write is missing from what was read later", ""), (TOO_LITTLE, "the recording", "")
        for level, problems, less, wanted in (("serializable", good, None, True), ("serializable", [lost], None, False), ("serializable", [short], None, False), ("read committed", good, None, False),
                                              ("read committed", [lost], None, True), ("read committed", [lost, late], None, True), ("read committed", [late], None, False), ("read committed", [lost, broken], None, False),
                                              ("read committed", [lost, short], None, False), *((level, problems, less, False) for less in history_postgres.LEAST for level, problems in (("serializable", good), ("read committed", [lost])))):
            with self.subTest(level=level, problems=problems, less=less):
                found = Found()
                found.problems = problems
                found.counts.update(history_postgres.LEAST)
                if less:
                    found.counts[less] -= 1
                self.assertEqual(history_postgres.is_enough(level, found), wanted)

    def test_when_a_transaction_is_sent_again(self):
        """Only if Postgres gave up on it because of others, and not for ever."""
        for codes, wanted, tries in ((["40001", "40P01", None], True, 3), ([None], True, 1), (["42P01"], RuntimeError, 1), (["40001"] * 99, False, 10)):
            with self.subTest(codes=codes[:3]):
                left, sent, someone, clock = iter(codes), [], history_postgres.Someone.__new__(history_postgres.Someone), PretendClock()

                def ask(text):
                    if text == "commit":
                        sent.append(text)
                        clock.sleep(1)
                        if code := next(left):
                            raise history_postgres.Refused({"C": code, "M": "no"})

                someone.number, someone.level, someone.recorder, someone.connection = 1, "serializable", unittest.mock.Mock(), types.SimpleNamespace(ask=ask, changed=0)
                with unittest.mock.patch.object(history_postgres, "time", clock):
                    if wanted is RuntimeError:
                        with self.assertRaises(RuntimeError):
                            someone.insist({"make": 1, "members": [2]}, 10)
                    else:
                        self.assertEqual(someone.insist({"make": 1, "members": [2]}, 10), wanted)
                self.assertEqual(len(sent), tries)

    def test_the_last_reads_have_to_work(self):
        """Everyone else is done, and Postgres refuses the last look at the names."""
        for refused, wanted in ((False, 0), (True, 1)):
            with self.subTest(refused=refused):
                recorder = unittest.mock.Mock()

                class Pretending:
                    def __init__(self, *_):
                        self.connection = unittest.mock.Mock()

                    def insist(self, wants, _):
                        return not (refused and "every_name" in wants.get("read", {}))

                with unittest.mock.patch.object(history_postgres, "Connection"), unittest.mock.patch.object(history_postgres, "Someone", Pretending):
                    history_postgres.record(None, "serializable", 0, 0, 1, recorder)
                self.assertEqual((recorder.problem.call_count, recorder.finish.call_count), (wanted, 1))


class Mistakes(unittest.TestCase):
    """What counts as noticing a planted mistake. Nothing is built or run here."""

    def test_only_its_own_complaint_will_do(self):
        """Whatever the others have to say is no proof that this one was noticed."""
        kinds = {kind for m in history_mistakes.MISTAKES for w in m.wanted for kind in (w if isinstance(w, str) else w[0],)} | {f"{TOO_LITTLE}: ends", f"{NO_ORDER}: write skew, where each missed what the other did", f"{WRONG}: the run itself"}
        for m in history_mistakes.MISTAKES:
            for kind in kinds:
                for evidence in ("", '\n         it got {"code":"unique_clash"}'):
                    is_its_own = kind in m.wanted or bool(evidence) and any(w[0] == kind for w in m.wanted if isinstance(w, tuple))
                    said = f"lists, seed 7\nPROBLEM  {kind}. Here's why.{evidence}\nPROBLEM  {kind}, 7 more like it\n"
                    with self.subTest(mistake=m.name, kind=kind, evidence=evidence):
                        self.assertEqual(history_mistakes.is_noticed(m, 1, said) is not None, is_its_own)
                        self.assertIsNone(history_mistakes.is_noticed(m, 0, said))

    def test_a_complaint_that_it_cannot_cause(self):
        """If readers only see too early, then no write that was answered can go."""
        early, (seen_gone, _), (saved_gone, _) = history_mistakes.MISTAKES[0], history_mistakes.SEEN, history_mistakes.SAVED
        self.assertIsNotNone(history_mistakes.is_noticed(early, 1, f"PROBLEM  {seen_gone}. So."))
        self.assertIsNone(history_mistakes.is_noticed(early, 1, f"PROBLEM  {seen_gone}. So.\nPROBLEM  {saved_gone}. So."))

    def test_the_kinds_are_those_that_the_check_has(self):
        """A kind that nobody can say any more would look like a mistake that nobody noticed."""
        folder = Path(histories.__file__).parent
        code = "".join((folder / name).read_text() for name in ("history_order.py", "history_lists.py", "history_ledger.py"))
        for m in history_mistakes.MISTAKES:
            for kind in m.wanted:
                verdict, _, words = (kind if isinstance(kind, str) else kind[0]).partition(": ")
                self.assertIn(verdict, (NO_ORDER, NOT_IN_TIME, WRONG))
                start, _, rest = words.partition(", in ")
                gone = [w for w in ("a saved write", "something that was seen") if start.startswith(w + " is gone")]
                self.assertTrue(f'"{start}"' in code or rest in history_ledger.ENDS_OF_ONE and start in code or gone and f'"{gone[0]}"' in code and start.removeprefix(gone[0]) in code, kind)

    def test_the_code_is_there_once(self):
        for m in history_mistakes.MISTAKES:
            for file, old, new in m.edits:
                with self.subTest(mistake=m.name):
                    self.assertEqual((histories.WORKSPACE / file).read_text().count(old), 1)
                    self.assertNotEqual(old, new)

    def test_what_gets_built_is_a_copy_with_the_mistake_in_it(self):
        """Up to the build itself. That's pretended, and it only looks at what it was given."""
        m, built = history_mistakes.MISTAKES[0], []

        def build(source, into):
            built.append([(new in text, old in text.replace(new, "")) for file, old, new in m.edits for text in [(source / file).read_text()]])
            (into / "server").write_text("a program")
            return into / "server"

        with tempfile.TemporaryDirectory(prefix="hemolith-plant-", dir=os.environ.get("CHECK_FOLDER")) as folder, unittest.mock.patch.object(history_mistakes, "build", build):
            base = Path(folder)
            programs = history_mistakes.Programs(base, base / "programs")
            first, sound, again = programs.get("one", m.edits), programs.get("two", ()), programs.get("three", m.edits)
            self.assertEqual((first.read_text(), again == first, sound == first), ("a program", True, False))
            with self.assertRaises(ValueError):
                programs.get("four", [("package.lock", "this isn't there", "")])
        self.assertEqual(built, [[(True, False)] * len(m.edits), [(False, True)] * len(m.edits)])

    def test_the_command_fails_if_anything_does(self):
        """A mistake that nobody noticed, a sound server that's blamed, or code that doesn't build."""
        name = "a link goes in at one end only"
        (m,) = [m for m in history_mistakes.MISTAKES if m.name == name]
        said, sound = f"PROBLEM  {m.wanted[0]}. So.", "lists, seed 7: 5 transactions from 2 clients, in 6 tries.\n  The clients went on for 9 s after their 20 s"
        for planted, alone, builds, fails in (((1, said), (0, sound), True, False), ((0, ""), (0, sound), True, True), ((1, "PROBLEM  wrong: the run itself. So."), (0, sound), True, True), ((1, said), (1, said), True, True),
                                              ((1, said), (0, sound), False, True)):
            with self.subTest(planted=planted, alone=alone, builds=builds), unittest.mock.patch.object(history_mistakes, "Programs") as programs, contextlib.redirect_stdout(io.StringIO()) as out, \
                    unittest.mock.patch.object(sys, "argv", ["history_mistakes.py", "--only", name]), \
                    unittest.mock.patch.object(history_mistakes, "run", lambda _base, what, _program, _words: planted if what.startswith("mistake") else alone):
                if not builds:
                    programs.return_value.get.side_effect = SystemExit("The server didn't build")
                try:
                    history_mistakes.main()
                    has_failed = False
                except SystemExit as e:
                    has_failed = bool(e.code)
                self.assertEqual(has_failed, fails, out.getvalue())
                self.assertEqual("went on for 9 s" in out.getvalue(), builds and not alone[0])  # Being slow is no fault, but it's said.

    def test_a_kept_server_belongs_to_its_source(self):
        with tempfile.TemporaryDirectory(prefix="hemolith-hash-", dir=os.environ.get("CHECK_FOLDER")) as folder:
            programs = history_mistakes.Programs.__new__(history_mistakes.Programs)
            programs.blood, base, said = "blood 1", Path(folder), []
            for change in (lambda: (base / "a.blood").write_text("one"), lambda: (base / "a.blood").write_text("two"), lambda: (base / "b.blood").write_text("one"),
                           lambda: (base / "b.blood").rename(base / "c.blood"), lambda: (base / "package.lock").write_text("x"), lambda: setattr(programs, "blood", "blood 2")):
                change()
                said.append(programs.hash_of(base))
                self.assertEqual(said[-1], programs.hash_of(base))
            self.assertEqual(len(set(said)), len(said))


class Model(unittest.TestCase):
    def test_against_sqlite(self):
        codes, looked = collections.Counter(), 0
        for seed in range(12):
            rng, shared, theirs, ours = random.Random(seed), history_ledger.Ledger(), Sqlite(), history_ledger.EMPTY
            for n in range(700):
                what, *words = shared.change(rng)
                theirs.db.execute("savepoint s")
                code = theirs.do(what, *words)
                theirs.db.execute("release s")
                try:
                    ours, mine = history_ledger.after(ours, {"do": [[what, *words]], "read": ["n"]})[0], None
                except history_ledger.No as no:
                    mine = no.code
                self.assertEqual(code, mine, f"{seed}/{n}: {what} {words} on {ours}")
                codes[code] += 1
                read = shared.read(rng, False)
                # The big rows aren't in the model. They're worked out from the order itself.
                if read[0] == "pads" or read[0] == "tables" and read[1] and ours.default is None:
                    continue
                self.assertEqual(history_ledger.look(ours, n, read), theirs.look(n, read), f"{seed}/{n}: {read} after {what} {words}")
                looked += 1
            theirs.db.close()
        self.assertGreater(min(codes[c] for c in ("unique_clash", "not_one", "delete_blocked", "unknown_field", "field_taken")), 20, codes)
        print(f"  against SQLite: {dict(codes)}, and {looked} reads")


class GoodOnes(unittest.TestCase):
    def test_pretend_histories(self):
        for workload in MODELS:
            for seed in range(20):
                with self.subTest(workload=workload, seed=seed):
                    found = pretend_history(seed, workload=workload).found()
                    self.assertEqual(found.problems, [])
                    self.assertGreater(found.counts["units that overlapped an earlier one"], 200)
                    self.assertGreater(found.counts["units that nobody knows about"], 3)


class EveryOrder(unittest.TestCase):
    """Small histories where some transactions look at an old state, or don't mind whose write ID it is. Trying every order says what the
    verdict has to be."""

    def times(self, rng, story):
        """When each of a few transactions was sent, ran and was answered, in the order that they ran. Three clients have one server,
        and then another. Whatever was going on when the first one ended lost its answer. Some of those ran, and some were sent again.
        Nothing can run in between, and yet some do here. In some histories the first server ends early, the others are quick, and whoever
        sends again takes its time, so that they can tell."""
        has_gap = rng.random() < 0.4
        clients, times, kill = [0.0] * 3, [], rng.uniform(0.3, 1) if has_gap else rng.choice((99, rng.uniform(0.5, 5)))
        for _ in range(rng.randint(3, 6)):
            c = rng.randrange(3)
            sent = clients[c] + rng.random()
            answered = sent + rng.random() * (0.4 if has_gap and sent > kill else 2)
            ran, again = rng.uniform(sent, answered), None
            if sent < kill < answered:
                if rng.random() < 0.7:
                    again = kill + rng.random() * 2 + 2 * has_gap
                    answered = again + rng.random()
                ran = rng.uniform(kill, again) if again and rng.random() < 0.4 else ran if ran < kill else rng.uniform(again, answered) if again else None
                answered = answered if again else None
            clients[c] = max(kill, sent) if answered is None else answered
            times.append((ran or kill, ran is not None, sent, answered, again, 1 if sent < kill else 2))
        story.ended(1, kill)
        return sorted(times, key=lambda t: t[0])

    def tell(self, story, wants, answer, sent, answered, again, server, write_id, number):
        """Writes down one transaction, with one try or two."""
        write_id = write_id or (f"w{number}" if again else None)
        if write_id and "write_id_reused" not in answer and "structure_changed" not in answer:
            answer = answer.replace('"settled":false', '"settled":true')
        story.unit(wants, sent, None if again else answered, None if again or answered is None else answer, write_id, server, number)
        if again:
            story.again(number, again, answered, answer, 2)

    def small(self, rng, story, model, start, choose):
        """A pretend server that sometimes shows a state that's a little old, and then its changes go in the newest one all the same.
        `choose` gives (what someone wants, whether it writes)."""
        states, unknown, owners, has_one_id, shared = [start], rng.choice((0, 0.1, 0.1, 0.4)), {}, rng.random() < 0.4, 0
        for _, has_run, sent, answered, again, server in self.times(rng, story):
            wants, is_write = choose(rng)
            number = wants["unit"] = story.next()
            write_id = "x" if is_write and has_one_id and shared < 2 and rng.random() < 0.7 else None
            shared += write_id is not None
            is_fair, fate = rng.random() < 0.85, rng.random()
            if write_id and (write_id in owners) == is_fair:  # It's told that its ID is used, and now and then that's wrong.
                answer, is_done = refusal("write_id_reused"), False
            else:
                answer = model.run(model.copy(states[max(0, len(states) - 1 - rng.choice((0, 0, 0, 0, 1, 2)))]), wants, number)
                if is_write and rng.random() < 0.1 and "do" in wants:
                    answer = refusal("structure_changed", maybe_done=bool(write_id or again))
                new = model.copy(states[-1])
                is_done = has_run and not answer.startswith('{"error"') and not model.run(new, wants, number).startswith('{"error"')
                if fate > unknown / 2 and has_run:
                    owners[write_id] = number
                    if is_done and is_write:
                        states.append(new)
            self.tell(story, wants, answer, sent, *((answered, again) if fate > unknown else (None, None)), server, write_id, number)
        return states[-1]

    def small_lists(self, rng):
        value = itertools.count(1)

        def choose(rng):
            wants = {"read": {"lists": sorted(rng.sample((12, 13), rng.randint(1, 2))), "names": rng.choice(([], [7]))}}
            if rng.random() < 0.4:
                return wants, False
            wants["links"] = [[next(value), rng.choice((12, 13)), rng.choice((12, 13)), 5] for _ in range(rng.choice((0, 1, 1, 2)))]
            if rng.random() < 0.4 or not wants["links"]:
                wants["claim"] = [7, 100 + next(value)]
            return wants, True

        story = Story()
        end = self.small(rng, story, Pretend, self.LISTS, choose)
        # Every run ends with a look at all the names. Without that, there can be several who may have got one.
        last = {"read": {"every_name": True}, "unit": story.next()}
        story.unit(last, 100, 101, Pretend.run(end, last), None, 2, last["unit"])
        return story

    def small_ledger(self, rng):
        few, many = (["parent", 1, 1, 1], ["swap"], ["swap"], ["swap"]), (["parent", 1, 1, 1], ["parent", 1, 2, 2], ["delete parent", 1], ["delete one parent", 1], ["kid", "Child", 1, 1, 1], ["kid", "Strict", 1, 1, 1], ["tie", 1, 1, 1, 1], ["swap"])
        do = rng.choice((few, many, many))

        def choose(rng):
            is_write = rng.random() < 0.8
            return {"do": [rng.choice(do)] if is_write else [], "read": rng.choice((["n"], ["tables", False], ["walk", 1, 1]))}, is_write

        story = Story("ledger")
        end = self.small(rng, story, PretendLedger, PretendLedger.empty(), choose)
        last = {"read": ["ledger"], "unit": story.next()}
        story.unit(last, 100, 101, PretendLedger.run(end, last, 0), None, 2, last["unit"])
        return story

    LISTS = {12: [[], []], 13: [[], []]}, {}
    NEVER = float("inf")

    def units(self, story):
        """Each transaction once, with its answer and every time that it could have run: a list of (from, to)."""
        ends = {line["server"]: line["at"] for line in story.lines if line["what"] == "server"}
        units = {}
        for line in story.lines:
            if line["what"] == "try":
                unit = units.setdefault(line["unit"], {**line, "when": []})
                # The pretend database doesn't know who has an ID, so it never says that a refusal is settled.
                unit["answer"] = line["answer"] and line["answer"].replace('"settled":true', '"settled":false')
                over = line["answered"] or ends.get(line["server"], self.NEVER)
                if unit["answer"] and ("write_id_reused" in unit["answer"] or "structure_changed" in unit["answer"]):
                    unit["when"] = []  # That's about this try alone, and it says that no other did it.
                if line["sent"] <= over:
                    unit["when"].append((line["sent"], over))
        return list(units.values())

    def fits(self, units, in_time, model, start):
        """Whether any order gives everyone the answer they got. This knows nothing about edges or circles.

        Someone who was told that the structure keeps changing is there twice: when it began, and when it gave up. In between, the
        structure has to change."""
        known = [u for u in units if u["answer"] is not None]
        maybe = [u for u in units if u["answer"] is None and any(u["wants"].get(w) for w in ("links", "claim", "do"))]

        def go(state, owners, swaps, begun, left, now):
            if not any(u["answer"] is not None for u in left):
                return True
            for u in left:
                # As early as it can be, because that leaves the most to everyone after it.
                at = next((max(now, start) for start, end in u["when"] if end >= now), None) if in_time else 0
                if at is None:
                    continue
                rest = [v for v in left if v is not u]
                if u["answer"] and "structure_changed" in u["answer"]:
                    if u["unit"] not in begun:
                        if go(state, owners, swaps, {**begun, u["unit"]: swaps}, left, at):
                            return True
                    elif swaps > begun[u["unit"]] and go(state, owners, swaps, begun, rest, at):
                        return True
                    continue
                if u["write_id"] in owners:
                    if (u["answer"] is None or "write_id_reused" in u["answer"]) and go(state, owners, swaps, begun, rest, at):
                        return True
                    continue
                new = model.copy(state)
                answer = model.run(new, u["wants"], u["wants"].get("unit"))
                if u["answer"] is not None and answer != u["answer"]:
                    continue
                is_swap = not answer.startswith('{"error"') and u["wants"].get("do") == [["swap"]]
                if go(state if answer.startswith('{"error"') else new, {**owners, u["write_id"]: u} if u["write_id"] else owners, swaps + is_swap, begun, rest, at):
                    return True
            return False

        return go(start, {}, 0, {}, known + maybe, 0)

    def compare(self, make, model, start, seed, count):
        """The verdict on each of many small histories, against trying every order. The two kinds of no can differ, because the check says
        so without an order if one answer alone shows that it can't be."""
        rng, said = random.Random(seed), collections.Counter()
        for number in range(count):
            story = make(rng)
            units = self.units(story)
            wanted = "yes" if self.fits(units, True, model, start) else "late" if self.fits(units, False, model, start) else "no"
            found = story.found()
            told = f"history {seed}/{number}, {wanted}:\n" + "\n".join(map(json.dumps, units)) + f"\n{found.problems}"
            self.assertEqual(verdict(found) == "yes", wanted == "yes", told)
            said[wanted] += 1
            said["the same verdict"] += verdict(found) == wanted
            if wanted == "late":
                whole = [{**u, "when": [(u["when"][0][0], u["when"][-1][1])] if u["when"] else []} for u in units]
                said["late because of a gap"] += self.fits(whole, True, model, start)
            for code in ("write_id_reused", "structure_changed"):
                said[f"{wanted}, with {code}"] += any(code in (u["answer"] or "") for u in units)
        return said

    def every_order(self, workload, *codes):
        with concurrent.futures.ProcessPoolExecutor(PARTS) as pool:
            said = sum(pool.map(compare_some, [workload] * PARTS, range(PARTS)), collections.Counter())
        print(f"  every order, {workload}: {dict(said)}")
        self.assertGreater(min(said[v] for v in ("yes", "late", "no")), SMALL // 60, said)
        self.assertGreater(min(said[v] for v in ("late because of a gap", *(f"{word}, with {code}" for word in ("yes", "late") for code in codes))), SMALL // 600, said)
        return said

    def test_the_ledger_against_every_order(self):
        self.every_order("ledger", "write_id_reused", "structure_changed")

    def test_the_lists_against_every_order(self):
        said = self.every_order("lists", "write_id_reused")
        self.assertGreater(said["the same verdict"], SMALL * 0.9)


def compare_some(workload, seed):
    """Part of the small histories, in a process of its own."""
    every = EveryOrder()
    if workload == "lists":
        return every.compare(every.small_lists, Pretend, every.LISTS, seed, SMALL // PARTS)
    with any_time():
        return every.compare(every.small_ledger, PretendLedger, PretendLedger.empty(), seed, SMALL // PARTS)


class NoPlace(Exception):
    """This history has nowhere to do this kind of damage."""


class Damage:
    """One thing changed in a good history. Each kind looks for a place where it can't be harmless, and says there why that is."""

    def __init__(self, lines, seed):
        self.lines, self.random = list(lines), random.Random(seed)
        tries = [(i, line) for i, line in enumerate(lines) if line["what"] == "try"]
        self.tries = tries
        self.count = collections.Counter(line["unit"] for _, line in tries)
        self.whole = [(i, line) for i, line in tries if line["answer"] and line["answer"].endswith('"complete":true}')]
        self.written = {}  # a value -> (when its write was first answered, the write's line)
        for _, line in self.whole:
            for value in self.values(line["wants"]):
                if value not in self.written or line["answered"] < self.written[value][0]:
                    self.written[value] = line["answered"], line

    def values(self, wants):
        return [link[0] for link in wants.get("links", ())] + (wants["claim"][1:] if wants.get("claim") else [])

    def change(self, i, answer):
        self.lines[i] = {**self.lines[i], "answer": json.dumps(answer, separators=(",", ":"))}

    def pick(self, places, what):
        """One of `places` where `what` gives something. They're tried in a random order."""
        places = list(places)
        for place in self.random.sample(places, len(places)):
            got = what(*place)
            if got is not None:
                return got
        raise NoPlace

    # Workload 1.

    def reads(self):
        """Reads of lists that were sent once and wrote nothing, so that a change can't be hidden by a repeat."""
        return [(i, line) for i, line in self.whole if set(line["wants"]) == {"read"} and "lists" in line["wants"]["read"] and self.count[line["unit"]] == 1]

    @staticmethod
    def set_side(row, at, entries):
        """Puts these entries in a row's list, and makes its counter match, so that only another read can tell."""
        row[at] = entries
        if row[0] % 10 < 2:
            row[at - 2] = len(entries)

    def newest_entry_gone(self):
        def drop(i, line):
            # Its write was answered before this read was sent, so the read has to have it.
            answer = json.loads(line["answer"])
            sides = [(row, at) for row in answer["rows"] for at in (3, 4) if row[at] and self.written.get(row[at][-1][0], (float("inf"),))[0] < line["sent"]]
            if sides:
                row, at = self.random.choice(sides)
                self.set_side(row, at, row[at][:-1])
                self.change(i, answer)
                return True

        self.pick(self.reads(), drop)

    def middle_entry_gone(self):
        def drop(i, line):
            answer = json.loads(line["answer"])
            sides = [(row, at) for row in answer["rows"] for at in (3, 4) if len(row[at]) > 2]
            if sides:
                row, at = self.random.choice(sides)
                gone = self.random.randrange(len(row[at]) - 1)
                left = [e for n, e in enumerate(row[at]) if n != gone]
                if self.random.random() < 0.5:  # As if nobody had ever put it there. The last look at everything knows better.
                    left = [[value, place, cost] for place, (value, _, cost) in enumerate(left, 1)]
                self.set_side(row, at, left)
                self.change(i, answer)
                return True

        self.pick(self.reads(), drop)

    def one_end_gone(self):
        def drop(i, line):
            answer = json.loads(line["answer"])
            came = {e[0] for row in answer["rows"] for e in row[4]}
            left = [row for row in answer["rows"] if row[3] and row[3][-1][0] in came]
            if left:
                row = self.random.choice(left)
                self.set_side(row, 3, row[3][:-1])
                self.change(i, answer)
                return True

        self.pick(self.reads(), drop)

    def two_entries_swapped(self):
        def swap(i, line):
            answer = json.loads(line["answer"])
            sides = [row[at] for row in answer["rows"] for at in (3, 4) if len(row[at]) > 1]
            if sides:
                side = self.random.choice(sides)
                n = self.random.randrange(len(side) - 1)
                a, b = side[n], side[n + 1]
                side[n], side[n + 1] = [b[0], a[1], b[2]], [a[0], b[1], a[2]]
                self.change(i, answer)
                return True

        self.pick(self.reads(), swap)

    def total_changed(self):
        def add(i, line):
            read, answer = line["wants"].get("read", {}), json.loads(line["answer"])
            if ("group" in read or "count" in read) and answer["rows"]:
                at = -3 if "group" in read else self.random.randrange(2)
                for row in answer["rows"]:
                    row[at] += 1
                self.change(i, answer)
                return True

        self.pick(self.whole, add)

    def refused_value_seen(self):
        never = [link for _, line in self.tries if (line["answer"] or "").startswith('{"error"') and '"unique_clash"' in line["answer"] for link in line["wants"].get("links", ())]

        def add(i, line):
            answer = json.loads(line["answer"])
            could = [(row, link) for row in answer["rows"] for link in never if link[1] == row[0]]
            if could:
                row, (value, _, _, cost) = self.random.choice(could)
                self.set_side(row, 3, [*row[3], [value, len(row[3]) + 1, cost]])
                self.change(i, answer)
                return True

        self.pick(self.reads(), add)

    def saved_write_vanished(self):
        """Every read that was sent after the write was answered loses it, and each of them still agrees with itself."""
        value, (when, first) = self.random.choice([(v, w) for v, w in self.written.items() if v in [link[0] for link in w[1]["wants"].get("links", ())]])
        _, a, b, cost = next(link for link in first["wants"]["links"] if link[0] == value)
        started = {}
        for _, line in self.tries:
            started[line["unit"]] = min(line["sent"], started.get(line["unit"], line["sent"]))
        for i, line in self.whole:
            if started[line["unit"]] <= when:
                continue
            answer, read = json.loads(line["answer"]), line["wants"].get("read", {})
            rows = answer["rows"]
            if "lists" in read:
                for row in rows:
                    self.take_out(row, value)
            elif "group" in read and read["group"] == a // 10 and rows:
                _, links, lists = rows[0][-3:]
                at = {link[0]: link for link in links}.get(value)
                if at:
                    links = [[v, x, y, p - (x == a and p > at[3]), q - (y == b and q > at[4]), *more] for v, x, y, p, q, *more in links if v != value]
                    for row in lists:
                        self.take_out(row, value)
                    beside = [sum(link[5] for link in links), links, lists]
                    answer["rows"] = [[*row, *beside] for row in (history_lists.walk(links, read["from"], read["walk"]) if read["walk"] else [[]])]
            elif "count" in read:
                rows[0][0] -= 1
                rows[0][1] -= cost
            self.change(i, answer)

    def take_out(self, row, value):
        for at in (3, 4):
            if any(e[0] == value for e in row[at]):
                self.set_side(row, at, [[v, place, cost] for place, (v, _, cost) in enumerate((e for e in row[at] if e[0] != value), 1)])

    def name_freed(self):
        def free(i, line):
            # Whoever has the name was answered before this was sent.
            answer = json.loads(line["answer"])
            names = answer["rows"][0][5] if line["wants"]["read"]["names"] and answer["rows"] else []
            known = [name for name, value in names if self.written.get(value, (float("inf"),))[0] < line["sent"]]
            if known:
                name = self.random.choice(known)
                for row in answer["rows"]:
                    row[5] = [n for n in names if n[0] != name]
                self.change(i, answer)
                return True

        self.pick(self.reads(), free)

    # Workload 2.

    def last_ledger(self):
        i, line = max(((i, line) for i, line in self.whole if line["wants"]["read"] == ["ledger"]), key=lambda p: p[1]["sent"])
        return i, json.loads(line["answer"])

    def is_told(self, unit):
        """Whether this unit got a whole answer."""
        return any(line["unit"] == unit for _, line in self.whole)

    def knows_ticket(self, unit):
        return any(line["unit"] == unit and json.loads(line["answer"])["rows"] for _, line in self.whole)

    def two_tickets_swapped(self):
        """At least one of them was told its ticket. Without that, a swap can be harmless: a walk that found nothing doesn't say its
        ticket, and two writes to different rows can go either way round."""
        i, answer = self.last_ledger()
        entries = answer["rows"][0][1]
        n = self.random.choice([n for n in range(len(entries) - 1) if self.knows_ticket(entries[n][1]) or self.knows_ticket(entries[n + 1][1])])
        entries[n][1], entries[n + 1][1] = entries[n + 1][1], entries[n][1]
        self.change(i, answer)

    def ticket_gone(self):
        """One ticket isn't in the ledger, and it still runs from 1 to the clock."""
        i, answer = self.last_ledger()
        (row,) = answer["rows"]
        gone = self.random.randrange(len(row[1]))
        # If it's the last one and nobody was told, then it's a write that didn't happen.
        if gone == len(row[1]) - 1 and not self.is_told(row[1][gone][1]):
            gone -= 1
        row[0], row[1] = row[0] - 1, [[n, unit] for n, (_, unit) in enumerate(row[1][:gone] + row[1][gone + 1:], 1)]
        self.change(i, answer)

    def refused_write_in_the_ledger(self):
        i, answer = self.last_ledger()
        (row,) = answer["rows"]
        there = {unit for _, unit in row[1]}
        done = {line["unit"] for _, line in self.whole}
        never = [line["unit"] for _, line in self.tries if line["wants"].get("do") and (line["answer"] or "").startswith('{"error"') and line["unit"] not in there | done]
        row[0], row[1] = row[0] + 1, [*row[1], [row[0] + 1, self.random.choice(never)]]
        self.change(i, answer)

    def plain_reads(self):
        return [(i, line) for i, line in self.whole if not line["wants"].get("do") and line["wants"]["read"] != ["ledger"] and self.count[line["unit"]] == 1 and json.loads(line["answer"])["rows"]]

    def value_changed(self):
        """Any one number in a read, other than its ticket."""
        def places(value):
            for at, x in enumerate(value):
                if isinstance(x, list):
                    yield from places(x)
                elif isinstance(x, int):
                    yield value, at

        def add(i, line):
            answer = json.loads(line["answer"])
            row = self.random.choice(answer["rows"])
            could = [p for part in row for p in ([(row, row.index(part))] if isinstance(part, int) and part is not row[0] else places(part) if isinstance(part, list) else [])]
            if could:
                where, at = self.random.choice(could)
                where[at] += 1
                self.change(i, answer)
                return True

        self.pick(self.plain_reads(), add)

    def old_answer(self):
        """A read gets what the same read got earlier, though a later ticket had been answered by the time it was sent."""
        reads = [(i, line, json.loads(line["answer"])["rows"][0][0]) for i, line in self.plain_reads()]
        done = sorted((line["answered"], json.loads(line["answer"])["rows"][0][0]) for _, line in self.whole if line["wants"].get("do") and json.loads(line["answer"])["rows"])

        def swap(i, line, _):
            known = max((n for answered, n in done if answered < line["sent"]), default=0)
            older = [other for _, other, n in reads if other["wants"] == line["wants"] and n < known]
            if older:
                self.lines[i] = {**line, "answer": self.random.choice(older)["answer"]}
                return True

        self.pick(reads, swap)

    def refusal_changed(self):
        """Another code than the one it got. In any one state there's only one right code, and some state has to give this one."""
        def swap(i, line):
            if line["answer"] and line["answer"].startswith('{"error"') and self.count[line["unit"]] == 1 and line["wants"].get("do"):
                answer, codes = json.loads(line["answer"]), history_ledger.may_be_refused_with(line["wants"])
                others = {"unique_clash", "not_one", "delete_blocked", "unknown_field", "field_taken"} - codes
                if answer["error"]["code"] in codes:
                    answer["error"]["code"] = self.random.choice(sorted(others))
                    self.change(i, answer)
                    return True

        self.pick(self.tries, swap)

    # Both workloads.

    def big_row_changed(self):
        """A big row comes back as another one's, or with its end gone."""
        def change(i, line):
            read, answer = line["wants"].get("read", {}), json.loads(line["answer"])
            rows = answer["rows"][0][1] if answer["rows"] and ("pads" in read) else []
            could = [row for row in rows if row[-1]]
            if could:
                row = self.random.choice(could)
                row[-1] = self.random.choice((pad_of(int(row[-1].split(".")[0]) + 5), row[-1][: self.random.randrange(len(row[-1]))]))
                self.change(i, answer)
                return True

        self.pick(self.whole, change)

    def repeat_changed(self):
        later = {}
        for i, line in self.whole:
            later.setdefault(line["unit"], []).append(i)
        i = self.random.choice([i for those in later.values() for i in those[1:]])
        answer = json.loads(self.lines[i]["answer"])
        answer["changed"] = answer.get("changed", 0) + 1
        self.change(i, answer)


KINDS = {"lists": ("newest_entry_gone", "middle_entry_gone", "one_end_gone", "two_entries_swapped", "total_changed", "refused_value_seen", "saved_write_vanished", "name_freed", "big_row_changed", "repeat_changed"),
         "ledger": ("two_tickets_swapped", "ticket_gone", "refused_write_in_the_ledger", "value_changed", "old_answer", "refusal_changed", "big_row_changed", "repeat_changed")}


def load(source):
    """The lines of a history: a file, or (seed, workload) for a pretend one."""
    if isinstance(source, tuple):
        return pretend_history(source[0], workload=source[1]).lines
    with open(source, encoding="utf-8") as file:
        return list(map(json.loads, file))


def damage_and_check(source, kind, seeds):
    """For each seed, the verdict on a history with that damage. This runs in a process of its own."""
    lines, said = load(source), []
    if kind is None:
        return [verdict(histories.judge(History(lines)))]
    for seed in seeds:
        damage = Damage(lines, seed)
        try:
            getattr(damage, kind)()
        except (NoPlace, IndexError):
            said.append("no place for it")
            continue
        found = histories.judge(History(damage.lines))
        said.append(verdict(found) if found.problems else "yes")
    return said


class Damaged(unittest.TestCase):
    def test_every_kind_is_noticed_every_time(self):
        sources = [(seed, workload) for workload in KINDS for seed in (1, 2)] + [f for f in os.environ.get("HISTORY", "").split(":") if f]
        with concurrent.futures.ProcessPoolExecutor(6) as pool:
            jobs = {}
            for source in sources:
                workload = source[1] if isinstance(source, tuple) else load(source)[0]["workload"]
                jobs[source, None] = [pool.submit(damage_and_check, source, None, ())]
                for kind in KINDS[workload]:
                    jobs[source, kind] = [pool.submit(damage_and_check, source, kind, range(n, n + 5)) for n in range(0, TRIES, 5)]
            for (source, kind), parts in jobs.items():
                with self.subTest(source=source, kind=kind):
                    said = collections.Counter(v for part in parts for v in part.result())
                    if kind is None:
                        self.assertEqual(said, {"yes": 1}, "it isn't good before the damage")
                    else:
                        self.assertEqual(set(said) - {"no", "late"}, set(), f"{kind}: {dict(said)}")
                        if not isinstance(source, tuple):
                            print(f"  {os.path.basename(source)}, {kind}: {dict(said)}")


if __name__ == "__main__":
    unittest.main()
