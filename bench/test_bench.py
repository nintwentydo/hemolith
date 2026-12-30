"""Tests for the oracle and the runner. No database needed: python3 -m unittest discover -s bench"""

import contextlib
import io
import itertools
import json
import os
import random
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench  # noqa: E402
import oracle  # noqa: E402


def write_csv(folder, name, header, rows):
    with open(os.path.join(folder, name + ".csv"), "w") as f:
        f.write(header + "\n")
        f.writelines(",".join(map(str, r)) + "\n" for r in rows)


class Graph:
    """A small random friend graph, with a second, slower way to answer each question."""

    def __init__(self, seed, people, friendships):
        r = random.Random(seed)
        pairs = r.sample(list(itertools.combinations(range(1, people + 1), 2)), friendships)
        self.people = people
        self.since = {p: r.randint(1, 100) for p in pairs}
        with tempfile.TemporaryDirectory() as d:
            write_csv(d, "friendships", "a,b,since", [(a, b, s) for (a, b), s in self.since.items()])
            self.friends = oracle.Friends(d, people)

    def table(self, cutoff=0):
        """Floyd and Warshall's all-pairs distances."""
        far = 10**9
        n = self.people + 1
        d = [[0 if i == j else far for j in range(n)] for i in range(n)]
        for (a, b), s in self.since.items():
            if s >= cutoff:
                d[a][b] = d[b][a] = 1
        for k, i, j in itertools.product(range(1, n), repeat=3):
            d[i][j] = min(d[i][j], d[i][k] + d[k][j])
        return [[None if x == far else x for x in row] for row in d]


class OracleLinks(unittest.TestCase):
    def graphs(self):
        for seed, friendships in enumerate((5, 18, 30, 60, 120)):
            yield Graph(seed, 26, friendships)

    def test_friends_both_ways(self):
        for g in self.graphs():
            for p in range(1, g.people + 1):
                want = sorted([b for a, b in g.since if a == p] + [a for a, b in g.since if b == p])
                self.assertEqual(sorted(g.friends.of(p)), want)

    def test_distance(self):
        for g in self.graphs():
            table = g.table()
            for a, b in itertools.product(range(1, g.people + 1), repeat=2):
                self.assertEqual(oracle.distance(g.friends.of, a, b), table[a][b], (a, b))

    def test_distance_since_a_date(self):
        for g in self.graphs():
            for cutoff in (1, 40, 80, 101):
                table = g.table(cutoff)
                for a, b in itertools.product(range(1, g.people + 1), repeat=2):
                    got = oracle.distance(lambda p: g.friends.of_since(p, cutoff), a, b)
                    self.assertEqual(got, table[a][b], (a, b, cutoff))

    def test_within_three(self):
        for g in self.graphs():
            table = g.table()
            for p in range(1, g.people + 1):
                want = sum(1 for d in table[p][1:] if d in (1, 2, 3))
                self.assertEqual(oracle.within(g.friends, p, 3), want)

    def test_friends_of_friends(self):
        for g in self.graphs():
            mine = {p: set(g.friends.of(p)) for p in range(1, g.people + 1)}
            for p in mine:
                shared = [(-len(mine[p] & mine[q]), q) for q in mine if q != p and q not in mine[p]]
                want = [[q, -n] for n, q in sorted(shared) if n][:20]
                self.assertEqual(oracle.friends_of_friends(g.friends, p), want)


