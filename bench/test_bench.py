"""Tests for the oracle and the runner. No database needed: python3 -m unittest discover -s bench"""

import argparse
import contextlib
import glob
import io
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import warnings

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import again  # noqa: E402
import bench  # noqa: E402
import oracle  # noqa: E402
import trouble  # noqa: E402


def write_csv(folder, name, header, rows):
    with open(os.path.join(folder, name + ".csv"), "w") as f:
        f.write(header + "\n")
        f.writelines(",".join(map(str, r)) + "\n" for r in rows)


class LateAnswers(unittest.TestCase):
    """When a request gets no answer, the runner looks at the server while it's still there."""

    def test_a_late_line_is_passed_on_and_left_out(self):
        proc = subprocess.Popen(["printf", "RESULT a\\nLATE order_by_id with 8 clients\\nRESULT b\\nDONE\\n"], stdout=subprocess.PIPE, text=True)
        late = []
        self.assertEqual(bench.expect(proc, "DONE", late=late.append), ["RESULT a", "RESULT b"])
        self.assertEqual(late, ["order_by_id with 8 clients"])
        proc.wait()
        proc.stdout.close()

    def test_it_says_what_each_thread_waits_for(self):
        # A program that waits for one lock with one thread, and works with another.
        code = "import threading, time\nx = threading.Lock(); x.acquire(); threading.Thread(target=x.acquire, daemon=True).start(); print('go', flush=True)\nwhile True: pass"
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            bench.expect(proc, "go")
            with tempfile.TemporaryDirectory() as group:
                with open(os.path.join(group, "cgroup.procs"), "w") as f:
                    f.write(f"{proc.pid}\n")
                looks = bench.threads_of(group).split("\n\n")[:3]
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()
        for look in looks:
            threads = [line.split() for line in look.split("\n") if line.startswith(str(proc.pid))]
            self.assertEqual(len(threads), 2, look)
            self.assertTrue(any(t[2] == "S" and t[4].startswith("futex") for t in threads), look)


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

    def test_checking_nothing_is_a_problem(self):
        self.assertIn("nothing was checked", oracle.compare(self.dir.name, self.path("pool"), self.path("got"), ["insert_order"])[1])

    def test_missing_and_extra_answers(self):
        oracle.write(self.path("pool"), "reachable_3", [([1], 5), ([2], 6)])
        for answers in ([([1], 5)], [([1], 5), ([2], 6), ([3], 7)], [([2], 6), ([1], 5)]):
            oracle.write(self.path("got"), "reachable_3", answers)
            self.assertTrue(oracle.compare(self.dir.name, self.path("pool"), self.path("got"))[1], answers)


class Ledger(unittest.TestCase):
    ORDERS = [(1, 1, 5, "sent", 70, "a"), (2, 1, 6, "paid", 40, "b"), (3, 2, 7, "paid", 10, "c")]
    LINES = [(1, 1, 1, 3, 10), (1, 2, 2, 1, 40), (2, 1, 2, 1, 40), (3, 1, 5, 1, 10)]

    def after(self, changes=False, **ledger):
        with tempfile.TemporaryDirectory() as d:
            write_csv(d, "orders", "id,customer,placed_at,status,total,note", self.ORDERS)
            write_csv(d, "order_lines", "order,line,product,quantity,price", self.LINES)
            start = {"stock": 1000}
            for name in ("orders", "order_lines"):
                start |= oracle.part_of_totals((d, name))
            nothing = dict.fromkeys(("orders", "order_total", "order_lines", "line_quantity", "line_value", "line_products", "order_ids"), 0)
            for name, value in (("totals.json", start), ("ledger.json", nothing | {"deleted": None, "updated": None} | ledger)):
                with open(os.path.join(d, name), "w") as f:
                    json.dump(value, f)
            return oracle.after(d, d, os.path.join(d, "ledger.json"), changes)

    def test_totals_before_any_write(self):
        self.assertEqual(self.after(), {
            "orders": 3, "order_total": 120, "orders sent": 1, "order_ids sent": 1, "orders paid": 2, "order_ids paid": 5, "orders new": 0,
            "order_ids new": 0, "order_lines": 4, "line_quantity": 6, "line_value": 120, "line_products": 3 + 2 + 2 + 5, "stock": 1000})

    def test_totals_after_writes(self):
        # Order 9 is new, with two of product 4 at 10 each. Order 1 is deleted, which doesn't put its stock back. Order 3 changes status.
        got = self.after(orders=1, order_total=20, order_lines=1, line_quantity=2, line_value=20, line_products=8, order_ids=9,
                         deleted=[1], updated={"3": "on hold"})
        self.assertEqual(got, {
            "orders": 3, "order_total": 70, "orders sent": 0, "order_ids sent": 0, "orders paid": 1, "order_ids paid": 2, "orders new": 1,
            "order_ids new": 9, "orders on hold": 1, "order_ids on hold": 3, "order_lines": 3, "line_quantity": 4, "line_value": 70,
            "line_products": 2 + 5 + 8, "stock": 998})

    def test_an_order_changed_and_then_deleted(self):
        got = self.after(deleted=[3], updated={"3": "on hold"})
        self.assertEqual((got["orders"], got["orders paid"], got["order_ids paid"], got.get("orders on hold", 0)), (2, 1, 2, 0))

    def test_quick_changes(self):
        got = self.after(changes=True, orders=1, order_total=20, order_lines=1, line_quantity=2, line_value=20, line_products=8, order_ids=9)
        self.assertEqual({k: v for k, v in got.items() if k.startswith("new_")}, {
            "new_orders": 1, "new_order_total": 20, "new_order_lines": 1, "new_line_quantity": 2, "new_line_value": 20, "new_line_products": 8})
        self.assertEqual((got["orders"], got["order_lines"], got["stock"], got["orders new"], got["orders paid"]), (4, 5, 998, 1, 2))
        self.assertNotIn("order_total", got)


class AwkwardCases(unittest.TestCase):
    """tiny has to hold questions that catch a slightly wrong rule. This checks the count that `answers` insists on."""

    def count(self, times, since):
        with tempfile.TemporaryDirectory() as d:
            write_csv(d, "people", "id,name,city,joined", [(i, "x", "y", 0) for i in range(1, 5)])
            write_csv(d, "friendships", "a,b,since", [(1, 2, 10), (2, 3, since), (1, 4, 50), (3, 4, 50)])
            write_csv(d, "orders", "id,customer,placed_at,status,total,note", [(i, 1, t, "new", 1, "n") for i, t in enumerate(times, 1)])
            write_csv(d, "posts", "id,author,created_at,text", [(i, 2, t, "words") for i, t in enumerate(times, 1)])
            oracle.write(d, "customer_orders", [([1], None), ([2], None)])
            oracle.write(d, "friend_feed", [([1], None), ([4], None)])
            oracle.write(d, "filtered_route", [([2, 3, 20], 1)])
            return list(oracle.awkward(d, d).values())

    def test_counts_only_real_ties(self):
        self.assertEqual(self.count(range(12), 30), [0, 0, 0, 0, 0, 0])
        self.assertEqual(self.count([5, 5, *range(10, 20)], 30), [0, 0, 0, 0, 0, 0])  # the tie is below the ten that are shown
        self.assertEqual(self.count([1, *range(10, 19), 18, 19], 30), [1, 0, 1, 0, 0, 0])
        self.assertEqual(self.count([1, 10, 10, *range(11, 20)], 20), [0, 1, 0, 1, 1, 0])

    def test_counts_friendships_that_are_just_too_early(self):
        self.assertEqual(self.count(range(12), 19)[4:], [0, 1])
        self.assertEqual(self.count(range(12), 18)[4:], [0, 0])

    def test_too_few_is_an_error(self):
        with contextlib.redirect_stdout(io.StringIO()):
            oracle.need_awkward({"a": 10, "b": 11})
            with self.assertRaises(SystemExit):
                oracle.need_awkward({"a": 9, "b": 11})


WARM = [{"seconds": 5, "per_second": 100, "cpu_us": 9, "reads": 0}] * 4


