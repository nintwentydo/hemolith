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
import sys
import unittest

sys.dont_write_bytecode = True

import histories
import history_lists
from history_order import NO_ORDER, NOT_IN_TIME, WRONG, History, circular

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

    def unit(self, wants, sent, answered, answer, write_id=None, server=1):
        self.units += 1
        self.lines.append({"what": "try", "unit": self.units, "client": self.units, "copy": 0, "wants": wants, "body": str(self.units), "write_id": write_id, "server": server,
                           "sent": int(sent * S), "answered": None if answered is None else int(answered * S), "answer": answer})
        return self.units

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
    def run(state, wants):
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
        links = sorted([value, k, b, place, 1 + [v for v, _, _ in lists[b][1]].index(value), cost] for k in inside for place, (value, b, cost) in enumerate(lists[k][0], 1))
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


def pretend_history(seed, turns=600, clients=6, workload="lists"):
    """A good history: clients that overlap, repeats, tries with no answer, one ID for two writes, and servers that end."""
    rng = random.Random(seed)
    make, module = histories.WORKLOADS[workload]
    model, shared = MODELS[workload], make()
    state, story, now = model.empty(), Story(workload), 0
    line, order, server, writes = [], itertools.count(), 1, []

    def act(at, do):
        heapq.heappush(line, (at, next(order), do))

    def do(wants):
        nonlocal state
        trial = model.copy(state)
        answer = model.run(trial, wants)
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
        write_id, mine, fate = f"w{next(order)}" if has_id else None, server, rng.random()

        def ran():
            if mine != server:  # The server ended before it got to this.
                story.unit(wants, sent, None, None, write_id, mine)
                return begin(left - 1)
            answer = do(wants)
            if write_id and answer.startswith('{"error"'):
                answer = answer.replace('"settled":false', '"settled":true')
            back = now + rng.expovariate(1) * 0.004

            def heard():
                if "make" not in wants and fate < 0.05:  # It ran, and the answer was lost.
                    story.unit(wants, sent, None, None, write_id, mine)
                    return begin(left - 1)
                n = story.unit(wants, sent, back, answer, write_id, mine)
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
        story.unit(wants, now, now + 0.001, do(wants), f"w{next(order)}")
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
        story.unit(wants, now, now + 0.001, do(wants), None, server)
    return story


MODELS = {"lists": Pretend}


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

    def small(self, rng):
        story, states, unknown = Story(), [({12: [[], []], 13: [[], []]}, {})], rng.choice((0, 0.1, 0.1, 0.5))
        clients, value = [0.0] * 3, itertools.count(1)
        times = []
        for _ in range(rng.randint(3, 6)):
            c = rng.randrange(3)
            sent = clients[c] + rng.random()
            clients[c] = answered = sent + rng.random() * 2
            times.append((rng.uniform(sent, answered), sent, answered))
        for _, sent, answered in sorted(times):
            wants = {"read": {"lists": sorted(rng.sample((12, 13), rng.randint(1, 2))), "names": rng.choice(([], [7]))}}
            if rng.random() < 0.6:
                wants["links"] = [[next(value), rng.choice((12, 13)), rng.choice((12, 13)), 5] for _ in range(rng.choice((0, 1, 1, 2)))]
                if rng.random() < 0.4 or not wants["links"]:
                    wants["claim"] = [7, 100 + next(value)]
            # What it sees can be a little old, and then its changes go in the newest state all the same.
            old = states[max(0, len(states) - 1 - rng.choice((0, 0, 0, 1, 2)))]
            answer = Pretend.run(Pretend.copy(old), wants)
            new = Pretend.copy(states[-1])
            is_done = not answer.startswith('{"error"') and not Pretend.run(new, wants).startswith('{"error"')
            fate = rng.random()
            if is_done and fate > unknown / 2:
                states.append(new)
            is_known = fate > unknown
            story.unit(wants, sent, answered if is_known else None, answer if is_known else None)
        return story

    def fits(self, units, in_time):
        """Whether any order gives everyone the answer they got. This knows nothing about edges or circles."""
        known = [u for u in units if u["answer"] is not None]
        maybe = [u for u in units if u["answer"] is None and (u["wants"].get("links") or u["wants"].get("claim"))]
        start = {12: [[], []], 13: [[], []]}, {}

        def go(state, left, optional):
            if not any(u["answer"] is not None for u in left):
                return True
            for u in left:
                # In real time, nobody goes before someone who was answered before they were sent.
                if in_time and any(v["answered"] is not None and v["answered"] < u["sent"] for v in left if v is not u):
                    continue
                new = Pretend.copy(state)
                answer = Pretend.run(new, u["wants"])
                is_refused = answer.startswith('{"error"')
                if u["answer"] is not None and answer != u["answer"]:
                    continue
                if go(state if is_refused else new, [v for v in left if v is not u], optional):
                    return True
            return False

        return go(start, known + maybe, None)

    def test_against_every_order(self):
        rng, said = random.Random(24), collections.Counter()
        for number in range(6000):
            story = self.small(rng)
            units = story.lines[1:]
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
                    links = [[v, x, y, p - (x == a and p > at[3]), q - (y == b and q > at[4]), c] for v, x, y, p, q, c in links if v != value]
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

    # Both workloads.

    def repeat_changed(self):
        later = {}
        for i, line in self.whole:
            later.setdefault(line["unit"], []).append(i)
        i = self.random.choice([i for those in later.values() for i in those[1:]])
        answer = json.loads(self.lines[i]["answer"])
        answer["changed"] = answer.get("changed", 0) + 1
        self.change(i, answer)


KINDS = {"lists": ("newest_entry_gone", "middle_entry_gone", "one_end_gone", "two_entries_swapped", "total_changed", "refused_value_seen", "saved_write_vanished", "name_freed", "repeat_changed")}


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