class OracleMarking(unittest.TestCase):
    """The checker has to notice each kind of wrong answer."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for d in ("pool", "got"):
            os.mkdir(self.path(d))
        write_csv(self.dir.name, "friendships", "a,b,since", [(1, 2, 10), (2, 3, 20), (1, 4, 30), (3, 4, 40)])

    def path(self, *p):
        return os.path.join(self.dir.name, *p)

    def mark(self, workload, question, right, given):
        for d, a in (("pool", right), ("got", given)):
            oracle.write(self.path(d), workload, [(question, a)])
        return oracle.compare(self.dir.name, self.path("pool"), self.path("got"))[1]

    def test_routes(self):
        for given, ok in [([1, 2, 3], True), ([1, 4, 3], True), ([1, 3], False), ([1, 5, 3], False), ([2, 3], False), (None, False)]:
            self.assertEqual(not self.mark("shortest_route", [1, 3], 2, given), ok, given)

    def test_route_that_exists_but_is_longer(self):
        self.assertTrue(self.mark("shortest_route", [1, 2], 1, [1, 4, 3, 2]))

    def test_route_where_there_is_none(self):
        self.assertTrue(self.mark("shortest_route", [1, 9], None, [1, 9]))
        self.assertFalse(self.mark("shortest_route", [1, 9], None, None))

    def test_filtered_route_uses_an_old_friendship(self):
        self.assertFalse(self.mark("filtered_route", [1, 3, 30], 2, [1, 4, 3]))
        self.assertTrue(self.mark("filtered_route", [1, 3, 30], 2, [1, 2, 3]))

    def test_plain_answers(self):
        self.assertFalse(self.mark("reachable_3", [1], 5, 5))
        self.assertTrue(self.mark("reachable_3", [1], 5, 6))
        self.assertTrue(self.mark("friends_of_friends", [1], [[2, 5], [3, 5]], [[3, 5], [2, 5]]))

    def test_missing_and_extra_answers(self):
        oracle.write(self.path("pool"), "reachable_3", [([1], 5), ([2], 6)])
        for answers in ([([1], 5)], [([1], 5), ([2], 6), ([3], 7)], [([2], 6), ([1], 5)]):
            oracle.write(self.path("got"), "reachable_3", answers)
            self.assertTrue(oracle.compare(self.dir.name, self.path("pool"), self.path("got"))[1], answers)


class Ledger(unittest.TestCase):
    def test_totals_after_writes(self):
        with tempfile.TemporaryDirectory() as d:
            write_csv(d, "orders", "id,customer,placed_at,status,total,note", [(1, 1, 5, "new", 70, "a"), (2, 1, 6, "new", 40, "b")])
            write_csv(d, "order_lines", "order,line,product,quantity,price", [(1, 1, 1, 3, 10), (1, 2, 2, 1, 40), (2, 1, 2, 1, 40)])
            start = {"orders": 2, "order_total": 110, "order_lines": 3, "line_quantity": 5, "line_value": 110, "stock": 1000}
            with open(os.path.join(d, "totals.json"), "w") as f:
                json.dump(start, f)
            ledger = {"orders": 1, "order_total": 20, "order_lines": 1, "line_quantity": 2, "line_value": 20, "deleted": [1]}
            path = os.path.join(d, "ledger.json")
            with open(path, "w") as f:
                json.dump(ledger, f)
            # Deleting an order doesn't put its stock back.
            self.assertEqual(oracle.after(d, d, path), {"orders": 2, "order_total": 60, "order_lines": 2, "line_quantity": 3,
                                                        "line_value": 60, "stock": 998})


def measurement(speeds, **changes):
    repeats = [{"per_second": s, "client_cores": 1.0} for s in speeds]
    return {"database": "postgres", "repeats": repeats, "wrong": 0, "errors": 0, "timeouts": 0, "client_cores_allowed": 4} | changes


class Runner(unittest.TestCase):
    def test_verdict(self):
        good = {"ok": True}
        self.assertEqual(bench.verdict(measurement([100, 101, 102]), good), "")
        self.assertIn("void", bench.verdict(measurement([100], wrong=1), good))
        self.assertIn("void: writes don't balance", bench.verdict(measurement([100]), {"ok": False}))
        unsure = {"ok": False, "off_by": {}, "read_back": {"wrong": 0}, "unknown_outcomes": 9}
        self.assertEqual("void: 9 writes had an unknown outcome", bench.verdict(measurement([100]), unsure))
        self.assertIn("void: writes don't balance", bench.verdict(measurement([100]), unsure | {"off_by": {"orders": -1}}))
        self.assertIn("timed out", bench.verdict(measurement([100], errors=2, timeouts=2), good))
        self.assertIn("unsteady", bench.verdict(measurement([50, 100, 101]), good))
        busy = measurement([100])
        busy["repeats"][0]["client_cores"] = 3.3
        self.assertIn("client was the limit", bench.verdict(busy, good))
        crowded = measurement([100])
        crowded["repeats"][0]["client_cores_busy"] = 3.9
        self.assertIn("client was the limit", bench.verdict(crowded, good))

    def test_notices_when_a_workload_lost_what_it_had_warmed_up(self):
        m = measurement([100, 100], clients=8, settling=[50, 900] + [1000] * 10)
        self.assertIn("under half the 1,000 a second", bench.verdict(m, None))
        self.assertEqual(bench.verdict(measurement([900, 900], clients=8, settling=[50, 900] + [1000] * 10), None), "")

    def test_notices_a_server_that_was_still_warming_up(self):
        climbing = [900, 1500, 1800, 1900, 2000, 2050, 2100, 2234, 2466, 2449, 2459]
        self.assertIn("still speeding up", bench.verdict(measurement([9000, 9000], clients=8, settling=climbing), None))
        self.assertFalse(bench.still_climbing([900, 1800] + [2000, 2010, 1990, 2005, 1500] * 3))
        self.assertTrue(bench.still_climbing([100, 200, 400]))

    def test_compare_marks_real_changes_and_skips_void_ones(self):
        def folder(d, speed, notes="", options=()):
            for w, n in (("order_by_id", ""), ("mixed", notes)):
                m = measurement([speed, speed]) | {"clients": 1, "notes": n}
                write = {"size": "small", "workload": w, "database": "postgres", "options": list(options), "measurements": [m]}
                os.makedirs(os.path.join(d, "small"), exist_ok=True)
                with open(os.path.join(d, "small", f"time-postgres{len(options)}-{w}.json"), "w") as f:
                    json.dump(write, f)

        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            folder(a, 300)
            folder(b, 100, "void: 3 wrong answers")
            folder(b, 900, options=["isolation=serializable"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                bench.compare(a, b)
        self.assertIn("-67% <-- more than the spread", out.getvalue())
        self.assertIn("void in one of them", out.getvalue())
        self.assertIn("Only in the second: 2", out.getvalue())

    def test_core_list(self):
        self.assertEqual(bench.core_list("24-27"), [24, 25, 26, 27])
        self.assertEqual(bench.core_list("1,4-5"), [1, 4, 5])

    def test_too_few_requests_for_a_percentile(self):
        self.assertEqual(bench.cell_time({"requests": 999, "p99_us": 5000}, "p99_us", 1000), "–")
        self.assertEqual(bench.cell_time({"requests": 1000, "p99_us": 5000}, "p99_us", 1000), "5.00")

    def test_lock_keeps_others_out(self):
        with tempfile.TemporaryDirectory() as d:
            path, order = os.path.join(d, "lock"), []

            def other():
                with bench.held_lock(path, False):
                    order.append("other")

            with bench.held_lock(path, False):
                t = threading.Thread(target=other)
                t.start()
                time.sleep(0.2)
                order.append("me")
            t.join()
            self.assertEqual(order, ["me", "other"])


if __name__ == "__main__":
    unittest.main()