def measurement(speeds, **changes):
    repeats = [{"per_second": s, "client_cores": 1.0} for s in speeds]
    return {"database": "postgres", "repeats": repeats, "wrong": 0, "errors": 0, "timeouts": 0, "client_cores_allowed": 4, "settling": WARM} | changes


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

    @staticmethod
    def settling(*stretches):
        return [{"seconds": 5, "per_second": s, "cpu_us": cpu, "reads": reads} for s, cpu, reads in stretches]

    def test_notices_when_a_workload_lost_what_it_had_warmed_up(self):
        settled = self.settling((900, 9, 0), (1000, 8, 0), (1000, 8, 0), (1000, 8, 0), (1000, 8, 0))
        self.assertIn("under half the 1,000 a second", bench.verdict(measurement([100, 100], clients=32, settling=settled), None))
        self.assertEqual(bench.verdict(measurement([900, 900], clients=32, settling=settled), None), "")
        # It settles with 32 clients, so fewer clients being slower says nothing.
        self.assertEqual(bench.verdict(measurement([100, 100], clients=8, settling=settled), None), "")

    def test_notices_a_server_that_was_still_warming_up(self):
        def notes(*stretches):
            return bench.verdict(measurement([9000, 9000], clients=8, settling=self.settling(*stretches)), None)

        # Starved, so its speed is level, but requests are getting cheaper.
        self.assertIn("still speeding up", notes((1000, 400, 0), (1000, 350, 0), (1000, 300, 0), (1000, 250, 0)))
        self.assertIn("still speeding up", notes((1000, 300, 2.5), (1000, 300, 2.0), (1000, 300, 1.5), (1000, 300, 1.2)))  # filling its cache
        self.assertEqual("", notes((1000, 300, 0.03), (2500, 295, 0.0), (400, 340, 0.0), (2500, 290, 0.01)))  # only the crowd changed
        self.assertIn("too briefly", notes((1000, 300, 0), (1000, 300, 0), (1000, 300, 0)))
        self.assertIn("too briefly", notes())
        self.assertIn("too briefly", bench.verdict(measurement([9000, 9000], settling=None), None))

    def test_compare_marks_real_changes_and_skips_void_ones(self):
        made = {"data": "d", "answers": "q"}

        def folder(d, speed, notes="", options=()):
            for w, n in (("order_by_id", ""), ("mixed", notes)):
                m = measurement([speed, speed]) | {"clients": 1, "notes": n, "wrong": 3 if n else 0}
                write = {"size": "small", "workload": w, "database": "postgres", "options": list(options), "measurements": [m], "depends_on": made, "balance": {"ok": True}}
                os.makedirs(os.path.join(d, "small"), exist_ok=True)
                with open(os.path.join(d, "small", f"time-postgres{len(options)}-{w}.json"), "w") as f:
                    json.dump(write, f)

        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for d in (a, b):
                bench.write_json(os.path.join(d, "small", "check-postgres.json"), {"wrong": False, "depends_on": made})
                bench.write_json(os.path.join(d, "small", "safety-postgres.json"), {"ok": True, "depends_on": made})
            folder(a, 300)
            folder(b, 100, "void: 3 wrong answers")
            folder(b, 900, options=["isolation=serializable"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                bench.compare(a, b, a)
        self.assertIn("-67% <-- more than the spread", out.getvalue())
        self.assertIn("nothing to compare: the second is void: 3 wrong answers", out.getvalue())
        self.assertIn("Only in the second: 2", out.getvalue())

    def test_says_so_when_thrown_away_repeats_would_change_the_result(self):
        slow, close = measurement([100, 102], thrown_away=[{"per_second": 20}] * 2), measurement([100, 102], thrown_away=[{"per_second": 95}])
        self.assertIn("2 frozen repeats run again. Counting those too, the median is 60", bench.verdict(slow, None))
        self.assertEqual("1 frozen repeats run again", bench.verdict(close, None))

    def test_the_first_table_marks_every_number_that_is_not_safe_to_lean_on(self):
        self.assertFalse(bench.shaky(measurement([100, 102])))
        self.assertTrue(bench.shaky(measurement([100, 150])))
        self.assertTrue(bench.shaky(measurement([100, 102], thrown_away=[{"per_second": 20}] * 2)))
        self.assertFalse(bench.shaky(measurement([100, 102], thrown_away=[{"per_second": 95}])))
        self.assertTrue(bench.shaky(measurement([100, 102], settling=WARM[:3])))
        self.assertTrue(bench.shaky(measurement([100, 102], settling=[])))
        self.assertTrue(bench.shaky(measurement([100, 102], settling=[w | {"cpu_us": 9 - i} for i, w in enumerate(WARM)])))
        self.assertTrue(bench.shaky(measurement([100, 102], odd=["settings"])))

    def test_notices_results_that_were_not_made_the_same_way(self):
        now = {"a": {"image": "i", "loading": "l", "settings": "s", "client": "c"}, "b": {"image": "j", "loading": None, "settings": None, "client": "c"}}
        made = {"data": "d", "preset": {"repeats": 3}, "clients": "1,8", "limit": 10, "options": [], "client_cores": "4-7"}

        def odd(*changes):
            files = [{"database": "a", "client": "c", "depends_on": made | {"image": "i", "loading": "l", "settings": "s"}} for _ in range(3)]
            files.append({"database": "b", "client": "c", "depends_on": made | {"image": "j", "loading": None, "settings": None, "client_cores": "0-3"}})
            for number, change in changes:
                files[number] = files[number] | {k: v for k, v in change.items() if k in ("client", "database", "options")}
                files[number]["depends_on"] = files[number]["depends_on"] | {k: v for k, v in change.items() if k not in ("client", "database")}
            return bench.made_differently(files, now)

        self.assertEqual(odd(), [[], [], [], []])
        self.assertEqual(odd((1, {"settings": "old"})), [[], ["settings"], [], []])
        self.assertEqual(odd(*((i, {"settings": "old"}) for i in range(3))), [["settings"]] * 3 + [[]])  # all alike, and none like the repo
        self.assertEqual(odd((3, {"preset": {"repeats": 5}})), [[], [], [], ["preset"]])
        self.assertEqual(odd((0, {"client": None})), [["client"], [], [], []])
        self.assertEqual(odd((2, {"client_cores": "8-9"})), [[], [], ["client_cores"], []])
        self.assertEqual(odd((2, {"database": "a+serializable", "options": ["isolation=serializable"]})), [[], [], [], []])

    def test_checking_a_few_workloads(self):
        with tempfile.TemporaryDirectory() as d:
            b, asked = self.bench(d), []
            for db in b.spec["databases"]:
                b.mark("check", db)
            b.check_one = lambda db: asked.append(db["name"]) or True
            b.check()
            self.assertEqual(asked, [])  # all done before
            b.args.workloads = "bogus"
            with self.assertRaises(SystemExit):
                b.check()
            b.args.workloads = "mixed"
            b.check()
            self.assertEqual(asked, ["a", "b", "c", "d"])
            self.assertTrue(all(b.changed("check", db) == [] for db in b.spec["databases"]))  # the markers are still there

    def test_names_what_a_step_depends_on_that_changed(self):
        old = {"data": "a", "clients": "1,8", "options": []}
        self.assertEqual(bench.differences(old, dict(old)), [])
        self.assertEqual(bench.differences(old, old | {"data": "b", "limit": 10}), ["data", "limit"])
        self.assertEqual(bench.differences(None, old), ["clients", "data", "options"])  # from before we kept any

    def bench(self, folder, **args):
        """A Bench with a made-up driver behind it."""
        real = {"image": "x", "is_database": True, "label": "", "load_options": ["batch"]}
        spec = {"databases": [real | {"name": "a"}, real | {"name": "b"}, real | {"name": "c", "embedded": True, "load_options": ["cache_size"]}, real | {"name": "d", "is_database": False}],
                "workloads": ["order_by_id", "customer_orders", "friend_feed", "insert_order", "mixed"], "writes": ["insert_order", "mixed"]}
        args = {"work": folder, "size": "small", "data": folder, "results": folder, "preset": "first", "name": "", "db": "", "workloads": "", "tag": "",
                "clients": "1,8,32", "again": False, "no_lock": False, "turn": 240, "opt": [], "limit": 10, "settle": None, "server_cores": "24-27", "client_cores": "28-31",
                "quiet_sets": "0-3:4-7/8-11:4-7", "work_cores": "0-23", "program": None, "program_commit": None} | args
        b = bench.Bench(argparse.Namespace(**args))
        b._spec = spec
        for path, text in ((os.path.join(b.csv, "manifest.json"), "{}"), (os.path.join(b.pool, "order_by_id.jsonl"), "{}\n" * 9)):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)
        return b

    def test_each_turn_has_at_most_three_databases_and_one_of_each(self):
        with tempfile.TemporaryDirectory() as d:
            for args in ({}, {"no_lock": True}, {"size": "large"}):
                turns = self.bench(d, **args).turns()
                for turn in turns:
                    names = [db["name"] for db, _ in turn]
                    self.assertEqual(len(names), len(set(names)))
                    self.assertLessEqual(len(names), 3)
                asked = sorted((db["name"], w) for t in turns for db, ws in t for w in ws)
                self.assertEqual(len(asked), 3 * 5 + 3)  # the stand-in is asked three of the four it usually gets
                self.assertEqual(len(asked), len(set(asked)))

    def test_databases_stay_level_in_case_the_run_is_stopped(self):
        with tempfile.TemporaryDirectory() as d:
            for args in ({}, {"no_lock": True}, {"size": "large"}, {"size": "large", "no_lock": True}):
                b = self.bench(d, **args)
                # As many databases and workloads as there really are, because fewer than a turn has places for would always be level.
                names = ["order_by_id", "customer_by_email", "customer_orders", "insert_order", "place_order", "update_order", "delete_order", "mixed",
                         "products_by_category", "friends_of_friends", "reachable_3", "shortest_route", "filtered_route", "friend_feed"]
                spec = b.spec | {"workloads": names, "writes": names[3:8]}
                spec["databases"] = [next(x for x in spec["databases"] if x["is_database"]) | {"name": n} for n in "abce"] + [x for x in spec["databases"] if not x["is_database"]]
                with unittest.mock.patch.object(bench.Bench, "spec", spec):
                    turns = b.turns()
                # Results are only saved after a turn, so this is the most that a stop can lose.
                self.assertLessEqual(max(sum(len(ws) for _, ws in turn) for turn in turns), 9)
                jobs = {n: [] for n in "abce"}
                for turn in turns:
                    for db, ws in turn:
                        if db["is_database"]:
                            jobs[db["name"]].append(ws)
                    ahead, behind = max(jobs.values(), key=len), min(jobs.values(), key=len)
                    self.assertLessEqual(len(ahead) - len(behind), 1, args)
                    self.assertEqual(ahead[:len(behind)], behind, args)  # they've done the same ones
            kind = lambda w: "write" if w in spec["writes"] else "friends" if w in bench.FRIEND_WORKLOADS else "shop"
            self.assertEqual([kind(ws[0]) for ws in jobs["a"][:3]], ["shop", "write", "friends"])

    def test_a_result_is_timed_again_when_anything_changes(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.bench(d)
            db = b.spec["databases"][0]
            bench.write_json(b.result_path(db, "mixed"), {"measurements": [{"notes": "", "clients": n} for n in b.counts()], "depends_on": b.depends_on("time", db)})
            self.assertTrue(b.timed(db, "mixed"))
            for change in ({"preset": "final"}, {"clients": "1"}, {"server_cores": "0-3"}, {"client_cores": "0-3"}, {"opt": ["a=b"]}, {"limit": 5}, {"settle": 9}):
                self.assertFalse(self.bench(d, **change).timed(db, "mixed"), change)
            with open(os.path.join(b.csv, "manifest.json"), "w") as f:
                f.write("{ }")
            self.assertFalse(b.timed(db, "mixed"))

    def test_a_step_runs_again_when_the_data_changes(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            b = self.bench(d)
            db = b.spec["databases"][0]
            self.assertFalse(b.skip("load", db))
            b.mark("load", db)
            self.assertTrue(b.skip("load", db))
            with open(os.path.join(b.csv, "manifest.json"), "w") as f:
                f.write("{ }")
            self.assertEqual(b.changed("load", db), ["data"])
            with self.assertRaises(SystemExit):
                b.fresh(db, "copy")
            self.assertFalse(b.skip("load", db))

    def test_data_is_made_again_when_the_generator_changes(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as code:
            b = self.bench(d)
            with unittest.mock.patch.object(bench, "DRIVER_DIR", code):
                for text, changed in (("one", None), ("one", []), ("two", ["generator"])):
                    with open(os.path.join(code, "gen.go"), "w") as f:
                        f.write(text)
                    self.assertEqual(b.changed("gen"), changed)
                    if changed is None:
                        b.mark("gen")

    def test_refuses_a_workload_it_does_not_know(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(SystemExit):
            self.bench(d, workloads="order_by_id,order_by_name").workloads()

    def test_no_two_settle_in_one_place(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.bench(d)
            now, most, embedded, lock = [], [], [], threading.Lock()

            def settle(is_embedded):
                with b.quiet_place(is_embedded) as cores:
                    with lock:
                        self.assertNotIn(cores, [c for c, _ in now])
                        now.append((cores, is_embedded))
                        most.append(len(now))
                        embedded.append(sum(e for _, e in now))
                    time.sleep(0.05)
                    with lock:
                        now.remove((cores, is_embedded))

            bench.at_once([lambda e=e: settle(e) for e in (True, True, False, False)])
            self.assertEqual((len(most), max(most), max(embedded)), (4, 2, 1))

    def test_clears_what_a_killed_run_left_and_nothing_else(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        with tempfile.TemporaryDirectory() as d:
            b = self.bench(d)
            home = os.path.join(b.home, "sqlite")
            keep = {"loaded", "answers", f"timing-{os.getpid()}-1", f"check-{os.getpid()}"}
            for name in keep | {f"timing-{gone.pid}-2", f"check-{gone.pid}", f"out-{gone.pid}-0", f"safety-{gone.pid}"}:
                os.makedirs(os.path.join(home, name))
            b.clear_leftovers(home)
            self.assertEqual(set(os.listdir(home)), keep)

    def test_a_bigger_job_has_a_longer_estimate(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(bench.Bench, "spec", self.bench(d).spec):
            hours = []
            for sizes, preset in ((["tiny"], "first"), (["small"], "first"), (["small"], "final"), (["small", "large"], "final")):
                text = bench.estimate(self.bench(d, preset=preset).args, sizes)
                for size in ("tiny", *sizes):
                    self.assertIn(size, text)
                hours.append(float(re.match(r"about ([0-9.]+) hours", text)[1]))
            self.assertEqual(hours, sorted(set(hours)))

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


class Failures(unittest.TestCase):
    """One database that fails is written down as what it is, and the others go on."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        out = io.StringIO()
        redirect = contextlib.redirect_stdout(out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.said = out

    def bench(self, **args):
        return Runner.bench(None, self.dir, **args)

    def loaded(self, b):
        for db in b.spec["databases"]:
            b.mark("load", db)
        return b

    def failure(self, *parts):
        return bench.read_json(os.path.join(self.dir, "small", "-".join(["failed", *parts]) + ".json"))

    def test_the_others_go_on_and_only_they_are_done(self):
        b = self.loaded(self.bench())
        asked = []

        def check_one(db):
            asked.append(db["name"])
            b.last_problems = ["WRONG order_by_id [7]"]
            if db["name"] == "a":
                raise bench.Trouble("stopped by itself", "exit code 101")
            return db["name"] != "b"

        b.check_one = check_one
        with self.assertRaises(bench.SomeFailed) as e:
            b.check()
        self.assertEqual(str(e.exception), "check failed for a, b")
        self.assertEqual(asked, ["a", "b", "c", "d"])
        self.assertEqual((self.failure("check", "a")["kind"], self.failure("check", "a")["why"]), ("stopped by itself", "exit code 101"))
        self.assertEqual((self.failure("check", "b")["kind"], self.failure("check", "b")["why"]), ("gave a wrong answer", "WRONG order_by_id [7]"))
        self.assertIsNone(b.changed("check", b.spec["databases"][0]))  # so the next run tries it again
        # Once it works, nothing is left that says it failed.
        b.check_one = lambda db: True
        b.check()
        self.assertEqual([p for p in os.listdir(os.path.join(self.dir, "small")) if p.startswith("failed-")], [])

    def test_a_step_that_was_done_stops_counting_when_it_fails(self):
        b = self.loaded(self.bench())
        db = b.spec["databases"][0]
        b.mark("check", db, result={"wrong": False})
        b.args.again, b.args.db, b.check_one = True, "a", lambda db: False
        b.last_problems = []
        with self.assertRaises(bench.SomeFailed):
            b.check()
        self.assertIsNone(b.changed("check", db))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "small", "check-a.json")))

    def test_being_told_to_stop_is_not_a_failure(self):
        b = self.loaded(self.bench())

        def stop(db):
            raise bench.Stopped("told to stop")

        b.check_one = stop
        with self.assertRaises(bench.Stopped):
            b.check()
        self.assertEqual(glob.glob(os.path.join(self.dir, "small", "failed-*")), [])

    def test_threads_that_lose_their_server_when_we_stop_have_not_failed(self):
        b = self.bench()
        bench.STOPPING.set()
        self.addCleanup(bench.STOPPING.clear)
        b.failed("plant", b.spec["databases"][0], bench.Trouble("stopped by itself", "exit code 137"))
        self.assertEqual(glob.glob(os.path.join(self.dir, "small", "failed-*")), [])
        self.assertNotIn("FAILED", self.said.getvalue())

    def test_being_told_to_stop_twice_at_once_still_stops_once(self):
        # systemd tells the whole group and `timeout` passes it on, so the second can come in the middle of the first, or of the clearing up
        program = """if True:
            import os, signal, threading, time
            import bench

            class Flag(threading.Event):
                def set(self):
                    with self._cond:  # where a second signal has to wait for ever
                        os.kill(os.getpid(), signal.SIGTERM)
                        time.sleep(0.01)
                        self._flag = True

            bench.STOPPING = Flag()
            signal.signal(signal.SIGTERM, bench.told_to_stop)
            try:
                try:
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(10)
                finally:
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(0.01)
                    print("cleared up")
            except bench.Stopped as e:
                print(e, bench.STOPPING.is_set())
            os.execvp("sh", ["sh", "-c", "kill -TERM $$; echo a command that ignores it"])
            """
        got = subprocess.run([sys.executable, "-u", "-c", program], cwd=os.path.dirname(os.path.abspath(bench.__file__)), capture_output=True, text=True, timeout=20)
        self.assertEqual(got.stdout, "cleared up\ntold to stop by SIGTERM True\n", got.stderr)

    def test_a_run_that_is_stopped_leaves_no_program_behind(self):
        # The one that timing starts runs in another thread, which never gets to its own clearing up
        program = """if True:
            import atexit, os, signal, subprocess, threading, time
            import bench

            bench.capture = lambda *_, **__: ""
            atexit.register(bench.clean_up)
            signal.signal(signal.SIGTERM, bench.told_to_stop)

            def job():
                p = subprocess.Popen(["sleep", "60"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                print(p.pid, flush=True)
                p.wait()

            threading.Timer(0.3, os.kill, [os.getpid(), signal.SIGTERM]).start()
            bench.at_once([job, job])
            """
        got = subprocess.run([sys.executable, "-c", program], cwd=os.path.dirname(os.path.abspath(bench.__file__)), capture_output=True, text=True, timeout=20)
        pids = got.stdout.split()
        self.assertEqual(len(pids), 2, got.stderr)

        def going(pid):
            try:
                return "sleep" in bench.text_of(f"/proc/{pid}/cmdline")
            except OSError:
                return False

        time.sleep(0.2)
        left = [p for p in pids if going(p)]
        for p in left:
            os.kill(int(p), 9)
        self.assertEqual(left, [])

    def test_a_thread_gets_no_program_once_we_have_been_told_to_stop(self):
        # By then the clearing up may have been and gone. The main thread still needs `docker` to do it
        bench.STOPPING.set()
        self.addCleanup(bench.STOPPING.clear)
        began = []
        with self.assertRaises(bench.Stopped):
            bench.at_once([lambda: began.append(bench.begin(["sleep", "60"]))])
        self.assertEqual(began, [])
        self.assertEqual(bench.capture(["echo", "still works"]), "still works\n")

    def test_what_a_program_started_ends_with_it(self):
        # The oracle has a pool of workers, and they'd go on writing answers in a folder that the next run uses
        child = "import os, time; pid = os.fork(); print(pid or '', end='', flush=True); time.sleep(60)"
        for stop in (bench.clean_up, lambda: self.assertRaises(subprocess.TimeoutExpired, bench.wait_for, p, 0.1)):
            p = bench.begin([sys.executable, "-c", child], stdout=subprocess.PIPE)
            worker = int(os.read(p.stdout.fileno(), 20))
            with unittest.mock.patch.object(bench, "capture", lambda *a, **k: ""):
                stop()
            p.wait(5)
            p.stdout.close()
            time.sleep(0.1)
            self.assertFalse(os.path.exists(f"/proc/{worker}") and " Z " not in bench.text_of(f"/proc/{worker}/stat"))

    def test_a_server_that_takes_a_connection_and_says_nothing_never_started(self):
        b = self.bench(port_shift=0, quiet_client_cores="0")
        b.start_seconds, b.driver_command = 0.3, lambda *a, **k: ["sleep", "20"]
        began = time.time()
        with unittest.mock.patch.object(bench, "capture", lambda *a, **k: "true\n"):
            self.assertFalse(b.wait_until_ready(b.spec["databases"][0]))
        self.assertLess(time.time() - began, 5)

    def test_other_questions_have_to_be_checked_and_timed_again(self):
        b = self.loaded(self.bench())
        db, asked = b.spec["databases"][0], os.path.join(b.pool, "order_by_id.jsonl")

        def questions(n):
            with open(asked, "w") as f:
                f.write("{}\n" * n)

        questions(300)
        b.mark("answers", answers=b.pool_id())
        b.mark("check", db, result={})
        made = b.depends_on("time", db)
        bench.write_json(b.result_path(db, "order_by_id"), {"depends_on": made, "measurements": []})
        self.assertEqual((b.changed("answers"), b.changed("check", db), b.stands(db, "order_by_id")), ([], [], True))
        questions(1)
        self.assertEqual((b.changed("answers"), b.changed("check", db), b.stands(db, "order_by_id")), (["questions"], ["answers"], False))
        # An older result never kept which questions it was asked. The questions can say so themselves, if they were checked before it and haven't changed
        old = {k: v for k, v in b.depends_on("time", db).items() if k != "answers"}
        for started, right in (("2099-01-01T00:00:00Z", True), ("2020-01-01T00:00:00Z", False)):
            b.mark("check", db, result={})
            bench.write_json(b.result_path(db, "order_by_id"), {"depends_on": old, "measurements": [{"started": started, "notes": "", "clients": n} for n in b.counts()]})
            self.assertEqual((b.stands(db, "order_by_id"), b.timed(db, "order_by_id")), (right, right))
        bench.write_json(b.result_path(db, "order_by_id"), {"depends_on": old, "measurements": [{"started": "2099-01-01T00:00:00Z", "notes": "", "clients": n} for n in b.counts()]})
        questions(2)
        self.assertFalse(b.stands(db, "order_by_id"))
        questions(1)
        self.assertTrue(b.stands(db, "order_by_id"))
        self.assertEqual(bench.other_way({"depends_on": made}, {"depends_on": b.depends_on("check", db)}, "its answers were checked"),
                         ["void: its answers were checked with different questions"])

    def test_an_option_for_loading_reaches_the_client_and_makes_it_load_again(self):
        b = self.bench(opt=["batch=10", "log_mb=64"], quiet_client_cores="0", db="a")
        db, ran = b.databases()[0], []
        b.server_for_loading, b.wrong_rows = lambda *a: contextlib.nullcontext(), lambda got: None
        b.within = lambda db, command, c, **k: ran.append(c) or argparse.Namespace(returncode=0, stdout="{}")
        b.load()
        words = next(c for c in ran if "load" in c)
        self.assertEqual([words[i + 1] for i, w in enumerate(words) if w == "-opt"], ["batch=10", "log_mb=64"])
        self.assertEqual(b.changed("load", db), [])
        b.args.opt = ["batch=10"]  # the size of its log makes no difference to what's loaded
        self.assertEqual(b.changed("load", db), [])
        for other in (["batch=1000"], []):
            b.args.opt = other
            self.assertEqual(b.changed("load", db), ["loading_options"])
        # Each loader has its own. And a second configuration takes what's loaded as it is, because that belongs to the first
        b.mark("load", b.spec["databases"][2])
        for other, name, changed in ((["batch=1000"], "c", []), (["cache_size=-1000"], "c", ["loading_options"]), (["cache_size=-1000", "batch=10"], "a", [])):
            b.args.opt = other
            self.assertEqual(b.changed("load", next(d for d in b.spec["databases"] if d["name"] == name)), changed, other)
        second = self.bench(opt=["cache_size=-1000", "batch=1000"], tag="+other")
        self.assertEqual([second.changed("load", d) for d in (db, b.spec["databases"][2])], [[], []])
        self.assertEqual(second.depends_on("time", db)["loading_options"], ["batch=10"])

    def test_a_path_with_brackets_is_a_path(self):
        b = self.bench(data=os.path.join(self.dir, "data[1]"), results=os.path.join(self.dir, "results[1]"))
        db, was = b.spec["databases"][0], b.pool_id()
        with open(os.path.join(b.pool, "order_by_id.jsonl"), "w") as f:
            f.write("{}\n")
        self.assertNotIn(b.pool_id(), (was, None))
        b.failed("time", db, bench.Trouble("stopped by itself", "exit code 1"), "mixed")
        self.assertEqual([x["workload"] for x in bench.results_in(b.raw, b.args.data)[1]], ["mixed"])
        # With no questions at all, nothing can be checked or timed, and no earlier check counts
        b.mark("answers", answers=b.pool_id())
        b.mark("check", db)
        os.unlink(os.path.join(b.pool, "order_by_id.jsonl"))
        self.assertEqual((b.pool_id(), b.changed("answers")), (None, ["questions"]))
        self.assertRaisesRegex(SystemExit, "there are no questions in", b.changed, "check", db)

    def test_flushes_are_counted_with_the_options_that_are_timed(self):
        b = self.bench(opt=["synchronous=OFF"], quiet_cores="0", port_shift=0)
        b.server, b.make_way, asked = lambda *a, **k: contextlib.nullcontext(), lambda name: None, []

        def drive(db, command, **how):
            asked.append((command, how["options"]))
            raise KeyError

        b.drive = drive
        for unsafe, options in ((False, ["synchronous=OFF"]), (True, ["synchronous=OFF"] * 2)):
            self.assertRaises(KeyError, b.flushes_seen, b.spec["databases"][2], None, unsafe, 1)
            self.assertEqual(asked.pop(), ("settings", options))

    def test_a_wrong_answer_counts_also_when_a_later_question_failed(self):
        b = self.loaded(self.bench(quiet_cores="0", port_shift=0))
        said = {"stdout": "  order_by_id 1 wrong before it failed x\nCAN'T order_by_id: question 2: connection failed\n", "stderr": "1 wrong answers\n", "returncode": 1}
        b.server, b.driver_command = lambda *a, **k: contextlib.nullcontext(), lambda *a, **k: []
        b.within, b.drive = lambda *a, **k: argparse.Namespace(**said), lambda *a, **k: '{"tried": 6, "problems": []}'
        with unittest.mock.patch.object(bench, "run", lambda *a, **k: argparse.Namespace(returncode=0, stdout="every answer is right\n", stderr="")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(b.ask_and_mark(b.spec["databases"][0], None, self.dir, self.dir))
        self.assertTrue(bench.read_json(os.path.join(self.dir, "small", "check-a.json"))["wrong"])

    def test_a_second_configuration_needs_proof_of_its_own(self):
        usual, other = self.bench(), self.bench(tag="+other", opt=["feed=plain"])
        db = self.loaded(usual).spec["databases"][0]
        for step in ("check", "safety"):
            usual.mark(step, db, result={"ok": True})
            self.assertEqual((usual.changed(step, db), other.changed(step, db)), ([], None))
            other.mark(step, db, result={"ok": True})
            self.assertEqual((usual.changed(step, db), other.changed(step, db)), ([], []))
            self.assertEqual(sorted(os.path.basename(p) for p in glob.glob(os.path.join(self.dir, "small", f"{step}-*"))), [f"{step}-a+other.json", f"{step}-a.json"])
        self.assertEqual(other.changed("load", db), [])  # the data is the same for both

    def test_a_failed_retry_is_tried_again_and_the_old_figure_does_not_come_back(self):
        b = self.loaded(self.bench(no_lock=True, db="a", workloads="order_by_id"))
        self.runs(b, {})
        b.time()
        b.args.again = True
        self.runs(b, {("a", "order_by_id"): "stopped by itself"})
        self.assertRaises(bench.SomeFailed, b.time)
        b.args.again = False
        tried = self.runs(b, {("a", "order_by_id"): "stopped by itself"})
        self.assertRaises(bench.SomeFailed, b.time)
        self.assertEqual(tried, [("a", ("order_by_id",))])
        self.assertEqual(self.failure("time", "a", "order_by_id")["kind"], "stopped by itself")
        self.runs(b, {})
        b.time()
        self.assertEqual(glob.glob(os.path.join(self.dir, "small", "failed-*")), [])

    def test_only_a_server_that_cannot_read_it_costs_a_load(self):
        b = self.loaded(self.bench(quiet_client_cores="0"))
        db = b.spec["databases"][0]
        b.program_made, b.why_not_even_empty, b.server = lambda db: {"id": "new"}, lambda db: None, lambda *a, **k: contextlib.nullcontext()
        b.fresh, b.remove = lambda *a: self.dir, lambda path: None
        cant = "CAN'T products_by_category: products_by_category: question 1: a: {}: words\n"
        for out, err, keep in (("", "mkdir answers: no space left on device\n", True), (cant.format("disk_full"), "products_by_category couldn't be answered\n", True),
                               ("CAN'T products_by_category: question 1: dial tcp 127.0.0.1: connection refused\n", "products_by_category couldn't be answered\n", True), ("", "", True),
                               (cant.format("database_unavailable"), "products_by_category couldn't be answered\n", False), (cant.format("damaged_page"), "", False),
                               ("  products_by_category 1 asked, 1 wrong, 0.1 s x\n", "1 wrong answers\n", False)):
            b.within = lambda *a, **k: argparse.Namespace(returncode=1, stdout=out, stderr=err)
            self.assertEqual(b.can_still_read(db), keep, (out, err))

    def test_a_full_disk_does_not_make_us_load_again(self):
        b = self.loaded(self.bench())
        db = b.spec["databases"][0]
        b.program_made, b.why_not_even_empty = lambda db: {"id": "new"}, lambda db: None
        for e, keep in ((OSError(28, "No space left on device"), True), (bench.Trouble("wasn't tried", "Docker is stuck"), True), (bench.Trouble("stopped answering"), True),
                        (bench.Trouble("never started", "unknown format"), False), (bench.Trouble("stopped by itself", "exit code 101"), False)):
            b.whats_different = unittest.mock.Mock(side_effect=e)
            self.assertEqual(b.can_still_read(db), keep, e)

    def test_a_container_that_docker_is_still_making_is_waited_for(self):
        # A stand-in for `docker`: `run` takes a moment and then goes on for ever, and `ps` knows a container only once it has been made
        folder = os.path.join(self.dir, "bin")
        os.makedirs(folder)
        with open(os.path.join(folder, "docker"), "w") as f:
            f.write(f"""#!{sys.executable}
import os, sys, time
made = {os.path.join(self.dir, "made")!r}
if sys.argv[1] == "run":
    if os.fork() == 0:  # Docker's own service, which nobody can stop
        os.setsid()
        time.sleep(1)
        with open(made + ".part", "w") as f:
            f.write(sys.argv[sys.argv.index("--label") + 1].split("=")[1])
        os.rename(made + ".part", made)
        os._exit(0)
    time.sleep(60)
elif sys.argv[1] == "ps" and os.path.exists(made) and "--format" in sys.argv:
    print("abc", open(made).read())
elif sys.argv[1] == "rm" and sys.argv[-1] == "abc":
    os.unlink(made)
""")
        os.chmod(os.path.join(folder, "docker"), 0o755)
        for ends in ("while it waits", "elsewhere", "too late"):  # `wait_for` mustn't stop Docker's own command yet, unless nobody else is going to do it
            with unittest.mock.patch.dict(os.environ, {"PATH": folder + os.pathsep + os.environ["PATH"]}):
                p = bench.begin(["docker", "run", "--name", "x", "--label", f"baselines.run={os.getpid()}"])
                time.sleep(0.3)
                if ends == "while it waits":
                    with unittest.mock.patch.object(p, "communicate", side_effect=bench.Stopped("told to stop")), self.assertRaises(bench.Stopped):
                        bench.wait_for(p, 60)
                if ends == "too late":  # the run goes on after this, so nothing may turn up later
                    self.assertRaises(subprocess.TimeoutExpired, bench.wait_for, p, 0.1)
                else:
                    bench.clean_up()
                self.assertEqual(p.wait(5), -9)
                self.assertFalse(os.path.exists(os.path.join(self.dir, "made")))
            time.sleep(1.2)
            self.assertFalse(os.path.exists(os.path.join(self.dir, "made")))

    def test_trouble_that_shows_nothing_is_not_a_success(self):
        looked = argparse.Namespace(returncode=1, stdout="abc\n", stderr="no such object")
        with unittest.mock.patch.object(trouble.subprocess, "run", lambda *a, **k: looked), unittest.mock.patch.object(trouble.time, "sleep"):
            self.assertRaisesRegex(RuntimeError, "this shows nothing", trouble.containers, self.dir)
        for ends, says in ((RuntimeError("why"), "WRONG: cut-off"), (SystemExit("why"), "WRONG: cut-off"), (bench.Stopped("why"), "NOTHING IS KNOWN about cut-off")):
            said = io.StringIO()
            with unittest.mock.patch.object(sys, "argv", ["trouble.py", "--base", self.dir, "--data", self.dir, "--work", self.dir, "--only", "cut-off"]), \
                    unittest.mock.patch.object(bench, "capture", lambda *a: '{"workloads": []}'), unittest.mock.patch.object(trouble, "look", side_effect=ends), \
                    unittest.mock.patch.object(threading, "excepthook"), contextlib.redirect_stdout(said), self.assertRaises(SystemExit) as e:
                trouble.main()
            self.assertEqual(e.exception.code, 1)
            self.assertIn(says, said.getvalue())

    def test_stopping_never_removes_what_another_run_made(self):
        # Both found the name free, and the other one was quicker. Docker refuses ours, or hasn't answered yet
        removed, name = [], "baselines-a"
        for whose, gone in ((os.getpid() + 1, []), ("", []), (os.getpid(), ["abc"])):
            with unittest.mock.patch.object(bench, "capture", lambda command, **k: f"abc {whose}\n" if "--format" in command else ""), \
                    unittest.mock.patch.object(bench, "remove_containers", lambda *names: removed.extend(names)):
                p = bench.begin([sys.executable, "-c", "import time; time.sleep(0.5)"])
                bench.ASKED_FOR[p] = name
                bench.clean_up()
                p.wait(5)
                self.assertEqual(removed, gone)
                removed.clear()
                for late in (lambda: bench.Guard(argparse.Namespace(kill=lambda: None), 60, name).stop(),
                             lambda: bench.Run.give_up(argparse.Namespace(embedded=True, client=name, proc=argparse.Namespace(kill=lambda: None)), "it's late")):
                    late()
                    self.assertEqual(removed, gone)
                    removed.clear()

    def test_a_database_that_is_not_loaded_is_not_tried(self):
        b = self.bench()
        b.mark("load", b.spec["databases"][1])
        b.check_one = lambda db: True
        with self.assertRaises(bench.SomeFailed):
            b.check()
        self.assertEqual(self.failure("check", "a")["kind"], "wasn't tried")
        self.assertFalse(os.path.exists(b.failure_path("check", b.spec["databases"][1])))

    def test_what_a_finished_step_found_goes_in_new_results_too(self):
        b = self.loaded(self.bench())
        db = b.spec["databases"][0]
        b.mark("check", db, result={"wrong": False, "answers_checked": ["x"]})
        later = self.bench(results=os.path.join(self.dir, "later"))
        self.assertTrue(later.skip("check", db))
        self.assertEqual(bench.read_json(os.path.join(self.dir, "later", "small", "check-a.json"))["answers_checked"], ["x"])

    def test_a_step_that_is_done_after_all_did_not_fail(self):
        """The marker is written before the note of an older failure goes, and a run can be cut off between the two."""
        b = self.loaded(self.bench())
        db = b.spec["databases"][0]
        b.failed("check", db, bench.Trouble("stopped by itself"))
        b.mark("check", db)
        self.assertTrue(b.skip("check", db))
        self.assertFalse(os.path.exists(b.failure_path("check", db)))

    def test_what_another_build_loaded_is_only_loaded_again_if_it_has_to_be(self):
        b = self.bench(db="a")
        db = b.spec["databases"][0]
        b.program_made = lambda db: {"id": "new"}
        loaded, asked = [], []
        b.load_one = lambda db: loaded.append(db["name"]) or b.mark("load", db, result={"program": {"id": "new"}})

        def answer(what):
            def whats_different(db):
                asked.append(db["name"])
                if isinstance(what, BaseException):
                    raise what
                return what
            return whats_different

        b.mark("load", db, result={"program": {"id": "old"}})
        b.whats_different = answer(bench.Trouble("never started", "exit code 1"))
        b.why_not_even_empty = lambda db: bench.Trouble("never started", "exit code 2")  # it can't load anything either, so don't lose what's there
        b.load()
        self.assertEqual((loaded, asked), ([], ["a"]))
        b.whats_different = answer(None)
        b.load()
        self.assertEqual((loaded, asked), ([], ["a", "a"]))
        b.load()
        self.assertEqual(asked, ["a", "a"])  # it could read them, and that's been noted
        b.mark("load", db, result={"program": {"id": "old"}})
        b.whats_different = answer("other_format_version")
        b.load()
        self.assertEqual((loaded, asked), (["a"], ["a"] * 3))
        b.load()
        self.assertEqual((loaded, asked), (["a"], ["a"] * 3))
        b.mark("load", db, result={"program": {"id": "old"}})
        b.whats_different = answer(bench.Trouble("never started", "this file is in format 1"))  # it won't start with these files, but it does with none
        b.why_not_even_empty = lambda db: None
        b.load()
        self.assertEqual((loaded, asked), (["a"] * 2, ["a"] * 4))
        # One that answers, but can't add everything up, couldn't do it after loading again either.
        b.mark("load", db, result={"program": {"id": "old", "commit": "c" * 40}, "seconds": 5, "bytes": 1, "log_bytes": 0})
        b.whats_different = answer(bench.CantAddUp("failed", "It failed. exit code 1"))
        b.load()
        self.assertEqual(loaded, ["a"] * 2)
        found = bench.read_json(os.path.join(self.dir, "small", "load-a.json"))
        self.assertEqual((found["not_added_up"], found["seconds"]), ("It failed. exit code 1", 5))
        b.whats_different = answer(None)  # it isn't settled, so the next run tries again
        b.load()
        found = bench.read_json(os.path.join(self.dir, "small", "load-a.json"))
        self.assertEqual((loaded, "not_added_up" in found, found["added_up_by"]["id"]), (["a"] * 2, False, "new"))

    def test_a_whole_run_has_its_folder_to_itself(self):
        one = bench.claim(self.dir, False)
        two = bench.claim(self.dir, False)  # separate steps can go side by side
        self.assertRaises(SystemExit, bench.claim, self.dir, True)
        one.close()
        two.close()
        whole = bench.claim(self.dir, True)
        self.assertRaises(SystemExit, bench.claim, self.dir, False)
        self.assertRaises(SystemExit, bench.claim, self.dir, True)
        whole.close()
        bench.claim(self.dir, True).close()

    def test_a_container_that_another_run_is_using_is_left_alone(self):
        b, removed = self.bench(port_shift=0), []
        db = b.spec["databases"][0]
        other = subprocess.Popen([sys.executable, "-c", "input()", "again.py"], stdin=subprocess.PIPE)
        for name, new in (("remove_containers", lambda *names: removed.extend(names)), ("run", lambda *a, **k: None)):
            patch = unittest.mock.patch.object(bench, name, new)
            patch.start()
            self.addCleanup(patch.stop)
        while "again.py" not in bench.text_of(f"/proc/{other.pid}/cmdline"):
            pass
        with unittest.mock.patch.object(bench, "capture", lambda *a, **k: f"abc {other.pid}\n"):
            with self.assertRaises(bench.Trouble):
                b.stop(db)
            self.assertEqual(removed, [])
            with unittest.mock.patch.object(bench, "capture", lambda *a, **k: "abc\n"), self.assertRaises(bench.Trouble):  # without our label it isn't ours
                b.stop(db)
            self.assertEqual(removed, [])
            other.communicate(b"\n")
            b.stop(db)  # that run was cut off, and left it behind
        self.assertEqual(removed, ["abc"])  # and not by its name, which somebody else's may have by then
        removed.clear()
        with unittest.mock.patch.object(bench, "capture", lambda *a, **k: f"abc {os.getpid()}\n"), unittest.mock.patch.object(bench, "text_of", lambda path: "bench.py"):
            b.stop(db)
        self.assertEqual(removed, ["abc"])

    def test_waits_for_strace_but_not_for_one_that_ended(self):
        status = os.path.join(self.dir, "status")
        ended, going = argparse.Namespace(poll=lambda: 1, returncode=1), argparse.Namespace(poll=lambda: None)

        def write(tracer):
            with open(status + ".new", "w") as f:
                f.write(f"Name:\tx\nTracerPid:\t{tracer}\n")
            os.replace(status + ".new", status)

        write(0)
        with unittest.mock.patch.object(bench.glob, "glob", lambda *_: [status]):
            began = time.time()
            with self.assertRaisesRegex(SystemExit, "every thread, because it ended with exit code 1"):
                bench.wait_for_trace([1], ended, 3)
            self.assertLess(time.time() - began, 2)
            with self.assertRaisesRegex(SystemExit, "every thread$"):
                bench.wait_for_trace([1], going, 0.2)
            later = threading.Timer(0.5, write, [77])
            later.start()
            began = time.time()
            bench.wait_for_trace([1], going)
            self.assertGreater(time.time() - began, 0.3)

    def test_containers_that_were_left_behind_make_way(self):
        b = self.bench(port_shift=0, work_cores="0", server_cores="1", quiet_cores="0")
        db, went = b.spec["databases"][0] | {"image": "i", "prepare": [{"args": ["x"]}]}, []
        for folder in (b.bin, os.path.join(b.home, db["name"])):
            os.makedirs(folder, exist_ok=True)
        b.make_way = went.append

        def started(c, **more):
            went.append("started " + c[c.index("--name") + 1])
            return argparse.Namespace(returncode=0)

        with unittest.mock.patch.object(bench, "begin", started), unittest.mock.patch.object(bench, "wait_for", lambda p, seconds: p):
            b.prepare(db, None)
        name = f"{b.container(db)}-prepare-{b.size}"
        self.assertEqual(went, [name, "started " + name])
        # The same goes for the two that count flushes. Nothing has started by the time it asks for the settings
        for embedded, names in ((False, ["-strace"]), (True, ["-strace", "-commits"])):
            went.clear()
            b.server = lambda *a, **k: contextlib.nullcontext()
            b.drive = unittest.mock.Mock(side_effect=KeyError)
            self.assertRaises(KeyError, b.flushes_seen, db | {"embedded": embedded}, None, False, 1)
            self.assertEqual(went, [b.container(db) + n for n in names])

    def test_a_load_that_was_cut_off_carries_on(self):
        b = self.bench(db="a", work_cores="0")
        db = b.spec["databases"][0] | {"resumes": True, "image": "i", "start_clears_log": True}
        build, went = ["one"], []
        b.clear_log = lambda db, data: {"start_seconds": 0.5}
        b.program_made = lambda db: {"id": build[0], "commit": ""}
        b.prepare = lambda db, data: went.append("prepare")
        waits = []  # whether the server may take longer to start
        b.server_for_loading = lambda db, data, resume: contextlib.nullcontext(waits.append(resume))
        os.makedirs(b.pool, exist_ok=True)
        bench.write_json(os.path.join(b.pool, "totals.json"), {"orders": 5})
        ends, noted, partly = [], [], os.path.join(b.home, "a", "partly.json")

        def said():
            """Waits until the time so far has been written down again, as a power cut could come at any moment."""
            before, end = os.stat(partly).st_mtime_ns, time.time() + 5
            while time.time() < end and os.stat(partly).st_mtime_ns == before:
                time.sleep(0.005)
            return os.stat(partly).st_mtime_ns != before

        def drive(db, command, *args, **more):
            if command == "load":
                went.append("carry on" if "-resume" in args else "from the start")
                noted.append(said())
                open(os.path.join(b.base(db), went[-1]), "w").close()
                if ends and (e := ends.pop(0)):
                    raise e
                return ""
            return json.dumps(sums.pop(0) if sums else {"orders": 5})

        sums = []
        b.drive = drive
        stop = lambda: bench.Stopped("told to stop")
        ends[:] = [stop(), stop(), None]
        often = unittest.mock.patch.object(bench, "NOTE_SECONDS", 0.01)
        often.start()
        self.addCleanup(often.stop)
        self.assertRaises(bench.Stopped, b.load_one, db)
        self.assertRaises(bench.Stopped, b.load_one, db)
        self.assertTrue(os.path.exists(os.path.join(b.base(db), "from the start")))  # what was loaded is still there
        build[0] = "two"
        b.load_one(db)
        self.assertEqual(went, ["prepare", "from the start", "carry on", "carry on"])
        self.assertEqual((waits, noted), ([False, True, True], [True] * 3))
        found = b.marker("load", "a")["result"]
        self.assertEqual((found["goes"], [p["id"] for p in found["programs"]], found["program"]["id"], found["start_seconds"]), (3, ["one", "two"], "two", 0.5))
        went.clear()
        b.load_one(db)  # nothing is left to carry on with
        self.assertEqual(went, ["prepare", "from the start"])
        # A server that starts, but not with these files, loads them once more from nothing. And one that rests on other data never carries on.
        b.why_not_even_empty = lambda db: None
        went.clear()
        ends[:] = [stop(), bench.Trouble("never started", "other format"), None]
        self.assertRaises(bench.Stopped, b.load_one, db)
        b.load_one(db)
        self.assertEqual(went, ["prepare", "from the start", "carry on", "prepare", "from the start"])
        self.assertFalse(os.path.exists(os.path.join(b.base(db), "carry on")))
        self.assertEqual(b.marker("load", "a")["result"]["goes"], 1)
        # A server that dies says nothing about what's loaded so far, whether that's in the first go or a later one.
        for kind in ("stopped by itself", "stopped answering", "failed"):
            went.clear()
            ends[:] = [bench.Trouble(kind, "exit code 137"), bench.Trouble(kind, "exit code 137"), None]
            b.load_one(db)
            self.assertEqual(went, ["prepare", "from the start", "carry on", "carry on"])
            self.assertEqual(b.marker("load", "a")["result"]["goes"], 3)
            found = [bench.read_json(p) for p in glob.glob(os.path.join(self.dir, "small", "fault-load-a-*"))]
            self.assertEqual([(x["kind"], x["why"]) for x in found if x["kind"] == kind], [(kind, "exit code 137")] * 2)
        # But it doesn't go on for ever, and what's there stays for the next run. The same goes for a server that doesn't work at all.
        for trouble, even_empty in ((bench.Trouble("stopped by itself", "exit code 137"), None), (bench.Trouble("never started", "exit code 1"), bench.Trouble("never started", "exit code 1"))):
            went.clear()
            b.why_not_even_empty = lambda db: even_empty
            ends[:] = [stop()] + [trouble] * bench.LOAD_TRIES
            self.assertRaises(bench.Stopped, b.load_one, db)
            self.assertRaises(bench.Trouble, b.load_one, db)
            self.assertEqual(went, ["prepare", "from the start"] + ["carry on"] * bench.LOAD_TRIES)
            self.assertTrue(os.path.exists(os.path.join(b.base(db), "from the start")))
            os.unlink(partly)
        # Carrying on from wrong rows gives wrong rows again, so that starts over. If they're wrong from the start, that's a failure.
        went.clear()
        sums = [{"orders": 4}, {"orders": 5}]
        ends[:] = [stop()]
        self.assertRaises(bench.Stopped, b.load_one, db)
        b.load_one(db)
        self.assertEqual(went, ["prepare", "from the start", "carry on", "prepare", "from the start"])
        went.clear()
        sums = [{"orders": 4}]
        with self.assertRaisesRegex(bench.Trouble, "wrong rows"):
            b.load_one(db)
        self.assertEqual(went, ["prepare", "from the start"])
        # If it couldn't even be tried, because another run has the container, what's loaded so far stays.
        went.clear()
        ends[:] = [stop(), bench.Trouble("wasn't tried", "another run is using it")]
        self.assertRaises(bench.Stopped, b.load_one, db)
        self.assertRaises(bench.Trouble, b.load_one, db)
        self.assertEqual(went, ["prepare", "from the start", "carry on"])
        self.assertTrue(os.path.exists(os.path.join(b.base(db), "from the start")))
        os.unlink(partly)
        went.clear()
        ends[:] = [stop(), None]
        self.assertRaises(bench.Stopped, b.load_one, db)
        with open(os.path.join(b.csv, "manifest.json"), "w") as f:
            f.write("{ }")
        b.load_one(db)
        self.assertEqual(went, ["prepare", "from the start"] * 2)

    def test_a_server_setting_can_be_changed_for_one_run(self):
        b = self.bench(db="a", opt=["log_mb=1024", "feed=plain"])
        self.assertEqual(b.server_args({"args": ["serve", "port=1", "log_mb=64", "log_mbs=2"]}), ["serve", "port=1", "log_mb=1024", "log_mbs=2"])
        self.assertEqual(b.server_args({}), [])

    def test_a_server_that_isnt_built_says_so(self):
        b = self.bench(db="a", server_cores="1", port_shift=0)
        db = b.spec["databases"][0] | {"program": "p"}
        b.swap = 0
        os.makedirs(b.bin, exist_ok=True)
        with self.assertRaisesRegex(bench.Trouble, "isn't built yet"):
            b.docker_args(db, None, "0")
        open(b.program(db), "w").close()
        self.assertIn(f"{b.program(db)}:/program:ro", b.docker_args(db, None, "0"))

    def test_a_load_that_carries_on_waits_longer_and_clears_the_log(self):
        b = self.bench(db="a", work_cores="0", port_shift=0)
        db = b.spec["databases"][0] | {"image": "i", "start_clears_log": True}
        started, held = [], []

        @contextlib.contextmanager
        def server(db, data, cores, memory=None):
            started.append(b.start_seconds or bench.START_SECONDS)
            held.append(1)
            yield
            held.pop()

        b.server = server
        with b.server_for_loading(db, "x"):
            pass
        with b.server_for_loading(db, "x", True):
            pass
        self.assertEqual((started, b.start_seconds), ([bench.START_SECONDS, bench.CARRY_ON_START_SECONDS], None))
        started.clear()
        self.assertEqual(sorted(b.clear_log(db, "x")), ["clearing_seconds", "start_seconds"])
        self.assertEqual((len(started), held), (2, []))
        # The limit is what waiting for a server goes by
        tried = []
        b.driver_command = lambda *a: ["false"]
        with unittest.mock.patch.object(bench, "capture", lambda *a, **k: tried.append(1) or "true"), unittest.mock.patch.object(bench, "START_SECONDS", 0):
            self.assertFalse(b.wait_until_ready(db))
            self.assertEqual(tried, [])
            b.start_seconds = 0.2
            self.assertFalse(b.wait_until_ready(db))
            self.assertTrue(tried)

    def runs(self, b, fails):
        """Stand in for the servers. `fails` says which (database, workload) fail, and how."""
        tried = []

        def time_turn(turn, keep_going=False, **how):
            self.assertTrue(keep_going)
            out = []
            for db, ws in turn:
                tried.append((db["name"], tuple(ws)))
                kinds = [fails[db["name"], w] for w in ws if (db["name"], w) in fails]
                out.append(argparse.Namespace(db=db, workloads=ws, trouble=bench.Trouble(kinds[0], "why") if kinds else None))
                for w in ws if not kinds else ():
                    bench.write_json(b.result_path(db, w), {"size": b.size, "label": db["label"], "database": db["name"], "is_database": db["is_database"], "workload": w, "depends_on": b.depends_on("time", db),
                                                            "measurements": [measurement([100], notes="", clients=n) for n in b.counts()]})
            return out

        b.time_turn = time_turn
        return tried

    def test_workloads_that_failed_together_are_tried_one_by_one(self):
        b = self.loaded(self.bench(no_lock=True, db="a,b"))
        tried = self.runs(b, {("a", "friend_feed"): "stopped answering"})
        with self.assertRaises(bench.SomeFailed) as e:
            b.time()
        self.assertEqual(str(e.exception), "timing failed for a")
        self.assertTrue(any("friend_feed" in ws and len(ws) > 1 for db, ws in tried if db == "a"))  # it did share a turn
        self.assertEqual(self.failure("time", "a", "friend_feed")["kind"], "stopped answering")
        dbs = {d["name"]: d for d in b.spec["databases"]}
        have = {(n, w) for n in "ab" for w in b.workloads() if b.timed(dbs[n], w)}
        self.assertEqual(have, {(n, w) for n in "ab" for w in b.workloads()} - {("a", "friend_feed")})
        # The next run only tries what's missing.
        tried = self.runs(b, {})
        b.time()
        self.assertEqual(tried, [("a", ("friend_feed",))])
        self.assertEqual(glob.glob(os.path.join(self.dir, "small", "failed-*")), [])
        # That went well, and the results still have both times that it hung: with the others, and alone.
        found = [bench.read_json(p) for p in sorted(glob.glob(os.path.join(self.dir, "small", "fault-*")))]
        self.assertEqual([(x["step"], x["database"], x["kind"], x["workload"].count(",") > 0) for x in found], [("time", "a", "stopped answering", True), ("time", "a", "stopped answering", False)])

    def usable(self, b):
        """The workloads with a figure that somebody may use."""
        files, _, _ = bench.results_in(b.raw, b.args.data)
        return sorted(f["workload"] for f in files if "void: timing it again failed" not in f["unproven"])

    def timed_before(self, **args):
        b = self.loaded(self.bench(no_lock=True, **args))
        asked = sorted(set(b.workloads(db=b.databases()[0])) & set(b.workloads()))  # this made-up driver doesn't have all that a stand-in is asked
        for w in asked:
            bench.write_json(b.result_path(b.databases()[0], w), {
                "size": b.size, "label": "A", "database": args["db"], "is_database": args["db"] != "d", "workload": w, "depends_on": b.depends_on("time", b.databases()[0]),
                "measurements": [measurement([100], clients=n, notes="", started="2026-12-31T01:00:00Z") for n in b.counts()]})
        self.assertEqual(self.usable(b), asked)
        b.args.again = True
        return b, b.databases()[0]

    def test_after_a_shared_failure_no_old_figure_counts_until_there_is_a_new_one(self):
        b, db = self.timed_before(db="a")
        self.runs(b, {("a", w): "stopped answering" for w in b.workloads()})
        plain, together = b.time_turn, b.turns([db])[0][0][1]
        self.assertGreater(len(together), 1)
        planned = []

        def stopped_after_the_first(turn, **how):
            if planned:
                raise bench.Stopped("told to stop")
            planned.append(turn)
            return plain(turn, **how)

        b.time_turn = stopped_after_the_first
        self.assertRaises(bench.Stopped, b.time)
        b.args.again = False
        self.assertEqual(set(self.usable(b)) & set(together), set())
        self.assertEqual([b.timed(db, w) for w in together], [False] * len(together))
        self.assertIn("This was together with others", self.failure("time", "a", together[0])["why"])
        self.runs(b, {})
        b.time()
        self.assertEqual(len(self.usable(b)), len(b.workloads()))

    def test_what_could_not_be_timed_again_leaves_no_old_figure(self):
        b, db = self.timed_before(db="a", size="large")  # there each one has a server to itself
        self.runs(b, {("a", w): "never started" for w in b.workloads()})
        self.assertRaises(bench.SomeFailed, b.time)
        self.assertEqual(self.usable(b), [])
        self.assertEqual(sorted(x["kind"] for x in bench.results_in(b.raw, b.args.data)[1]), ["never started"] * 3 + ["wasn't tried"] * 2)
        for again in (True, False):  # its data is gone
            shutil.rmtree(os.path.join(self.dir, "large"))
            b, db = self.timed_before(db="a", size="large")
            os.unlink(b.done("load", "a"))
            b.args.again = again
            self.assertRaises(bench.SomeFailed, b.time)
            self.assertEqual(self.usable(b), [])
            b.mark("load", db)
            b.args.again = False
            tried = self.runs(b, {})
            b.time()  # whoever asked for new figures gets them now, and otherwise the old ones are good
            self.assertEqual((len(tried), len(self.usable(b))), (5 if again else 0, 5))

    def test_a_stand_in_that_failed_has_no_old_figure_either(self):
        b, db = self.timed_before(db="d")
        self.runs(b, {("d", w): "stopped answering" for w in b.workloads(db=db)})
        self.assertRaises(bench.SomeFailed, b.time)
        self.assertEqual(self.usable(b), [])

    def test_a_result_that_lacks_some_numbers_of_clients_is_not_finished(self):
        b = self.loaded(self.bench(no_lock=True, db="a", workloads="mixed"))
        self.runs(b, {})
        b.time()
        db, path = b.databases()[0], b.result_path(b.databases()[0], "mixed")
        self.assertTrue(b.timed(db, "mixed"))
        whole = bench.read_json(path)
        bench.write_json(path, whole | {"measurements": whole["measurements"][:1]})
        self.assertFalse(b.timed(db, "mixed"))
        b.time_turn = lambda turn, **how: [argparse.Namespace(db=db, workloads=ws, trouble=None) for db, ws in turn]  # and again it ran out
        with self.assertRaisesRegex(bench.SomeFailed, "1 results aren't whole"):
            b.time()
        self.assertIn("MISSING: small, , mixed: nothing was timed with 8 or 32 clients", self.said.getvalue())

    def test_an_older_failure_of_a_second_configuration_is_not_the_first_ones(self):
        b = self.bench(tag="+other")
        db = b.spec["databases"][0]
        b.failed("time", db, bench.Trouble("stopped answering"), "mixed")
        b.failed("safety", db, bench.Trouble("stopped answering"))
        now_said = [(x["database"], x["label"]) for x in bench.results_in(b.raw, b.args.data)[1]]
        for path in bench.matching(b.raw, "failed-*"):
            bench.write_json(path, bench.read_json(path) | {"database": "a", "label": ""})  # as it was written then
        self.assertEqual([(x["database"], x["label"]) for x in bench.results_in(b.raw, b.args.data)[1]], now_said)
        self.assertEqual(now_said, [("a+other", " (other)")] * 2)
        usual = self.bench()
        usual.failed("time", db, bench.Trouble("stopped answering"), "mixed")
        self.assertIn("a", [x["database"] for x in bench.results_in(b.raw, b.args.data)[1]])

    def test_a_lost_write_or_a_wrong_answer_ends_the_step_as_a_failure(self):
        for name in "ab":
            for why in ("void: writes don't balance", "client was the limit; void: 2 wrong answers"):
                b = self.loaded(self.bench(no_lock=True, db="a,b"))
                self.runs(b, {})
                plain, dbs = b.time_turn, {d["name"]: d for d in b.spec["databases"]}

                def time_turn(turn, **how):
                    out = plain(turn, **how)
                    for db, ws in turn:
                        if db["name"] == name and "insert_order" in ws:
                            bench.write_json(b.result_path(db, "insert_order"), {
                                "size": "small", "label": name.upper(), "workload": "insert_order", "balance": {"ok": False, "off_by": {"orders": -1}},
                                "measurements": [{"clients": 1, "notes": ""}, {"clients": 8, "notes": why}], "depends_on": b.depends_on("time", db)})
                    return out

                b.time_turn, said = time_turn, io.StringIO()
                with contextlib.redirect_stdout(said), self.assertRaises(bench.SomeFailed) as e:
                    b.time()
                self.assertIn("1 results are void", str(e.exception))
                self.assertIn(f"VOID: small, {name.upper()}, insert_order: {why.split('void: ')[1]} with 8 clients. Counts are off by -1 orders", said.getvalue())
                for db, w in ((d, w) for n, d in dbs.items() if n in "ab" for w in b.workloads(db=d)):  # everything else was still timed
                    self.assertEqual(b.timed(db, w), (db["name"], w) != (name, "insert_order"))
                for p in glob.glob(os.path.join(self.dir, "small", "time-*")):
                    os.unlink(p)

    def test_a_whole_run_with_a_void_result_is_not_a_success(self):
        b = self.bench()

        def whole():
            with unittest.mock.patch.object(bench, "do", lambda *_: None), unittest.mock.patch.object(bench, "estimate", lambda *_: ""), \
                    unittest.mock.patch.object(bench, "room_on_disk", lambda *_: ""), unittest.mock.patch.object(bench.Bench, "spec", b.spec):
                return bench.do_all(b.args, ["small"])

        self.assertTrue(whole())
        with unittest.mock.patch.object(bench, "results_in", lambda raw, data: ([{
                "size": "small", "label": "A", "workload": "mixed", "measurements": [{"clients": 1, "notes": "void: 1 wrong answers"}]}] if raw.endswith("small") else [], [], {})):
            self.assertFalse(whole())

    def test_gives_up_on_a_server_that_never_starts(self):
        b = self.loaded(self.bench(size="large", no_lock=True, db="a,b"))
        tried = self.runs(b, {("a", w): "never started" for w in b.workloads()})
        with self.assertRaises(bench.SomeFailed):
            b.time()
        self.assertEqual(len([t for t in tried if t[0] == "a"]), 3)
        self.assertEqual(len([t for t in tried if t[0] == "b"]), len(b.workloads()))
        kinds = sorted(bench.read_json(p)["kind"] for p in glob.glob(os.path.join(self.dir, "large", "failed-time-a-*")))
        self.assertEqual(kinds, ["never started"] * 3 + ["wasn't tried"] * (len(b.workloads()) - 3))

    def test_a_size_without_data_does_not_stop_another_size(self):
        done = []

        def do(args, step, size, part=None):
            done.append((step, size))
            if step == "gen" and size == "small":
                raise OSError("no space left")
            if step == "check" and size == "large":
                raise bench.SomeFailed("check failed for a")

        b = self.bench()
        with unittest.mock.patch.object(bench, "do", do), unittest.mock.patch.object(bench, "estimate", lambda *_: ""), \
                unittest.mock.patch.object(bench, "room_on_disk", lambda *_: ""), unittest.mock.patch.object(bench.Bench, "spec", b.spec):
            self.assertFalse(bench.do_all(b.args, ["small", "large"]))
        self.assertNotIn(("load", "small"), done)
        self.assertNotIn(("time", "small"), done)
        self.assertIn(("time", "large"), done)
        self.assertEqual(done[-1], ("report", "small"))
        state = bench.read_json(os.path.join(self.dir, "all.json"))
        self.assertEqual(state["failed"], ["small, gen", "large, check"])
        self.assertTrue(state["finished"])
        self.assertEqual(state["preset"], b.args.preset)
        self.assertEqual(self.failure("gen")["why"], "OSError: no space left")

    def test_the_page_is_up_to_date_whenever_a_run_is_stopped(self):
        b, pages = self.loaded(self.bench(no_lock=True, db="a,b", page_often=True)), []
        self.runs(b, {})
        turns = len(b.turns(b.databases()))
        b.report = lambda: pages.append(len(glob.glob(os.path.join(self.dir, "small", "time-*.json"))))
        b.time()
        self.assertGreater(turns, 1)
        self.assertEqual(len(pages), turns)
        self.assertEqual(pages, sorted(set(pages)))  # each one had something new to show

        done = []

        def do(args, step, size, part=None):
            done.append(step)
            if step == "check":
                raise bench.Stopped("told to stop")

        with unittest.mock.patch.object(bench, "do", do), unittest.mock.patch.object(bench, "estimate", lambda *_: ""), \
                unittest.mock.patch.object(bench, "room_on_disk", lambda *_: ""), unittest.mock.patch.object(bench.Bench, "spec", b.spec):
            self.assertRaises(bench.Stopped, bench.do_all, b.args, ["small"])
        self.assertEqual(done[-2:], ["check", "report"])
        self.assertIsNone(bench.read_json(os.path.join(self.dir, "all.json"))["finished"])

    def test_rows_that_are_off_are_named(self):
        b = self.bench()
        os.makedirs(b.pool, exist_ok=True)
        bench.write_json(os.path.join(b.pool, "totals.json"), {"orders": 5, "likes": 7, "posts": 2})
        self.assertIsNone(b.wrong_rows({"orders": 5, "likes": 7, "posts": 2}))
        self.assertEqual(b.wrong_rows({"orders": 4, "likes": 7}), "totals are off by {'orders': -1, 'posts': -2}")

    def test_preparing_is_everything_but_timing(self):
        def steps(timing):
            done, b = [], self.bench()
            with unittest.mock.patch.object(bench, "do", lambda args, step, size, part=None: done.append((step, size))), \
                    unittest.mock.patch.object(bench, "estimate", lambda *_: ""), unittest.mock.patch.object(bench, "room_on_disk", lambda *_: ""), \
                    unittest.mock.patch.object(bench.Bench, "spec", b.spec):
                self.assertTrue(bench.do_all(b.args, ["small", "large"], timing))
            return [d for d in done if d[0] != "report"]

        whole = steps(True)
        self.assertEqual([d for d in whole if d[0] == "time"], [("time", "small"), ("time", "large")])
        self.assertLess(whole.index(("plant", "tiny")), whole.index(("time", "small")))
        prepared = steps(False)
        self.assertCountEqual(prepared, [d for d in whole if d[0] != "time"])
        without = [d for d in prepared if d[0] != "plant"]  # the rest is in the same order
        self.assertEqual(without, [d for d in whole if d[0] not in ("time", "plant")])
        # Planting comes when the first size is ready, and before the next one, which can take hours.
        at = prepared.index(("plant", "tiny"))
        self.assertEqual((prepared[at - 1], prepared[at + 1]), (("safety", "small"), ("gen", "large")))
        # A run that was cut off isn't finished because somebody prepared some more
        path = os.path.join(self.dir, "all.json")
        self.assertTrue(bench.read_json(path)["finished"])
        bench.write_json(path, bench.read_json(path) | {"finished": None})
        steps(False)
        self.assertFalse(bench.outcome(self.dir, self.dir)[1])
        self.assertIsNone(bench.read_json(path)["finished"])

    def test_a_whole_run_of_a_few_workloads_still_checks_every_answer(self):
        b, asked = self.bench(workloads="order_by_id,insert_order"), {}
        with unittest.mock.patch.object(bench, "do", lambda args, step, size, part=None: asked.setdefault(step, set()).add(args.workloads)), \
                unittest.mock.patch.object(bench, "estimate", lambda *_: ""), unittest.mock.patch.object(bench, "room_on_disk", lambda *_: ""), \
                unittest.mock.patch.object(bench.Bench, "spec", b.spec):
            self.assertTrue(bench.do_all(b.args, ["small"]))
        self.assertEqual({s: asked[s] for s in ("check", "plant", "safety", "time")},
                         {"check": {""}, "plant": {""}, "safety": {""}, "time": {"order_by_id,insert_order"}})

    def test_a_command_that_never_ends_is_stopped(self):
        b = self.bench()
        with unittest.mock.patch.dict(bench.MOST_MINUTES, {"totals": (0, 0.01, 0)}), self.assertRaises(bench.Trouble) as e:
            b.within({"name": "a"}, "totals", ["sleep", "20"])
        self.assertEqual(e.exception.kind, "stopped answering")

    def test_a_command_that_waits_for_the_disk_is_given_up(self):
        for name, script in (("sync", "exec sleep 8"), ("docker", "sleep 8 & echo x; wait"), ("good", "echo out; echo err >&2; exit ${1:-0}")):
            path = os.path.join(self.dir, name)
            with open(path, "w") as f:
                f.write(f"#!/bin/sh\n{script}\n")
            os.chmod(path, 0o755)
        source = os.path.join(self.dir, "source")
        os.makedirs(source)
        b, began, said, stuck = self.bench(work=self.dir), time.time(), io.StringIO(), []
        kill = bench.stop_group  # one that waits for the disk doesn't end when it's killed
        with unittest.mock.patch.dict(os.environ, {"PATH": self.dir + ":" + os.environ["PATH"]}), contextlib.redirect_stdout(said), \
                unittest.mock.patch.dict(bench.MOST_SECONDS, {"sync": 0.3, "docker": 0.3}), unittest.mock.patch.object(bench, "stop_group", lambda p: stuck.append(p)):
            with self.assertRaises(bench.Trouble) as e:  # before a timing
                b.copy(source, os.path.join(self.dir, "timing"), [])
            self.assertEqual(e.exception.kind, "wasn't tried")
            self.assertIn("`sync -f` wasn't done after", e.exception.why)
            with self.assertRaises(bench.Trouble) as e:  # its output stays open, because something it started has it too
                bench.capture(["docker", "ps", "-a"], check=False)
            self.assertIn("`docker ps` wasn't done after", e.exception.why)
        self.assertLess(time.time() - began, 5)
        self.assertEqual(len(stuck), 2)
        for pid in stuck:
            kill(pid)
        self.assertEqual(said.getvalue().count("STUCK: "), 2)
        good = os.path.join(self.dir, "good")
        self.assertEqual(bench.capture([good]), "out\n")
        self.assertEqual(bench.run([good, "3"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode, 3)
        with self.assertRaises(subprocess.CalledProcessError):
            bench.capture([good, "3"])

    def test_a_driver_that_waits_for_ever_is_stopped(self):
        p = subprocess.Popen(["sleep", "20"], stdout=subprocess.PIPE, text=True)
        guard = bench.Guard(p, 0.2)
        with self.assertRaises(bench.Trouble) as e:
            bench.expect(p, "BEGIN", guard.why)
        p.stdout.close()
        self.assertEqual(e.exception.kind, "stopped answering")

    def test_failures_do_not_say_where_things_are_on_this_machine(self):
        b = self.bench()
        b.failed("load", b.spec["databases"][0], SystemExit(f"no such file {self.dir}/small/x, or {os.path.expanduser('~')}/y"))
        self.assertEqual(self.failure("load", "a")["why"], "no such file WORK/small/x, or HOME/y")


    def test_how_a_server_ended_goes_in_the_results(self):
        b = self.bench(db="a", port_shift=0)
        db, state, log = b.spec["databases"][0], ["false true 137 2026-12-31T04:40:41.99Z"], "".join(f"line {n} of {self.dir}/x\n\n" for n in range(12))
        with unittest.mock.patch.object(bench, "capture", lambda *a, **k: state[0]), unittest.mock.patch.object(bench, "run", lambda *a, **k: argparse.Namespace(stdout=log)):
            b.failed("load", db, bench.Trouble("stopped by itself", b.how_it_ended(db)))
            state[0] = "false false 101 2026-12-31T04:50:41.99Z"
            b.keep_fault("load", db, bench.Trouble("stopped by itself", b.how_it_ended(db)))
            state[0] = "true false 0 0001-01-01T00:00:00Z"
            self.assertIsNone(b.how_it_ended(db))
            # One that hangs is still there, so only its log can say anything.
            b.stop, b.docker_args, b.wait_until_ready = lambda db: None, lambda *a: [], lambda db: True
            with unittest.mock.patch.object(bench, "Server", lambda name: name), self.assertRaises(subprocess.CalledProcessError) as e, b.running(db | {"image": "i"}, None, "0", (), 1):
                raise subprocess.CalledProcessError(bench.HUNG, ["driver"])
            b.failed("check", db, e.exception)
            state[0] = ""
            self.assertEqual(b.how_it_ended(db), "its container is gone")
        b.failed("load", db, bench.Trouble("has the wrong rows", "off by 1"))  # that isn't the server dying, and the failure itself says it
        found = [bench.read_json(p) for p in sorted(glob.glob(os.path.join(self.dir, "small", "fault-*")), key=lambda p: p[-27:])]  # the end of the name is the time
        self.assertEqual([(x["kind"], x.get("exit_code"), x.get("killed_for_memory"), x.get("ended")) for x in found], [
            ("stopped by itself", 137, True, "2026-12-31T04:40:41+00:00"), ("stopped by itself", 101, False, "2026-12-31T04:50:41+00:00"), ("stopped answering", None, None, None)])
        for x in found:
            self.assertEqual(x["log"], [f"line {n} of WORK/x" for n in range(2, 12)])
        with unittest.mock.patch.object(bench, "STOPPING", threading.Event()) as told:
            told.set()
            b.keep_fault("load", db, bench.Trouble("stopped by itself", "we did that"))
        self.assertEqual(len(glob.glob(os.path.join(self.dir, "small", "fault-*"))), 3)


class Page(unittest.TestCase):
    """The results page never shows a figure that isn't what it looks like."""

    spec = {"databases": [{"name": "a", "label": "A", "is_database": True, "program": "p", "notes": ["The client does the last step."], "cannot": {"mixed": "it can't yet"}},
                          {"name": "b", "label": "B", "is_database": True}],
            "workloads": ["order_by_id", "insert_order", "mixed"], "writes": ["insert_order", "mixed"]}

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        bench.write_json(self.path("machine.json"), {"processor": "x", "cores": 8, "memory_gb": 9, "kernel": "k", "file_system": "xfs", "server_cores": "0-3",
                                                     "client_cores": "4-7", "memory_cap_bytes": 3 << 30})
        self.made = {"data": "d", "answers": "q", "preset": {"repeats": 5, "seconds": 10, "warm": 5, "settle": 240}, "settings": "s", "loading": "l", "image": "i", "options": []}
        for db in "ab":
            self.checked(db)
            self.flushed(db)
            for w in ("order_by_id", "insert_order"):
                self.timed(db, w)

    def path(self, *p):
        return os.path.join(self.dir, *p)

    def program(self, db, build="one"):
        return {"id": build, "commit": "c" * 40, "edited": False} if db == "a" else None

    def checked(self, db, build="one", **more):
        bench.write_json(self.path("small", f"check-{db}.json"), {"answers_checked": ["  order_by_id: 9 answers checked", "every answer is right"], "refused": 6,
                         "wrong": False, "failed": {}, "depends_on": self.made | ({"program": build} if db == "a" else {})} | more)

    def flushed(self, db, build="one", **more):
        bench.write_json(self.path("small", f"safety-{db}.json"), {"commits": 600, "flushes": 600, "ok": True,
                                                                   "depends_on": self.made | ({"program": build} if db == "a" else {})} | more)

    def timed(self, db, workload, build="one", preset="final", started="1", speed=1234, **more):
        m = measurement([speed, speed]) | {"clients": 1, "notes": "", "started": started, "requests": 9000, "p50_us": 1, "p95_us": 2, "p99_us": 3}
        for r in m["repeats"]:
            r.update({"requests": 9000, "server_cores": 1, "read_bytes": 0, "write_bytes": 0, "seconds": 0, "load_1min": 0, "other_read_bytes": 0, "other_write_bytes": 0})
        bench.write_json(self.path("small", f"time-{db}-{workload}.json"), {
            "database": db, "label": db.upper(), "is_database": True, "embedded": False, "workload": workload, "size": "small", "preset": preset, "options": [],
            "balance": {"ok": True} if workload == "insert_order" else None, "data": "d", "depends_on": self.made | ({"program": build} if db == "a" else {}),
            "client": "c", "program": self.program(db, build), "measurements": [m]} | more)

    def failed(self, step, db, kind, workload=None):
        name = "-".join(filter(None, ["failed", step, db, workload]))
        bench.write_json(self.path("small", name + ".json"), {"size": "small", "step": step, "database": db, "label": db.upper(), "workload": workload, "kind": kind,
                                                              "why": "exit code 101", "when": "", "program": None})

    def page(self):
        now = {db: {"image": "i", "loading": "l", "settings": "s", "client": "c"} for db in "ab"}
        return bench.render(self.dir, self.spec, now, self.dir)

    def test_the_page_says_who_added_up_the_rows(self):
        loaded = {"seconds": 9, "bytes": 1, "log_bytes": 0, "program": self.program("a", "one")}
        bench.write_json(self.path("small", "load-a.json"), loaded | {"added_up_by": self.program("a", "two") | {"commit": "d" * 40}})
        self.assertIn("a was loaded by commit cccccccccccc (file one). Commit dddddddddddd (file two) added up every row again, and got the same.", self.page())
        bench.write_json(self.path("small", "load-a.json"), loaded | {"not_added_up": "It failed. exit code 1"})
        self.assertIn("**A later build couldn't add up every row:** It failed. exit code 1", self.page())
        bench.write_json(self.path("small", "load-a.json"), loaded | {"goes": 2, "programs": [self.program("a", "one"), self.program("a", "two")]})
        self.assertIn("| 9 s, in 2 goes |", self.page())
        self.assertIn("a was loaded by commit cccccccccccc (file one), and then commit cccccccccccc (file two).", self.page())
        self.assertNotIn("cleared", self.page())
        bench.write_json(self.path("small", "load-a.json"), loaded | {"clearing_seconds": 57.1, "start_seconds": 0.4})
        self.assertIn("which cleared the log in 57.1 s, and then it started in 0.4 s. Postgres does this by itself when it stops.", self.page())

    def test_servers_that_died_are_on_the_page(self):
        self.assertNotIn("Servers that died", self.page())
        died = {"size": "small", "step": "load", "database": "a", "label": "A", "workload": None, "kind": "stopped by itself", "why": "exit code 137", "when": "2026-12-31T04:41:00+00:00",
                "ended": "2026-12-31T04:40:41+00:00", "exit_code": 137, "killed_for_memory": False, "program": self.program("a", "one"), "log": ["request=1", "request=2"]}
        bench.write_json(self.path("small", "fault-load-a-1.json"), died)
        page = self.page()
        self.assertIn("- 2026-12-31 04:40:41 UTC, small, A, load: it **stopped by itself**. exit code 137. Linux did not stop it for its memory. Built from commit cccccccccccc (file one).", page)
        self.assertIn("  ```\n  request=1\n  request=2\n  ```\n", page)
        bench.write_json(self.path("small", "fault-load-a-1.json"), died | {"killed_for_memory": True})
        self.assertIn("Linux stopped it for going over its memory cap", self.page())
        bench.write_json(self.path("small", "fault-load-a-1.json"), {k: died[k] for k in died if k not in ("exit_code", "ended")} | {"kind": "stopped answering", "why": "gave up", "log": []})
        self.assertIn("- 2026-12-31 04:41:00 UTC, small, A, load: it **stopped answering**. gave up.", self.page())
        self.assertIn("Its log was empty or gone.", self.page())

    def test_stops_are_on_the_page(self):
        self.assertNotIn("Stops:", self.page())
        disk = {"busy": 0.97, "read_bytes_per_second": 0, "write_bytes_per_second": 1.5e8}
        stop = lambda seconds, **more: {"began": "2026-12-31T03:26:10.6Z", "seconds": seconds} | more
        one = self.measured("a", "insert_order") | {"p50_us": 2000, "stops": [stop(1.2), stop(41.2, disk=disk), stop(3)], "settling_stops": [stop(5)]}
        many = one | {"clients": 8, "p50_us": 2e5, "stops": [stop(1.9)]}  # eight that wait for 0.2 s each don't all wait for 1.9 s
        self.timed("a", "insert_order", measurements=[one, many])  # settling came once, before both
        # Each request here takes 2 s, so there's nothing odd about a second without an answer.
        self.timed("b", "order_by_id", measurements=[self.measured("b", "order_by_id") | {"p50_us": 2e6, "stops": [stop(2.1)]}])
        bench.write_json(self.path("small", "load-a.json"), {"seconds": 9, "bytes": 1, "log_bytes": 0, "program": self.program("a"), "stops": [stop(12)]})
        rows = [line for line in self.page().splitlines() if "2026-12-31 03:26:10" in line]
        self.assertEqual(rows, ["| a | loading |  | 1 | 12.0 s | 2026-12-31 03:26:10 | - | - |",
                                "| A | insert_order, warming up |  | 1 | 5.0 s | 2026-12-31 03:26:10 | - | - |",
                                "| A | insert_order | 1 | 3 | 41.2 s | 2026-12-31 03:26:10 | 97% | 150 MB/s |",
                                "| A | insert_order | 8 | 1 | 1.9 s | 2026-12-31 03:26:10 | - | - |"])

    def measured(self, db, workload):
        return bench.read_json(self.path("small", f"time-{db}-{workload}.json"))["measurements"][0]

    def row(self, workload):
        """What the first table shows for A and then for B."""
        cells = next(line for line in self.page().splitlines() if line.startswith(f"| {workload} |")).split("|")
        return cells[2].strip(), cells[4].strip()

    def test_a_good_run(self):
        page = self.page()
        self.assertEqual(self.row("order_by_id"), ("1,234", "1,234"))
        self.assertNotIn("void: ", page)
        self.assertNotIn("went wrong", page)
        self.assertIn("5 repeats of 10 s", page)
        self.assertIn("**A's server:** commit cccccccccccc (file one)", page)
        self.assertIn("**A:** The client does the last step.", page)
        self.assertIn("- A: mixed, because it can't yet", page)
        self.assertNotIn("not checked on this size", page)

    def test_the_cores_are_the_ones_that_were_used(self):
        self.assertIn("servers on 0-3, the client on 4-7", self.page())  # nothing in the results says, so it's what the machine file has
        for db in "ab":
            for w in ("order_by_id", "insert_order"):
                self.timed(db, w, server_cores="48-51", client_cores="40-47")
        self.assertIn("servers on 48-51, the client on 40-47. SQLite and its client share 48-51", self.page())
        self.assertNotIn("0-3", self.page())

    def test_no_figure_for_a_database_with_a_wrong_answer(self):
        self.checked("a", wrong=True)
        for w in ("order_by_id", "insert_order"):
            self.assertEqual(self.row(w), ("void", "1,234"))
        self.assertIn("void: this database gave wrong answers when it was checked", self.page())

    def test_no_figure_without_a_check(self):
        os.unlink(self.path("small", "check-a.json"))
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        self.assertIn("**Answers not checked on this size:** a.", self.page())

    def test_no_figure_when_another_build_was_checked(self):
        self.checked("a", build="two")
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        self.assertIn("void: its answers were checked with different program", self.page())

    def test_only_the_workload_it_could_not_do_is_left_out(self):
        self.checked("a", failed={"order_by_id": "too much memory"})
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        self.assertEqual(self.row("insert_order"), ("1,234", "1,234"))
        self.assertIn("**Couldn't do order_by_id**", self.page())

    def test_two_builds_never_share_a_table(self):
        self.timed("a", "insert_order", build="two", started="2")
        self.checked("a", build="two")
        self.flushed("a", build="two")
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        self.assertEqual(self.row("insert_order"), ("1,234", "1,234"))
        self.assertIn("timed with another build of the server, commit cccccccccccc (file one)", self.page())

    def test_an_old_figure_does_not_hide_a_new_failure(self):
        self.failed("time", "a", "stopped by itself", "order_by_id")
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        self.assertIn("- small, A, time, order_by_id: it **stopped by itself**. exit code 101", self.page())

    def test_no_write_figure_without_every_flush(self):
        def only_the_write_is_void(why):
            self.assertEqual(self.row("order_by_id"), ("1,234", "1,234"))
            self.assertEqual(self.row("insert_order"), ("void", "1,234"))
            self.assertIn("void: " + why, self.page())

        self.failed("safety", "a", "didn't flush every commit")
        only_the_write_is_void("we couldn't show that every commit was flushed")
        os.unlink(self.path("small", "failed-safety-a.json"))
        self.flushed("a", ok=False)
        only_the_write_is_void("we couldn't show that every commit was flushed")
        self.flushed("a", build="two")
        only_the_write_is_void("its flushes were counted with different program")
        self.flushed("a", depends_on=self.made | {"program": "one", "options": ["synchronous=OFF"]})
        only_the_write_is_void("its flushes were counted with different options")
        self.timed("a", "insert_order", settings={"synchronous": "0", "address": "x:1234"})
        self.flushed("a", settings={"synchronous": "2", "address": "x:1234"})
        only_the_write_is_void("its flushes were counted while the server had other settings")
        self.flushed("a", settings={"synchronous": "0", "address": "x:9999"})  # only the port differs
        self.assertEqual(self.row("insert_order"), ("1,234", "1,234"))
        os.unlink(self.path("small", "safety-a.json"))
        only_the_write_is_void("nobody counted whether every commit was flushed")
        self.flushed("a", settings={"synchronous": "0", "address": "x:1234"}, depends_on=None)  # it doesn't say what it was made with
        only_the_write_is_void("nobody kept a note of how its flushes were counted")
        self.flushed("a", settings={"synchronous": "0", "address": "x:1234"})
        self.assertEqual(self.row("insert_order"), ("1,234", "1,234"))
        self.timed("a", "insert_order", balance=None)
        only_the_write_is_void("nobody checked its counts and sums after it wrote")
        self.flushed("a", ok=False)
        self.assertEqual(self.row("insert_order"), ("void", "1,234"))

    def test_a_check_that_does_not_say_what_it_checked_proves_nothing(self):
        self.checked("a", depends_on=None)
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        self.assertIn("void: nobody kept a note of how its answers were checked", self.page())
        self.assertIn("2 results can be used", bench.outcome(self.dir, self.dir)[0][-1])

    def test_an_older_result_counts_only_if_its_questions_are_still_the_ones_that_were_checked(self):
        old, pool = {k: v for k, v in self.made.items() if k != "answers"} | {"program": "one"}, self.path("small-answers")
        bench.write_json(os.path.join(pool, "order_by_id.jsonl"), 1)
        first = self.made["answers"] = bench.questions_in(pool)[0]
        self.checked("b")
        for w in ("order_by_id", "insert_order"):
            self.timed("b", w)
        early, late = "2020-12-31T06:00:00", "2099-12-31T08:00:00"  # before and after the questions were written, which is now
        for finished, started, shown in ((early + ".5+00:00", late + "Z", "1,234"), (late + ".5+00:00", late + "Z", "void"), (None, late + "Z", "void"),
                                         (early + ".5+00:00", early[:-1] + "9Z", "void")):  # in the last one, somebody touched the questions after the timing
            self.checked("a", finished=finished, depends_on=self.made | {"program": "one", "answers": first})
            self.timed("a", "order_by_id", depends_on=old, started=started)
            self.assertEqual(self.row("order_by_id"), (shown, "1,234"), (finished, started))
        self.assertIn("void: nobody kept a note of which questions it was asked", self.page())
        self.checked("a", finished=early, depends_on=self.made | {"program": "one", "answers": first})
        self.timed("a", "order_by_id", depends_on=old, started=late + "Z")
        self.assertEqual(self.row("order_by_id"), ("1,234", "1,234"))
        bench.write_json(os.path.join(pool, "order_by_id.jsonl"), 2)  # between the check and the timing, for all we know
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        os.unlink(os.path.join(pool, "order_by_id.jsonl"))
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))

    def test_answers_checked_with_other_options_prove_nothing(self):
        self.checked("a", depends_on=self.made | {"program": "one", "options": ["feed=plain"]})
        self.assertEqual(self.row("order_by_id"), ("void", "1,234"))
        self.assertIn("void: its answers were checked with different options", self.page())

    def test_a_second_configuration_stands_by_itself(self):
        made = self.made | {"program": "one", "options": ["feed=plain"]}
        more = {"database": "a+other", "label": "A (other)", "options": ["feed=plain"], "depends_on": made}
        self.timed("a", "order_by_id")
        usual = bench.read_json(self.path("small", "time-a-order_by_id.json"))
        bench.write_json(self.path("small", "time-a+other-order_by_id.json"), usual | more)
        void = lambda: {f["database"]: f["unproven"] for f in bench.results_in(self.path("small"), self.dir)[0] if f["workload"] == "order_by_id"}
        self.assertEqual(void(), {"a": [], "b": [], "a+other": ["void: its answers weren't checked"]})
        bench.write_json(self.path("small", "check-a+other.json"), bench.read_json(self.path("small", "check-a.json")) | {"depends_on": made})
        self.assertEqual(void(), {"a": [], "b": [], "a+other": []})
        self.failed("time", "a+other", "stopped by itself", "order_by_id")
        self.assertEqual(void(), {"a": [], "b": [], "a+other": ["void: timing it again failed"]})

    def test_each_speed_is_in_the_place_of_its_number_of_clients(self):
        only = lambda n: [self.measured("a", "order_by_id") | {"clients": n}]
        self.timed("a", "order_by_id", measurements=only(8))
        self.assertIn("Requests a second at 1 / 8 clients, then", self.page())  # the other database has one with 1
        self.assertEqual(self.row("order_by_id"), ("– / 1,234", "1,234 / –"))
        self.timed("b", "order_by_id", measurements=only(8))
        self.timed("b", "insert_order", measurements=only(8), balance={"ok": True, "off_by": {}, "read_back": {"wrong": 0}, "unknown_outcomes": 0})
        self.timed("a", "insert_order", measurements=only(8), balance={"ok": True, "off_by": {}, "read_back": {"wrong": 0}, "unknown_outcomes": 0})
        self.assertIn("Requests a second at 8 clients, then", self.page())
        self.assertEqual(self.row("order_by_id"), ("1,234", "1,234"))

    def test_a_void_figure_shows_nowhere(self):
        used = {"own": 4_000_000, "peak": 5_000_000, "times_at_cap": 0}
        spoiled = self.measured("a", "order_by_id") | {"wrong": 1, "thrown_away": [{"per_second": 5000}] * 2, "stops": [{"began": "2026-12-31T03:26:10.6Z", "seconds": 6}]}
        self.timed("a", "order_by_id", measurements=[spoiled], memory=used)
        page = self.page()
        self.assertIn("| void: 1 wrong answers |", page)
        for figure in ("3,117", "4 MB", "6.0 s"):
            self.assertNotIn(figure, page)

    def test_what_belongs_to_a_void_figure_is_left_out_and_the_rest_stays(self):
        spoiled, fine = self.measured("a", "insert_order") | {"wrong": 1}, self.measured("a", "insert_order") | {"clients": 8}
        for m, load, stop in ((spoiled, 7777, 3), (fine, 5, 6)):
            m["repeats"] = [r | {"seconds": 10, "load_1min": load} for r in m["repeats"]]
            m["stops"] = [{"began": "2026-12-31T03:26:10.6Z", "seconds": stop}]
        more = {"flush_us": {"p50": 123_000}, "balance": {"ok": True, "off_by": {}, "read_back": {"wrong": 0}, "unknown_outcomes": 0}}
        self.timed("a", "insert_order", measurements=[spoiled, fine], **more)
        page = self.page()
        self.assertEqual(self.row("insert_order"), ("void / 1,234", "1,234 / –"))
        self.assertIn("| A | insert_order | 8 | 1 | 6.0 s |", page)
        self.assertNotIn("3.0 s", page)
        self.assertIn("123 ms for A", page)
        self.assertNotIn("7777", page)
        self.timed("a", "insert_order", measurements=[spoiled], **more)
        page = self.page()
        self.assertNotIn("123 ms for A", page)
        self.assertNotIn("7777", page)

    def test_a_broken_rule_is_on_the_page_as_it_happened(self):
        why = "an order for a product that doesn't exist: accepted is false, error is connection reset"
        for key in ("broken_rules", "accepted"):  # the second is what older results call it
            self.checked("a", wrong=True, wrong_answers=False, **{key: [why]})
            page = self.page()
            self.assertIn(f"**a didn't do what it must with orders that have to be refused:** {why}.", page)
            self.assertNotIn("took orders", page)
            self.assertIn("order_by_id: this database didn't do what it must when it was given orders to refuse\n", page)
            self.assertIn("all were, and changed nothing: 6 tried on b.", page)
            self.assertIn("| a | 9 | every answer is right. **It failed this check** |", page)

    def test_a_trial_or_a_run_that_was_cut_off_says_so_first(self):
        bench.write_json(self.path("all.json"), {"started": "2026-12-31T08:00:00+00:00", "finished": None, "failed": []})
        self.timed("a", "order_by_id", preset="try")
        top = self.page().split("- **Machine:**")[0]
        self.assertIn("only a trial", top)
        self.assertIn("isn't finished", top)
        bench.write_json(self.path("all.json"), {"started": "x", "finished": "y", "failed": []})
        self.timed("a", "order_by_id")
        top = self.page().split("- **Machine:**")[0]
        self.assertNotIn("only a trial", top)
        self.assertNotIn("isn't finished", top)
        self.assertTrue(top.startswith("# Results\n"))

    def test_a_void_result_has_no_figure_and_is_listed(self):
        bench.write_json(self.path("all.json"), {"started": "x", "finished": "y", "failed": []})
        lines, good = bench.outcome(self.dir, self.dir)
        self.assertTrue(good)
        self.assertEqual(lines, ["Finished at y", "4 results can be used, and nothing failed"])
        lost = {"ok": False, "off_by": {"orders": -1}, "read_back": {"wrong": 1}, "unknown_outcomes": 0}
        for db in "ab":  # a lost write, for any database
            self.timed(db, "insert_order", speed=5678, balance=lost)
            page, (lines, good) = self.page(), bench.outcome(self.dir, self.dir)
            self.assertNotIn("5,678", page)
            self.assertIn(f"- small, {db.upper()}, insert_order: writes don't balance. Counts are off by -1 orders", page.split("- **Machine:**")[0])
            self.assertRegex(page, rf"\n\| {db.upper()} \| 1 \| \*\*void\*\* \|( – \|){{9}} .*void: writes don't balance.* \|\n")
            self.assertIn(f"VOID: small, {db.upper()}, insert_order: writes don't balance. Counts are off by -1 orders", lines)
            self.assertFalse(good)
            self.timed(db, "insert_order")
        self.timed("b", "order_by_id", speed=5678)
        path = self.path("small", "time-b-order_by_id.json")
        bench.write_json(path, (f := bench.read_json(path)) | {"measurements": [f["measurements"][0] | {"wrong": 2}]})  # a wrong answer
        self.assertNotIn("5,678", self.page())
        self.assertEqual(bench.outcome(self.dir, self.dir), (["Finished at y", "VOID: small, B, order_by_id: 2 wrong answers",
                                                    "3 results can be used, and 1 things failed or are void"], False))
        self.timed("b", "order_by_id")
        self.assertTrue(bench.outcome(self.dir, self.dir)[1])
        self.failed("time", "a", "stopped by itself", "mixed")
        self.assertIn("FAILED: small, A, time, mixed: it stopped by itself. exit code 101", bench.outcome(self.dir, self.dir)[0])
        self.assertFalse(bench.outcome(self.dir, self.dir)[1])

    def test_a_run_that_was_cut_off_is_not_a_success(self):
        self.assertFalse(bench.outcome(self.dir, self.dir)[1])
        bench.write_json(self.path("all.json"), {"started": "x", "finished": None, "failed": []})
        lines, good = bench.outcome(self.dir, self.dir)
        self.assertIn("NOT FINISHED", lines[0])
        self.assertFalse(good)

    def test_a_rehearsal_says_so_before_anything_is_timed(self):
        run = {"started": "2026-12-31T08:00:00+00:00", "finished": None, "failed": []}
        bench.write_json(self.path("all.json"), run | {"preset": "try"})
        self.assertTrue(self.page().startswith("# Rehearsal, not results\n\n**This is a rehearsal"))
        bench.write_json(self.path("all.json"), run | {"preset": "final"})
        self.assertNotIn("ehearsal", self.page())
        self.timed("a", "order_by_id", preset="try")  # one trial figure is enough
        self.assertTrue(self.page().startswith("# Rehearsal, not results\n"))

    def test_comparing_leaves_out_a_database_with_a_wrong_answer(self):
        def compared():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                bench.compare(self.dir, self.dir, self.dir)
            return out.getvalue()

        self.assertNotIn("void", compared())
        self.checked("a", wrong=True)
        self.assertEqual(compared().count("nothing to compare: the first is void: this database gave wrong answers when it was checked"), 2)
        self.checked("a")
        os.unlink(self.path("small", "check-a.json"))
        self.assertEqual(compared().count("nothing to compare: the first is void: its answers weren't checked"), 2)

    def test_a_figure_with_nothing_behind_it(self):
        m = measurement([0, 0])
        for r in m["repeats"]:
            r["requests"] = 0
        self.assertIn("void: nothing was answered in 2 of 2 repeats", bench.verdict(m, None))
        self.assertTrue(bench.shaky(measurement([100, 100], errors=1)))
        self.assertTrue(bench.shaky(measurement([100, 100], timeouts=1)))


class Again(unittest.TestCase):
    """Timing one commit again, beside the saved figures of an earlier run."""

    names = ["hemolith", "neo4j", "postgres", "sqlite"]
    spec = {"databases": [{"name": n, "label": n, "is_database": True, "cannot": {"filtered_route": "it can't yet"} if n == "hemolith" else {},
                           "notes": ["The client does the last step of `friend_feed`."] if n == "hemolith" else []} for n in names],
            "workloads": ["order_by_id", "customer_by_email", "customer_orders", "insert_order", "place_order", "update_order", "delete_order", "mixed",
                          "products_by_category", "friends_of_friends", "reachable_3", "shortest_route", "filtered_route", "friend_feed"],
            "writes": ["insert_order", "place_order", "update_order", "delete_order", "mixed"]}

    made = {"data": "d", "answers": "q", "image": "i", "options": [], "limit": 10, "server_cores": "0-3", "client_cores": "4-7", "settings": "s", "loading": "l",
            "preset": {"repeats": 5, "seconds": 10.0}}

    def saved(self, db, workload, *speeds, clients=1, made=None, client="x", **changes):
        m = measurement(speeds) | {"clients": clients, "notes": "", "slowest_us": 20_000, "stops": []} | changes
        for r in m["repeats"]:
            r["seconds"] = 10
        return {"database": db, "label": db, "size": "small", "workload": workload, "measurements": [m], "program": {"id": "x", "commit": "c" * 40},
                "depends_on": self.made | (made or {}), "client": client, "preset": "final"}

    def page(self, before, after, failures=(), skipped=(), counts=(1,), loads=(None, None), control=True, old_failures=()):
        """The page for the workloads in `before`. Unless `control` is off, Postgres is there on both sides, and as fast as it was."""
        ws = {f["workload"] for f in before}
        spec = self.spec | {"workloads": [w for w in self.spec["workloads"] if w in ws]}
        sides = []
        for files in (before, after):
            have = {f["workload"] for f in files if f["database"] == "postgres"}
            sides.append([*files, *(self.saved("postgres", w, 100, clients=n) for _, turn in again.TURNS for w in turn.get("postgres", ()) for n in counts
                                    if control and w in ws - have)])
        return again.page(spec, list(counts), (sides[0], old_failures, loads[0]), (sides[1], failures, loads[1]), skipped)

    def row(self, text, start):
        return [c.strip() for c in next(line for line in text.splitlines() if line.startswith("| " + start)).split("|")[1:-1]]

    def test_each_workload_is_timed_once_and_a_write_has_its_server_to_itself(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.dict(bench.PRESETS, again.LENGTHS):
            benches = {k: Runner.bench(None, d, db="hemolith,postgres", preset=k) for k in ("reads", "writes")}
            for b in benches.values():
                b._spec = self.spec
            planned = again.plan(benches)
            asked = [(db["name"], w) for _, turn in planned for db, ws in turn for w in ws]
            self.assertEqual(sorted(w for db, w in asked if db == "hemolith"), sorted(set(self.spec["workloads"]) - {"filtered_route"}))
            self.assertEqual(len(asked), len(set(asked)))
            for b, turn in planned:
                for _, ws in turn:
                    if set(ws) & set(self.spec["writes"]):
                        self.assertEqual(len(ws), 1)
                    self.assertEqual(b.args.preset, "writes" if set(ws) & set(self.spec["writes"]) else "reads")
                # The timing lock may be held for five minutes at most
                self.assertLess(sum(len(ws) for _, ws in turn) * (b.workload_seconds() + 1), bench.LONGEST_TURN)
            self.assertLess(sum(again.seconds_for(*x) for x in planned), 40 * 60)  # preparing takes five

    def test_only_a_change_bigger_than_chance_gets_a_word(self):
        for workload, new, word in (("order_by_id", 119, ""), ("order_by_id", 121, "faster"), ("order_by_id", 84, ""), ("order_by_id", 83, "SLOWER"),
                                    ("insert_order", 149, ""), ("insert_order", 151, "faster"), ("insert_order", 67, ""), ("insert_order", 66, "SLOWER")):
            text, good = self.page([self.saved("hemolith", workload, 100)], [self.saved("hemolith", workload, new)])
            self.assertEqual(self.row(text, workload)[1:5], ["100", rate_of(new), f"{new - 100:+d}%", word])
            self.assertTrue(good)
            self.assertIn("- `filtered_route` is left out, because it can't yet.\n- The client does the last step of `friend_feed`.\n", text)

    def test_a_void_figure_is_never_compared(self):
        for before, after in (({}, {"notes": "void: 3 wrong answers", "wrong": 3}), ({"notes": "void: 3 wrong answers", "wrong": 3}, {})):
            text, _ = self.page([self.saved("hemolith", "order_by_id", 100, **before)], [self.saved("hemolith", "order_by_id", 900, **after)])
            self.assertIn("void", self.row(text, "order_by_id"))
            self.assertEqual(self.row(text, "order_by_id")[3:5], ["–", ""])
            self.assertIn("0 are faster and 0 are slower", text)
            self.assertFalse(self.page([self.saved("hemolith", "order_by_id", 100, **before)], [self.saved("hemolith", "order_by_id", 900, **after)])[1])

    def test_a_figure_with_other_options_is_not_taken_for_the_usual_one(self):
        other = self.saved("hemolith", "order_by_id", 900) | {"options": ["log_mb=64"]}
        text, _ = self.page([self.saved("hemolith", "order_by_id", 100), other], [self.saved("hemolith", "order_by_id", 100)])
        self.assertEqual(self.row(text, "order_by_id")[1:4], ["100", "100", "+0%"])

    def test_it_says_when_the_machine_has_changed(self):
        before = [self.saved("hemolith", "order_by_id", 100), self.saved("postgres", "order_by_id", 100)]
        text, _ = self.page(before, [self.saved("hemolith", "order_by_id", 60), self.saved("postgres", "order_by_id", 60)])
        self.assertIn("Careful: the machine wasn't as it was", text)
        self.assertIn("order_by_id with 1 client -40% (slower)", text)
        text, _ = self.page(before, [self.saved("hemolith", "order_by_id", 60), self.saved("postgres", "order_by_id", 95)])
        self.assertNotIn("Careful", text)

    def test_what_is_missing_is_said_and_fails(self):
        before = [self.saved("hemolith", w, 100) for w in ("order_by_id", "mixed")]
        text, good = self.page(before, [self.saved("hemolith", "order_by_id", 100)], skipped=[("hemolith", "mixed")])
        self.assertFalse(good)
        self.assertIn("there was no time for hemolith: mixed", text)
        failed = {"database": "hemolith", "label": "Hemolith", "step": "time", "workload": "mixed", "kind": "stopped by itself", "why": "exit code 137"}
        text, good = self.page(before, [self.saved("hemolith", "order_by_id", 100)], failures=[failed])
        self.assertFalse(good)
        self.assertIn("Hemolith, time, mixed: it stopped by itself. exit code 137", text)
        self.assertFalse(self.page(before, [self.saved("hemolith", "order_by_id", 100)])[1])  # and nobody knows why

    def test_stops_are_shown_with_how_long_was_measured(self):
        stop = [{"seconds": 2.5, "began": ""}, {"seconds": 1.5, "began": ""}]
        text, _ = self.page([self.saved("hemolith", "mixed", 100, 100, stops=stop, slowest_us=2_600_000)], [self.saved("hemolith", "mixed", 100)])
        waits = text[text.index("The longest waits"):]
        self.assertEqual(self.row(waits, "mixed"), ["mixed, 1", "2.60 s", "4.0 s in 2, of 20 s", "0.02 s", "none in 10 s"])
        # An older client left the list out when nothing had stopped, and also when it couldn't count. And one slow client waits as long every time
        slow, old = self.saved("hemolith", "mixed", 100, stops=stop, p50_us=2e6), self.saved("hemolith", "mixed", 100)
        del old["measurements"][0]["stops"]
        text, _ = self.page([old], [slow])
        self.assertEqual(self.row(text[text.index("The longest waits"):], "mixed")[2::2], ["none noted in 10 s", "none in 10 s"])

    def test_every_figure_has_to_be_there_on_both_sides(self):
        many = lambda db, w, counts: [self.saved(db, w, 100) | {"measurements": [self.saved(db, w, 100, clients=n)["measurements"][0] for n in counts]}]
        ours, theirs = lambda counts=(1, 8): many("hemolith", "order_by_id", counts), lambda counts=(1, 8): many("postgres", "order_by_id", counts)
        text, good = self.page(ours() + theirs(), ours() + theirs(), counts=(1, 8), control=False)
        self.assertTrue(good, text)
        self.assertIn("Of 2 speeds, 0 are faster", text)
        for before, after, said in ((ours() + theirs(), ours(), "- now: there's no figure for postgres: order_by_id with 1 or 8 clients"),
                                    (ours() + theirs(), ours([1]) + theirs(), "- now: there's no figure for hemolith: order_by_id with 8 clients"),
                                    (ours([8]) + theirs(), ours() + theirs(), "- before: there's no figure for hemolith: order_by_id with 1 client\n"),
                                    (ours() + theirs([1]), ours() + theirs(), "- before: there's no figure for postgres: order_by_id with 8 clients")):
            text, good = self.page(before, after, counts=(1, 8), control=False)
            self.assertFalse(good)
            self.assertIn(said, text)
        self.assertIn("**Only 1 of 2 speeds could be compared.**", self.page(ours() + theirs(), ours([1]) + theirs(), counts=(1, 8), control=False)[0])
        whole = again.page(self.spec, [1, 8], (ours() + theirs(), [], None), (ours() + theirs(), [], None), [])
        self.assertFalse(whole[1])  # the earlier run didn't have the other workloads at all
        self.assertIn("- before: there's no figure for hemolith: mixed with 1 or 8 clients", whole[0])
        failed = {"database": "hemolith", "label": "Hemolith", "step": "safety", "workload": None, "kind": "didn't flush every commit", "why": ""}
        text, good = self.page(ours() + theirs(), ours() + theirs(), counts=(1, 8), control=False, old_failures=[failed])
        self.assertFalse(good)
        self.assertIn("- before: Hemolith, safety: it didn't flush every commit", text)

    def test_only_what_was_made_the_same_way_is_compared(self):
        base = self.saved("hemolith", "order_by_id", 100)
        for key, words in (("data", "data"), ("answers", "questions"), ("image", "image"), ("options", "options"), ("limit", "time limit for a request"),
                           ("server_cores", "server cores"), ("client_cores", "client cores")):
            text, good = self.page([base], [self.saved("hemolith", "order_by_id", 900, made={key: "other"})])
            self.assertFalse(good)
            self.assertEqual(self.row(text, "order_by_id")[3:5], ["–", ""])
            self.assertIn(f"hemolith: order_by_id can't be compared, because before and now had different {words}\n", text)
        # Hemolith's own settings may be what has changed, so that's compared, and said
        text, good = self.page([base], [self.saved("hemolith", "order_by_id", 900, made={"settings": "other"}, client="y")])
        self.assertTrue(good)
        self.assertEqual(self.row(text, "order_by_id")[3:5], ["+800%", "faster"])
        self.assertIn("**Careful: Hemolith's settings changed too,**", text)
        self.assertIn("**Careful: the client's code has changed since,**", text)
        self.assertNotIn("Careful", self.page([base], [base])[0])
        # Postgres can only show what the machine did if the same two clients asked it
        ours, theirs = self.saved("hemolith", "order_by_id", 100, client="y"), self.saved("postgres", "order_by_id", 200, client="y")
        self.assertIn("Postgres was asked by the same two clients.", self.page([base], [ours, theirs])[0])
        self.assertIn("**Careful: the machine or the client wasn't as it was.** Postgres hasn't changed", self.page([base], [ours, theirs])[0])
        for after in ([base, theirs], [ours]):
            text = self.page([base], after)[0]
            self.assertIn("**Hemolith and Postgres weren't asked by the same two clients,**", text)
            self.assertNotIn("asked by the same two clients.", text)
        # But a Postgres with other settings can't show whether the machine has changed
        text, good = self.page([base], [base, self.saved("postgres", "order_by_id", 900, made={"settings": "other"})])
        self.assertFalse(good)
        self.assertNotIn("the machine wasn't as it was", text)
        self.assertNotIn("Postgres now, beside before", text)
        self.assertIn("postgres: order_by_id can't be compared, because before and now had different settings\n", text)

    def test_a_load_says_who_did_it(self):
        one = lambda c, **more: {"id": c, "commit": c * 40} | more
        old = {"seconds": 600, "bytes": 2e9, "goes": 3, "programs": [one("a"), one("b", edited=True)], "stops": [{"seconds": 2}]}
        new = {"seconds": 90, "bytes": 1e9, "program": one("c"), "start_seconds": 0.4}
        base = self.saved("hemolith", "order_by_id", 100)
        text, _ = self.page([base], [base], loads=(old, new))
        text = text[text.index("**Loading.**"):]
        self.assertEqual(self.row(text, "loaded by")[1:], [f"commit {'a' * 12} (file a) and then commit {'b' * 12}, with changes that weren't committed (file b)",
                                                           f"commit {'c' * 12} (file c)"])
        self.assertEqual(self.row(text, "stops of")[1:], ["1 in the last of 3 goes", "nobody counted"])

    def test_nothing_is_written_beside_an_earlier_run(self):
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            before, work, data = (os.path.join(d, "old", x) for x in ("results", "run", "data"))
            for path in (before, work, data):
                os.makedirs(path)
            os.symlink(work, os.path.join(d, "link"))
            seen = lambda: sorted(os.path.relpath(os.path.join(r, x), d) for r, ds, fs in os.walk(d) for x in ds + fs)
            was = seen()
            for home in (work, os.path.join(d, "link"), data, before):
                with unittest.mock.patch.object(sys, "argv", ["again.py", "HEAD", "--before", before, "--before-work", work, "--data", data, "--work", home]), \
                        unittest.mock.patch.object(bench, "capture", lambda *a, **k: "a" * 40), unittest.mock.patch.object(bench.signal, "signal"), \
                        self.assertRaisesRegex(SystemExit, "NOT STARTED: this would write in"):
                    again.main()
                self.assertEqual(seen(), was)
            self.assertRaises(SystemExit, again.refuse_overlap, d, before)  # or hold one of them
            again.refuse_overlap(os.path.join(d, "older"), os.path.join(d, "old"))
            # A run that's still going there, or was only a trial, is found out before anything is made too
            for preset, held, why in (("final", True, "a run is using"), ("try", False, "is only a rehearsal"), ("rehearsal", False, "is only a rehearsal")):
                bench.write_json(os.path.join(before, "small", "time-hemolith-order_by_id.json"), self.saved("hemolith", "order_by_id", 100) | {"preset": preset})
                claimed, was = bench.claim(work, True), seen()
                if not held:
                    claimed.close()
                with unittest.mock.patch.object(sys, "argv", ["again.py", "HEAD", "--before", before, "--before-work", work, "--data", data, "--work", os.path.join(d, "new")]), \
                        unittest.mock.patch.object(bench, "capture", lambda *a, **k: "a" * 40), unittest.mock.patch.object(bench.signal, "signal"), \
                        self.assertRaisesRegex(SystemExit, "NOT STARTED: .*" + why):
                    again.main()
                self.assertEqual(seen(), was)
                claimed.close()
            # Neither does a link inside its own folder lead there. One that stays inside is fine
            home = bench.ensure(os.path.join(d, "newer", "a" * 12))
            os.symlink(home, os.path.join(home, "same"))
            again.refuse_links(home)
            for name, target in (("results", before), ("run", work), ("run/small", d), ("page.md", os.path.join(before, "README.md"))):
                link = os.path.join(home, name)
                bench.ensure(os.path.dirname(link))
                os.symlink(target, link)
                was = seen()
                with unittest.mock.patch.object(sys, "argv", ["again.py", "HEAD", "--before", before, "--before-work", work, "--data", data, "--work", os.path.join(d, "newer")]), \
                        unittest.mock.patch.object(bench, "capture", lambda *a, **k: "a" * 40), unittest.mock.patch.object(bench.signal, "signal"), \
                        self.assertRaisesRegex(SystemExit, f"NOT STARTED: {link} is a link to {target}, "):
                    again.main()
                self.assertEqual(seen(), was)
                os.unlink(link)

    def test_a_figure_that_was_not_made_like_hemoliths_is_left_out(self):
        ours = self.saved("hemolith", "customer_orders", 100)
        theirs = lambda **made: [self.saved(db, "customer_orders", 999, made=made) for db in ("postgres", "neo4j", "sqlite")]
        text, good = self.page([ours, *theirs()], [ours])
        self.assertEqual(self.row(text, "customer_orders")[5:], ["999", "", "999", "999"])
        self.assertNotIn("Left out", text)
        for key, words in (("data", "data"), ("answers", "questions"), ("limit", "time limit for a request"), ("server_cores", "server cores"), ("client_cores", "client cores")):
            text, good = self.page([ours, *theirs(**{key: "other"})], [ours])
            self.assertEqual(self.row(text, "customer_orders")[5:], ["–", "", "–", "–"])
            self.assertIn(f"- neo4j: customer_orders with 1: different {words}\n", text)
        # SQLite runs inside its client, so the two share their cores
        lite = self.saved("sqlite", "customer_orders", 999, made={"client_cores": "0-3"}) | {"embedded": True}
        self.assertEqual(self.row(self.page([ours, lite], [ours])[0], "customer_orders")[-1], "999")

    def from_start_to_page(self, d, *more, was=100, speeds=lambda db, w: 200 if db == "hemolith" else 100, wrong=()):
        """Runs all of it, apart from the servers. Returns how it ended, its page and what was timed."""
        before, commit, timed = os.path.join(d, "old", "results"), "c" * 40, []

        def proofs(b, raw):
            for db in b.databases():
                bench.write_json(os.path.join(raw, f"check-{db['name']}.json"), {"wrong": False, "depends_on": b.depends_on("check", db)})
                bench.write_json(os.path.join(raw, f"safety-{db['name']}.json"), {"ok": True, "depends_on": b.depends_on("safety", db)})

        def result(b, db, w, speed):
            f = self.saved(db["name"], w, speed)
            f["measurements"] = [self.saved(db["name"], w, speed, clients=n, wrong=3 if (db["name"], w) in wrong and b.args.preset != "final" else 0)["measurements"][0] for n in (1, 8, 32)]
            write = {"balance": {"ok": True, "off_by": {}, "read_back": {"wrong": 0}, "unknown_outcomes": 0}} if w in self.spec["writes"] else {}
            return f | write | {"depends_on": b.depends_on("time", db), "data": b.data_id(), "server_cores": b.args.server_cores, "client_cores": b.args.client_cores,
                                "preset": b.args.preset, "program": {"id": "x", "commit": commit} if db["name"] == "hemolith" else None}

        def prepare(a, args, c):
            self.assertEqual(c, commit)
            b = again.with_args(args)
            proofs(b, b.raw)

        def time_turn(b, turn, keep_going):
            for db, ws in turn:
                timed.extend((db["name"], w) for w in ws)
                for w in ws:
                    bench.write_json(b.result_path(db, w), result(b, db, w, speeds(db["name"], w)))
            return [argparse.Namespace(db=db, workloads=ws, trouble=None) for db, ws in turn]

        for name in ("small/manifest.json", "small-answers/order_by_id.jsonl"):
            bench.write_json(os.path.join(d, "old", "data", name), {})
        spec = self.spec | {"databases": [x for x in self.spec["databases"] if x["name"] in ("hemolith", "postgres")]}
        with unittest.mock.patch.object(bench.Bench, "spec", spec), unittest.mock.patch.object(bench, "capture", lambda *a, **k: commit), \
                unittest.mock.patch.object(again, "prepare", prepare), unittest.mock.patch.object(again.atexit, "register"), unittest.mock.patch.object(bench.signal, "signal"), \
                unittest.mock.patch.object(bench.Bench, "time_turn", time_turn), unittest.mock.patch.dict(bench.PRESETS), unittest.mock.patch.dict(os.environ), \
                contextlib.redirect_stdout(io.StringIO()), warnings.catch_warnings(action="ignore", category=ResourceWarning):  # its claims last until it ends
            old = bench.Bench(argparse.Namespace(**vars(bench.options().parse_args(["time", "--data", os.path.join(d, "old", "data"), "--work", bench.ensure(os.path.join(d, "old", "run")),
                                                                                     "--results", before, "--preset", "final"])) | {"size": "small"}))
            proofs(old, old.raw)
            for db in old.databases():
                for w in old.workloads(db=db):
                    bench.write_json(old.result_path(db, w), result(old, db, w, was))
            with unittest.mock.patch.object(sys, "argv", ["again.py", "HEAD", "--before", before, "--before-work", os.path.join(d, "old", "run"), "--data", os.path.join(d, "old", "data"),
                                                          "--work", os.path.join(d, "new"), "--no-lock", *more]):
                try:
                    code = again.main() or 0
                except SystemExit as e:
                    code = e.code
        page = os.path.join(d, "new", commit[:12], "page.md")
        return code, bench.text_of(page) if os.path.exists(page) else "", timed

    def test_from_start_to_page(self):
        with tempfile.TemporaryDirectory() as d:
            code, text, timed = self.from_start_to_page(d)
            self.assertEqual(code, 0, text)
            self.assertEqual(len(timed), 16)
            self.assertIn("Of 39 speeds, 39 are faster and 0 are slower by more than chance. Requests a second, with 1, 8 or 32 clients:", text)
            self.assertEqual(self.row(text, "order_by_id, 8")[1:7], ["100", "200", "+100%", "faster", "100", "100"])
            self.assertIn("5 × 10 s for each figure\n", text)
            self.assertIn("3 × 5 s or 3 × 10 s for each figure\n", text)
            self.assertNotIn("Careful", text)
            self.assertEqual(self.from_start_to_page(d)[2], [])  # and all of that is done, so the next start has nothing to time
            # Whoever asks for new figures doesn't get the old ones when there's no time
            code, text, timed = self.from_start_to_page(d, "--again", "--minutes", "0")
            self.assertEqual((code, timed), (1, []))
            self.assertIn("**Only 0 of 39 speeds could be compared.**", text)
            self.assertIn("- now: there was no time for hemolith: order_by_id\n", text)
            # With other cores, what's there can't be used. And with no time for new ones, there's nothing to show
            code, text, timed = self.from_start_to_page(d, "--server-cores", "40-43", "--minutes", "0")
            self.assertEqual((code, timed), (1, []))
            self.assertIn("**Only 0 of 39 speeds could be compared.**", text)
            self.assertIn("- now: there was no time for hemolith: order_by_id\n", text)
            self.assertEqual(self.row(text, "order_by_id, 8")[1:5], ["100", "–", "–", ""])
            # Timed on other cores than before, they can't be compared either
            code, text, timed = self.from_start_to_page(d, "--server-cores", "40-43")
            self.assertEqual((code, len(timed)), (1, 16))
            self.assertIn("- hemolith: order_by_id can't be compared, because before and now had different server cores\n", text)
        with tempfile.TemporaryDirectory() as d:
            code, text, _ = self.from_start_to_page(d, wrong=[("hemolith", "mixed")])
            self.assertEqual(code, 1)
            self.assertIn("- now, void: small, hemolith, mixed: 3 wrong answers\n", text)
            self.assertEqual(self.row(text, "mixed, 8")[1:5], ["100", "void", "–", ""])

    def test_only_what_was_asked_for_is_judged(self):
        with tempfile.TemporaryDirectory() as d:
            code, text, timed = self.from_start_to_page(d, "--workloads", "order_by_id,filtered_route")
            self.assertEqual((code, timed), (0, [("hemolith", "order_by_id"), ("postgres", "order_by_id")]), text)
            self.assertIn("Of 3 speeds, 3 are faster", text)
            self.assertNotIn("customer_by_email", text)
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("NOT STARTED", self.from_start_to_page(d, "--workloads", "filtered_route")[0])
        # An old figure that's void matters only with a number of clients that was asked for
        old = [self.saved("hemolith", "mixed", 100) | {"measurements": [self.saved("hemolith", "mixed", 100, clients=n, notes=why)["measurements"][0]
                                                                         for n, why in ((1, ""), (32, "void: 1 wrong answers"))]}]
        for counts, right in ((1,), True), ((1, 32), False):
            new = [self.saved("hemolith", "mixed", 100) | {"measurements": [self.saved("hemolith", "mixed", 100, clients=n)["measurements"][0] for n in counts]}]
            text, good = self.page(old, new, counts=counts)
            self.assertEqual((good, "1 wrong answers" in text), (right, not right))

    def test_what_an_earlier_start_left_is_not_taken_for_now(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.dict(bench.PRESETS, again.LENGTHS):
            benches = {k: Runner.bench(None, d, db="hemolith,postgres", preset=k) for k in ("reads", "writes")}
            for b in benches.values():
                b._spec = self.spec
            files = []
            for w, b in (("order_by_id", benches["reads"]), ("mixed", benches["writes"])):
                db = b.databases()[0]
                bench.write_json(b.result_path(db, w), {"database": "hemolith", "workload": w, "depends_on": b.depends_on("time", db)})
                files.append(bench.read_json(b.result_path(db, w)))
            self.assertEqual(again.made_now(benches, files, []), files)
            self.assertEqual(again.made_now(benches, files, [("hemolith", "mixed")]), files[:1])  # there was no time to do it again
            for b in benches.values():
                b.args.server_cores = "40-43"
            self.assertEqual(again.made_now(benches, files, []), [])

    def test_nothing_starts_that_would_end_too_late(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.dict(bench.PRESETS, again.LENGTHS), contextlib.redirect_stdout(io.StringIO()):
            benches = {k: Runner.bench(None, d, db="hemolith,postgres", preset=k) for k in ("reads", "writes")}
            timed = []
            for b in benches.values():
                b._spec = self.spec
                b.time_turn = lambda turn, **_: timed.append(turn) or []
            first = again.seconds_for(*again.plan(benches)[0])
            skipped = again.measure(benches, time.time() + first + 5)
            self.assertGreaterEqual(len(timed), 1)
            self.assertEqual(sorted([(db["name"], w) for t in timed for db, ws in t for w in ws] + skipped),
                             sorted((db["name"], w) for _, t in again.plan(benches) for db, ws in t for w in ws))
            self.assertEqual(len(again.measure(benches, time.time())), 16)
            timed.clear()
            again.measure(benches, time.time() + first - 5)
            self.assertNotIn(again.plan(benches)[0][1], timed)


def rate_of(v):
    return bench.rate(v)


class Copies(unittest.TestCase):
    def test_logs_that_are_files_get_real_copies_too(self):
        with tempfile.TemporaryDirectory() as d:  # it may not be able to clone files, so `run` asks for "auto" and we look at what was wanted
            source, target, ran = os.path.join(d, "loaded"), os.path.join(d, "copy"), []
            for p in ("server/databases/1/data", "server/databases/1/log0", "server/databases/1/log1", "server/users/log0", "wal/one"):
                os.makedirs(os.path.dirname(os.path.join(source, p)), exist_ok=True)
                with open(os.path.join(source, p), "w") as f:
                    f.write(p)
            b = Runner.bench(None, d)

            def run(command, **kw):
                ran.append(command)
                return subprocess.run([c.replace("--reflink=always", "--reflink=auto") for c in command], check=True)

            with unittest.mock.patch.object(bench, "run", run):
                b.copy(source, target, ["server/databases/*/log?", "server/users/log?", "wal"])
                real = {os.path.relpath(c[-2], source) for c in ran if "--reflink=never" in c}
                self.assertEqual(real, {"server/databases/1/log0", "server/databases/1/log1", "server/users/log0", "wal"})
                with open(os.path.join(target, "server/databases/1/log1")) as f:
                    self.assertEqual(f.read(), "server/databases/1/log1")
                self.assertTrue(os.path.exists(os.path.join(target, "wal", "one")))
                with self.assertRaises(SystemExit):  # a log that has moved must not pass for one that was copied
                    b.copy(source, target, ["server/journal"])


if __name__ == "__main__":
    unittest.main()
