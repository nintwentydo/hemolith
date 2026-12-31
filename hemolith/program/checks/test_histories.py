#!/usr/bin/env python3
"""Tests of the check itself, with no server: does it notice each kind of fault, and does it leave good histories alone?

    python3 hemolith/program/checks/test_histories.py

  Hand-written   One small history for each kind of fault, and a good one beside it that differs in as little as possible.
  Every order    Small random histories from a pretend database that sometimes gets it wrong. For each, this tries every order there is,
                 with every choice of which unknown writes happened. The check has to come to the same verdict.
  Damaged        Good histories with one thing changed. Each kind of damage has to be noticed every time. With HISTORY=FILE:FILE it
                 also damages those, which can be from the real server.
"""

import collections
import concurrent.futures
import copy
import heapq
import itertools
import json
import os
import random
import sqlite3
import sys
import unittest

sys.dont_write_bytecode = True

import histories
import history_ledger
import history_lists
from history_order import NO_ORDER, NOT_IN_TIME, TOO_LITTLE, WRONG, History, circular, pad_of

S = 1_000_000_000
TRIES = 20


def whole(rows, changed=0):
    return json.dumps({"rows": rows, "changed": changed, "complete": True}, separators=(",", ":"))


def refusal(code, settled=False, maybe_done=False):
    return json.dumps({"error": {"code": code, "message": "No.", "settled": settled, "maybe_done": maybe_done}}, separators=(",", ":"))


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

    def unit(self, wants, sent, answered, answer, write_id=None, server=1, number=None):
        number = number or self.next()
        self.lines.append({"what": "try", "unit": number, "client": number, "copy": 0, "wants": wants, "body": str(number), "write_id": write_id, "server": server,
                           "sent": int(sent * S), "answered": None if answered is None else int(answered * S), "answer": answer})
        return number

    def again(self, unit, sent, answered, answer, server=1):
        first = next(line for line in self.lines if line.get("unit") == unit)
        self.lines.append({**first, "copy": first["copy"] + 1, "sent": int(sent * S), "answered": None if answered is None else int(answered * S), "answer": answer, "server": server})

    def ended(self, server, at):
        self.lines.append({"what": "server", "did": "ended", "how": "killed", "server": server, "at": int(at * S)})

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
                s.write(1, 12, 12, 1, 2, (cut % maybe).replace('"x"', '"stopping"'))
                s.read(3, 4, {12: ([1], [1])})
                self.expect(s, wanted)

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
                (1, [], "late", []), (2, [], "yes", [])):
            with self.subTest(steps=steps, rows=rows):
                s = Story()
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
            answer = got if isinstance(got, str) or got is None else whole(got, 2 + (do[0] != "swap") if do else 0)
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

    def test_a_structure_that_keeps_changing(self):
        swaps = [(["swap"], ["n"], 1 + n, 2 + n, [[n + 1]]) for n in range(3)]
        for sent, answered, wanted in ((1.5, 4.5, "yes"), (3.5, 4.5, "no")):
            self.expect(wanted, [1, 2, 3], *swaps, (self.PARENT, ["n"], sent, answered, refusal("structure_changed")), kinds=["the structure didn't keep changing"] if wanted == "no" else [])

    def test_a_blocked_delete(self):
        # It's only blocked once the last statement has run. Reading a strict row's parent comes before that, and the parent is gone.
        before = [(self.PARENT, ["n"], 1, 2, [[1]]), (["kid", "Strict", 1, 9, 1], ["n"], 3, 4, [[2]])]
        for read, right in ((["n"], "delete_blocked"), (["ends"], "delete_blocked"), (["tables", False], "missing_row")):
            for code in ("delete_blocked", "missing_row"):
                with self.subTest(read=read, code=code):
                    self.expect("yes" if code == right else "no", [1, 2], *before, (self.GO, read, 5, 6, refusal(code)))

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
            return whole([[wants["make"] * 10 + wants["members"][0]]])
        if wants.get("claim"):
            name, value = wants["claim"]
            if name in names:
                return refusal("unique_clash")
            names[name] = value
        for value, a, b, cost in wants.get("links", ()):
            lists[a][0].append((value, b, cost))
            lists[b][1].append((value, a, cost))

        def row(k):
            left, came = lists[k]
            counts = [len(left), len(came)] if k % 10 < 2 else [0, 0]
            return [k, *counts, *[[[value, place, cost] for place, (value, _, cost) in enumerate(side, 1)] for side in (left, came)]]

        read = wants["read"]
        if "lists" in read:
            seen_names = [[[n, names[n]] for n in read["names"] if n in names]] if read["names"] else []
            return whole([row(k) + seen_names for k in read["lists"]])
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
            return refusal(no.code)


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
    """Small histories where some transactions look at an old state. Trying every order says what the verdict has to be."""

    def times(self, rng, story):
        """When each of a few transactions was sent, ran and was answered, in the order that they ran. Three clients have one server,
        and then another. Whatever was going on when the first one ended lost its answer. Some of those ran, and some were sent again."""
        clients, times, kill = [0.0] * 3, [], rng.choice((99, rng.uniform(0.5, 5)))
        for _ in range(rng.randint(3, 6)):
            c = rng.randrange(3)
            sent = clients[c] + rng.random()
            answered = sent + rng.random() * 2
            ran, again = rng.uniform(sent, answered), None
            if sent < kill < answered:
                if rng.random() < 0.6:
                    again = kill + rng.random()
                    answered = again + rng.random()
                ran = ran if ran < kill else rng.uniform(again, answered) if again else None
                answered = answered if again else None
            clients[c] = max(kill, sent) if answered is None else answered
            times.append((ran or kill, ran is not None, sent, answered, again, 1 if sent < kill else 2))
        story.ended(1, kill)
        return sorted(times, key=lambda t: t[0])

    def tell(self, story, wants, answer, sent, answered, again, server, number=None):
        """Writes down one transaction, with one try or two."""
        if again:
            answer = answer.replace('"settled":false', '"settled":true')
            n = story.unit(wants, sent, None, None, f"w{sent}", server, number)
            story.again(n, again, answered, answer, 2)
        else:
            story.unit(wants, sent, answered, None if answered is None else answer, None, server, number)

    def small(self, rng):
        story, states, unknown = Story(), [({12: [[], []], 13: [[], []]}, {})], rng.choice((0, 0.1, 0.1, 0.5))
        value = itertools.count(1)
        for _, has_run, sent, answered, again, server in self.times(rng, story):
            wants = {"read": {"lists": sorted(rng.sample((12, 13), rng.randint(1, 2))), "names": rng.choice(([], [7]))}}
            if rng.random() < 0.6:
                wants["links"] = [[next(value), rng.choice((12, 13)), rng.choice((12, 13)), 5] for _ in range(rng.choice((0, 1, 1, 2)))]
                if rng.random() < 0.4 or not wants["links"]:
                    wants["claim"] = [7, 100 + next(value)]
            # What it sees can be a little old, and then its changes go in the newest state all the same.
            old = states[max(0, len(states) - 1 - rng.choice((0, 0, 0, 1, 2)))]
            answer = Pretend.run(Pretend.copy(old), wants)
            new = Pretend.copy(states[-1])
            is_done = has_run and not answer.startswith('{"error"') and not Pretend.run(new, wants).startswith('{"error"')
            fate = rng.random()
            if is_done and fate > unknown / 2:
                states.append(new)
            self.tell(story, wants, answer, sent, *((answered, again) if fate > unknown else (None, None)), server)
        return story

    def small_ledger(self, rng):
        """The same with the ledger. What a write sees can be old, and it still takes the newest ticket."""
        story, states, unknown = Story("ledger"), [PretendLedger.empty()], rng.choice((0, 0.1, 0.4))
        for _, has_run, sent, answered, again, server in self.times(rng, story):
            do = rng.choice(([], ["parent", 1, 1, 1], ["parent", 1, 2, 2], ["delete parent", 1], ["delete one parent", 1], ["kid", "Child", 1, 1, 1], ["tie", 1, 1, 1, 1], ["swap"]))
            wants = {"do": [do] if do else [], "read": rng.choice((["n"], ["tables", False], ["walk", 1, 1])), "unit": story.next()}
            old = states[max(0, len(states) - 1 - rng.choice((0, 0, 0, 0, 1, 2)))]
            answer = PretendLedger.run(PretendLedger.copy(old), wants, wants["unit"])
            new, fate = PretendLedger.copy(states[-1]), rng.random()
            is_done = has_run and not answer.startswith('{"error"') and not PretendLedger.run(new, wants, wants["unit"]).startswith('{"error"')
            if is_done and fate > unknown / 2 and do:
                states.append(new)
            self.tell(story, wants, answer, sent, *((answered, again) if fate > unknown else (None, None)), server, wants["unit"])
        last = {"read": ["ledger"], "unit": story.next()}
        story.unit(last, 100, 101, PretendLedger.run(states[-1], last, 0), None, 2, last["unit"])
        return story

    def units(self, story):
        """Each transaction once: when it was first sent, when it was surely over, and its answer."""
        ends = {line["server"]: line["at"] for line in story.lines if line["what"] == "server"}
        units = {}
        for line in story.lines:
            if line["what"] == "try":
                unit = units.setdefault(line["unit"], {**line, "over": None})
                # The pretend database doesn't know who has an ID, so it never says that a refusal is settled.
                unit["answer"] = line["answer"] and line["answer"].replace('"settled":true', '"settled":false')
                unit["over"] = line["answered"] or ends.get(line["server"], float("inf"))
        return list(units.values())

    def fits(self, units, in_time, model=Pretend, start=({12: [[], []], 13: [[], []]}, {})):
        """Whether any order gives everyone the answer they got. This knows nothing about edges or circles."""
        known = [u for u in units if u["answer"] is not None]
        maybe = [u for u in units if u["answer"] is None and any(u["wants"].get(w) for w in ("links", "claim", "do"))]

        def go(state, left, latest):
            if not any(u["answer"] is not None for u in left):
                return True
            for u in left:
                # In real time, nobody comes after someone who was sent when this was over.
                if in_time and u["over"] < latest:
                    continue
                new = model.copy(state)
                answer = model.run(new, u["wants"], u["wants"].get("unit"))
                is_refused = answer.startswith('{"error"')
                if u["answer"] is not None and answer != u["answer"]:
                    continue
                if go(state if is_refused else new, [v for v in left if v is not u], max(latest, u["sent"])):
                    return True
            return False

        return go(start, known + maybe, 0)

    def test_the_ledger_against_every_order(self):
        rng, said = random.Random(25), collections.Counter()
        for number in range(6000):
            story = self.small_ledger(rng)
            units = self.units(story)
            fits = {in_time: self.fits(units, in_time, PretendLedger, PretendLedger.empty()) for in_time in (True, False)}
            wanted = "yes" if fits[True] else "late" if fits[False] else "no"
            found = story.found()
            said[wanted] += 1
            self.assertEqual(verdict(found) == "yes", wanted == "yes", f"history {number}, {wanted}:\n" + "\n".join(map(json.dumps, units)) + f"\n{found.problems}")
            said["the same verdict"] += verdict(found) == wanted
        self.assertGreater(min(said[v] for v in ("yes", "late", "no")), 100, said)
        print(f"  every order, with the ledger: {dict(said)}")

    def test_against_every_order(self):
        rng, said = random.Random(24), collections.Counter()
        for number in range(6000):
            story = self.small(rng)
            units = self.units(story)
            wanted = "yes" if self.fits(units, True) else "late" if self.fits(units, False) else "no"
            found = story.found()
            said[wanted] += 1
            self.assertEqual(verdict(found), wanted, f"history {number}:\n" + "\n".join(map(json.dumps, units)) + f"\n{found.problems}")
        self.assertGreater(min(said[v] for v in ("yes", "late", "no")), 100, said)
        print(f"  every order: {dict(said)}")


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
