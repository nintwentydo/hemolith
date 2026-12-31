"""Tests for the oracle and the runner. No database needed: python3 -m unittest discover -s bench"""

import argparse
import contextlib
import io
import itertools
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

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



class Quiet(unittest.TestCase):
    """A test with a folder of its own, and what the runner says kept in `said`."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir, self.said = folder.name, io.StringIO()
        out = contextlib.redirect_stdout(self.said)
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def patch(self, *a, **k):
        p = patch.object(*a, **k)
        self.addCleanup(p.stop)
        return p.start()

    def fails(self, kind, job, *a, **k):
        """Do this, which has to fail in this way, and return why it says it did."""
        with self.assertRaises(bench.Trouble) as e:
            job(*a, **k)
        self.assertEqual(e.exception.kind, kind, e.exception.why)
        return e.exception.why


def going(pid):
    with contextlib.suppress(OSError):
        return " Z " not in bench.text_of(f"/proc/{pid}/stat")
    return False


class Programs(Quiet):
    """Nothing we start may run for ever, or be left behind."""

    def setUp(self):
        super().setUp()
        self.patch(bench, "STARTED", {})
        self.patch(bench, "TOLD", [])

    def docker(self, script):
        """Put a stand-in for `docker` first in the path."""
        path = os.path.join(self.dir, "docker")
        with open(path, "w") as f:
            f.write(f"#!{sys.executable}\nimport os, sys, time\n{script}")
        os.chmod(path, 0o755)
        p = patch.dict(os.environ, {"PATH": self.dir + os.pathsep + os.environ["PATH"]})
        p.start()
        self.addCleanup(p.stop)

    def test_one_that_takes_too_long_ends_with_all_it_started(self):
        child = "import os, time; pid = os.fork(); print(pid or '', end='', flush=True); time.sleep(60)"
        for stop in ("run", "expect", "leave_nothing"):
            began, path = time.time(), os.path.join(self.dir, "worker")
            if stop == "run":
                with open(path, "w") as f:
                    self.fails("stopped answering", bench.run, [sys.executable, "-c", child], 0.5, stdout=f)
                worker = bench.text_of(path)
            else:
                p = bench.begin([sys.executable, "-c", child], stdout=subprocess.PIPE)
                worker = os.read(p.stdout.fileno(), 20).decode()
                if stop == "expect":
                    self.assertIn("before it said READY", self.fails("stopped answering", bench.expect, p, "READY", 0.2))
                else:
                    bench.leave_nothing()
                p.wait(5)
                p.stdout.close()
            time.sleep(0.1)
            self.assertFalse(going(worker), stop)
            self.assertLess(time.time() - began, 5)

    def test_a_client_that_lost_its_server_says_so(self):
        driver = os.path.join(self.dir, "driver")
        with open(driver, "w") as f:
            f.write("#!/bin/sh\necho '3 with 8 clients: no answer' >&2; echo RESULT; exit $1\n")
        os.chmod(driver, 0o755)
        for code, kind in (("3", "stopped answering"), ("1", "failed")):
            self.assertIn("no answer", self.fails(kind, bench.run, [driver, code], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
            p = bench.begin([driver, code], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.fails(kind, bench.expect, p, "DONE", 5)
            p.stdout.close()
        self.fails("failed", bench.run, ["sh", "-c", "exit 3"])  # any other program can end with 3 too
        self.assertEqual(bench.run([driver, "3"], check=False, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL).returncode, 3)

    def test_what_comes_before_the_word_is_returned(self):
        p = bench.begin(["printf", "RESULT a\\nLATE order_by_id with 8 clients\\nDONE\\nmore\\n"], stdout=subprocess.PIPE)
        self.assertEqual(bench.expect(p, "DONE", 5), ["RESULT a", "LATE order_by_id with 8 clients"])
        self.assertEqual(p.stdout.readline(), "more\n")
        self.assertIn("LATE order_by_id with 8 clients", self.said.getvalue())
        p.wait()
        p.stdout.close()

    def test_a_container_that_docker_is_still_making_is_waited_for(self):
        # `run` takes a moment and then goes on for ever, and `ps` knows a container only once it has been made
        made = os.path.join(self.dir, "made")
        self.docker(f"""
made = {made!r}
if sys.argv[1] == "run":
    if os.fork() == 0:  # Docker's own service, which nobody can stop
        os.setsid()
        time.sleep(0.7)
        open(made, "w").close()
        os._exit(0)
    time.sleep(60)
elif sys.argv[1] == "ps" and os.path.exists(made):
    print("abc")
elif sys.argv[1] == "rm" and sys.argv[-1] == "abc":
    os.unlink(made)
""")
        for stop in (bench.leave_nothing, None):
            command = ["docker", "run", "--name", "x"]
            if stop:
                p = bench.begin(command)
                time.sleep(0.2)
                stop()
                self.assertEqual(p.wait(5), -9)
            else:
                self.fails("stopped answering", bench.run, command, 0.2)
            time.sleep(0.8)
            self.assertFalse(os.path.exists(made))

    def test_only_our_own_containers_are_removed(self):
        self.docker(f"""
with open({os.path.join(self.dir, "asked")!r}, "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "ps":
    print("abc")
""")
        bench.leave_nothing()
        self.assertEqual(bench.text_of(os.path.join(self.dir, "asked")).splitlines(), [f"ps -aq --filter label=baselines.run={os.getpid()}", "rm -f -v abc"])

    def test_being_told_to_stop_twice_stops_once_and_leaves_nothing(self):
        # systemd tells the whole group and `timeout` passes it on, so a second one can come during the clearing up. One can also come while a program is starting
        program = """if True:
            import os, signal, subprocess, sys, time
            import bench
            bench.containers = lambda name="": []
            signal.signal(signal.SIGTERM, bench.told_to_stop)
            tell, real = lambda: os.kill(os.getpid(), signal.SIGTERM), subprocess.Popen

            def popen(*a, **k):
                if sys.argv[1] == "while starting":
                    tell()
                p = real(*a, **k)
                print(p.pid, flush=True)
                return p

            subprocess.Popen = popen
            try:
                bench.begin(["sleep", "60"])
                if sys.argv[1] == "later":
                    tell()
                time.sleep(10)
            except bench.Stopped:
                tell()
                bench.leave_nothing()
                print("cleared up")
            """
        for when in ("while starting", "later"):
            got = subprocess.run([sys.executable, "-u", "-c", program, when], cwd=bench.HERE, capture_output=True, text=True, timeout=20)
            pid, *rest = got.stdout.split("\n")
            time.sleep(0.1)
            self.assertEqual((rest, going(pid)), (["cleared up", ""], False), got.stderr)

    def test_waits_for_strace_but_not_for_one_that_ended(self):
        status = os.path.join(self.dir, "status")
        ended, tracing = argparse.Namespace(poll=lambda: 1), argparse.Namespace(poll=lambda: None)

        def write(tracer):
            bench.write(status, f"Name:\tx\nTracerPid:\t{tracer}\n")

        write(0)
        self.patch(bench.glob, "glob", lambda _: [status])
        self.fails("failed", bench.wait_for_trace, [1], ended)
        later = threading.Timer(0.4, write, [77])
        later.start()
        began = time.time()
        bench.wait_for_trace([1], tracing)
        self.assertGreater(time.time() - began, 0.3)
        self.patch(bench.glob, "glob", lambda _: [])  # nothing to watch isn't the same as watching everything
        self.fails("failed", bench.wait_for_trace, [1], argparse.Namespace(poll=iter([None, 1]).__next__))

    def test_the_timing_lock_keeps_others_out(self):
        path, order = os.path.join(self.dir, "lock"), []

        def other():
            with bench.held(path):
                order.append("other")

        with bench.held(path):
            t = threading.Thread(target=other)
            t.start()
            time.sleep(0.2)
            order.append("me")
        t.join()
        self.assertEqual(order, ["me", "other"])

    def test_small_helpers(self):
        self.assertEqual(bench.core_list("1,4-5"), [1, 4, 5])
        self.assertEqual(bench.off_by({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 4}), {"b": -1, "c": -4})
        self.assertEqual(bench.flushes_in("7 fdatasync(5 <unfinished ...>\n8 fsync(3) = 0\n7 <... fdatasync resumed>) = 0\n9 write(1)\n"), 2)
        was = {}
        for name, text in (("a", "1"), ("a", "2"), ("b", "2")):
            bench.write(os.path.join(self.dir, name), text)
            was[bench.folder_id(self.dir)] = bench.folder_id(self.dir, lambda n: n == "a")
        self.assertEqual((len(was), len(set(was.values()))), (3, 2))


WORKLOADS = ["order_by_id", "customer_by_email", "customer_orders", "insert_order", "place_order", "update_order", "delete_order", "mixed", "products_by_category", "friends_of_friends",
             "reachable_3", "shortest_route", "filtered_route", "friend_feed"]
WRITES = WORKLOADS[3:8]
WARM = [{"seconds": 5, "per_second": 100, "cpu_us": 9, "reads": 0}] * 4


def measurement(speeds, **changes):
    m = {"database": "postgres", "workload": "order_by_id", "clients": 8, "wrong": 0, "errors": 0, "timeouts": 0, "client_cores_allowed": 4, "settling": WARM, "stops": [], "p50_us": 1500, "slowest_us": 9000,
         "repeats": [{"requests": 5, "seconds": 10, "per_second": s, "client_cores": 1.0} for s in speeds], "void": []} | changes
    return m | {"notes": changes.get("notes", bench.notes_on(m))}


GOOD = {"off_by": {}, "wrong_rows": 0, "read_back": 9, "unknown": 0}


class Worth(unittest.TestCase):
    """What a measurement is worth."""

    def test_what_makes_a_figure_void(self):
        void = lambda balance=GOOD, **changes: "; ".join(bench.why_void(measurement([100, 100], **changes), balance))
        self.assertEqual((void(), void(None)), ("", ""))
        self.assertEqual(void(wrong=1), "1 wrong answers")
        self.assertIn("counts are off by {'orders': -1}", void(GOOD | {"off_by": {"orders": -1}}))
        self.assertIn("2 rows were wrong", void(GOOD | {"wrong_rows": 2}))
        self.assertIn("what became of 9 writes", void(GOOD | {"unknown": 9}))
        self.assertIn("nothing was answered in 1 of 2 repeats", void(repeats=[{"requests": 0, "per_second": 0}, {"requests": 5, "per_second": 9}]))

    def test_what_a_reader_has_to_know(self):
        notes = lambda speeds=(100, 101), **changes: "; ".join(measurement(speeds, **changes)["notes"])
        busy = lambda **more: [{"requests": 5, "seconds": 10, "per_second": 100, "client_cores": 1.0} | more]
        self.assertEqual(notes(), "")
        self.assertEqual(notes(errors=3, timeouts=2), "3 requests failed, and 2 of them had no answer in time")
        self.assertIn("unsteady (50% spread)", notes([50, 100, 100]))
        self.assertIn("client was the limit", notes(repeats=busy(client_cores=3.3)))
        self.assertNotIn("client was the limit", notes(repeats=busy(client_cores=3.3), database="sqlite"))
        self.assertIn("other programs took up to 0.5 of the timing cores", notes(repeats=busy(other_cores=0.3, stolen_cores=0.2)))
        self.assertIn("the machine froze for 0.5 s", notes(repeats=busy(frozen_seconds=0.5)))
        self.assertIn("2 frozen repeats were done again. Counting those too, the median is 60", notes([100, 102], thrown_away=[{"per_second": 20}] * 2))
        self.assertEqual("2 frozen repeats were done again", notes([100, 102], thrown_away=[{"per_second": 97}] * 2))
        self.assertIn("ran out of orders", notes(stopped_early=True))

    def test_whether_it_was_warm(self):
        settled = lambda *stretches: [{"seconds": 5, "per_second": s, "cpu_us": cpu, "reads": reads} for s, cpu, reads in stretches]
        notes = lambda *stretches, **more: "; ".join(measurement([9000, 9000], settling=settled(*stretches), **more)["notes"])
        # Starved, so its speed is level, but requests are getting cheaper
        self.assertIn("still speeding up", notes((1000, 400, 0), (1000, 350, 0), (1000, 300, 0), (1000, 250, 0)))
        self.assertIn("still speeding up", notes((1000, 300, 2.5), (1000, 300, 2.0), (1000, 300, 1.5), (1000, 300, 1.2)))  # filling its cache
        self.assertEqual("", notes((1000, 300, 0.03), (2500, 295, 0.0), (400, 340, 0.0), (2500, 290, 0.01)))  # only the crowd changed
        self.assertIn("too briefly", notes((1000, 300, 0), (1000, 300, 0), (1000, 300, 0)))
        self.assertIn("too briefly", notes())
        level = [(20000, 300, 0)] * 4
        self.assertIn("under half the 20,000 a second", notes(*level, clients=32))
        self.assertEqual("", notes(*level, clients=8))  # it settles with 32, so fewer being slower says nothing

    def test_only_a_change_bigger_than_chance_gets_a_word(self):
        m = lambda speed, **k: measurement([speed], **k)
        for old, new, write, want in ((100, 119, False, ("+19%", "")), (100, 121, False, ("+21%", "faster")), (100, 82, False, ("-18%", "SLOWER")), (100, 84, False, ("-16%", "")),
                                      (100, 149, True, ("+49%", "")), (100, 151, True, ("+51%", "faster")), (100, 60, True, ("-40%", "SLOWER")), (100, 70, True, ("-30%", ""))):
            self.assertEqual(bench.change(m(old), m(new), write), want)
        for old, new in ((None, m(1)), (m(1), None), (m(1, void=["x"]), m(1)), (m(1), m(1, void=["x"])), (m(0), m(1))):
            self.assertEqual(bench.change(old, new, False), ("–", ""))

    def test_waits(self):
        stops = [{"seconds": 2.0}, {"seconds": 1.5}]
        self.assertEqual(bench.waiting(measurement([1, 1], slowest_us=2e6, stops=stops)), ("2.00 s", "3.5 s in 2, of 20 s"))
        self.assertEqual(bench.waiting(measurement([1], slowest_us=2e6, stops=stops, clients=1, p50_us=1e6)), ("2.00 s", "none in 10 s"))
        self.assertEqual(bench.waiting(measurement([1], slowest_us=2e6, stops=None)), ("2.00 s", "nobody counted"))
        self.assertEqual(bench.waiting(measurement([1], void=["x"], stops=stops)), ("–", "–"))
        self.assertEqual(bench.waiting(None), ("–", "–"))


def a_run(speed=100, dbs=("hemolith", "postgres"), counts=(1, 8), **changes):
    """A run that went well."""
    run = {"started": "2026-12-31T00:00:00+00:00", "finished": "2026-12-31T01:00:00+00:00", "size": "small", "preset": "again", "limit": 10, "clients": list(counts), "options": [], "server_cores": "4-7",
           "client_cores": "8-15", "machine": {"processor": "P", "cores": 56, "memory_gb": 101, "kernel": "6", "file_system": "xfs"}, "failed": [], "writes": WRITES, "client": "c", "data": "d", "questions": "q",
           "program": {"id": "i", "commit": "0123456789abcdef"},
           "databases": {db: {"label": db.title(), "image": "i", "settings_files": "s", "notes": [], "cannot": {}, "embedded": False, "load": {"seconds": 9, "bytes": 5e6, "stops": []},
                              "check": {"marked": [], "refused": 6}, "flushes": {"commits": 599, "flushes": 600}} for db in dbs},
           "wanted": {db: ["order_by_id", "insert_order"] for db in dbs}}
    run["results"] = [measurement([speed], database=db, workload=w, clients=n) for db in dbs for w in run["wanted"][db] for n in counts]
    return json.loads(json.dumps(run | changes))


def rows_of(text, name):
    return [[c.strip() for c in line.strip("| ").split("|")] for line in text.splitlines() if line.startswith(f"| {name}")]


class Page(unittest.TestCase):
    def test_a_good_run(self):
        text, good = bench.page(a_run())
        self.assertTrue(good)
        self.assertTrue(text.startswith("# How fast each database is\n\n- **What was timed:** commit 0123456789ab"))
        self.assertEqual(rows_of(text, "order_by_id"), [["order_by_id, 1", "100", "1.50", "100", "1.50"], ["order_by_id, 8", "100", "1.50", "100", "1.50"]])
        self.assertIn("Linux saw 600 flushes for 599 commits", text)

    def test_beside_an_earlier_run(self):
        now, before = a_run(150), a_run(100, ("hemolith", "postgres", "sqlite"))
        now["wanted"]["postgres"] = ["order_by_id"]
        now["results"] = [m for m in now["results"] if m["database"] == "hemolith" or m["workload"] == "order_by_id"]
        for m in now["results"]:
            if m["database"] == "postgres":
                m["repeats"][0]["per_second"] = 101
        text, good = bench.page(now, before)
        self.assertTrue(good, text)
        self.assertEqual(rows_of(text, "order_by_id, 8"), [["order_by_id, 8", "100", "150", "+50%", "faster", "100", "101", "+1%", "", "100"]])
        self.assertEqual(rows_of(text, "insert_order, 8"), [["insert_order, 8", "100", "150", "+50%", "", "100", "", "", "", "100"]])
        self.assertIn("Of 4 speeds, 2 are faster and 0 are slower", text)
        self.assertNotIn("Careful", text)

    def test_a_void_figure_shows_nowhere_and_ends_as_a_failure(self):
        for which in ("now", "before"):
            runs = {"now": a_run(100), "before": a_run(100)}
            m = next(m for m in runs[which]["results"] if m["workload"] == "insert_order" and m["clients"] == 8)
            m |= {"void": ["3 wrong answers"], "notes": ["seen 4711"], "slowest_us": 4711e6, "p50_us": 4711e3}
            m["repeats"][0]["per_second"] = 4711
            for text, good in (bench.page(runs["now"], runs["before"]), *([bench.page(runs["now"])] if which == "now" else [])):
                self.assertFalse(good)
                self.assertNotIn("4,711", text)
                self.assertNotIn("4711", text)
                self.assertIn(f"- {'before: ' if which == 'before' else ''}hemolith, insert_order with 8 clients: void, 3 wrong answers", text)

    def test_whatever_is_missing_is_said_and_ends_as_a_failure(self):
        gone = lambda run, *keep: run | {"results": [m for m in run["results"] if (m["database"], m["workload"]) not in keep]}
        text, good = bench.page(gone(a_run(), ("hemolith", "order_by_id"), ("hemolith", "insert_order")))
        self.assertFalse(good)
        self.assertIn("- hemolith: there are no figures with 1 or 8 clients for order_by_id, insert_order\n", text)
        text, good = bench.page(a_run(), gone(a_run(), ("postgres", "insert_order")))
        self.assertFalse(good)
        self.assertIn("- before: postgres: there are no figures with 1 or 8 clients for insert_order\n", text)
        text, good = bench.page(a_run(), a_run(counts=(1,)))
        self.assertFalse(good)
        self.assertIn("- before: hemolith: there are no figures with 8 clients for order_by_id, insert_order\n", text)
        self.assertTrue(bench.page(a_run(counts=(1,)), a_run())[1])  # nobody asked for more
        failed = {"database": "postgres", "step": "time", "workloads": ["mixed"], "kind": "stopped by itself", "why": "exit code 1 | `x`\ny", "when": ""}
        text, good = bench.page(a_run(failed=[failed]))
        self.assertFalse(good)
        self.assertIn("- postgres, time of mixed: it **stopped by itself**. exit code 1 / 'x' y\n", text)

    def test_a_rehearsal_or_a_run_that_was_cut_off_says_so_first(self):
        text, good = bench.page(a_run(finished=None))
        self.assertFalse(good)
        self.assertLess(text.index("This run isn't finished"), text.index("What was timed"))
        text, good = bench.page(a_run(preset="try"))
        self.assertTrue(good)
        self.assertLess(text.index("This is a rehearsal"), text.index("What was timed"))

    def test_it_says_when_something_else_changed(self):
        text, _ = bench.page(a_run(client="new"), a_run())
        self.assertIn("**Careful: the client has changed too,**", text)
        text, _ = bench.page(a_run(options=["log_mb=64"]), a_run())
        self.assertIn("**Careful: Hemolith's options changed too,**", text)
        before = a_run()
        before["databases"]["hemolith"] |= {"image": "old", "settings_files": "old"}
        self.assertIn("**Careful: Hemolith's base image and settings or queries changed too,**", bench.page(a_run(), before)[0])
        text, _ = bench.page(a_run(100), a_run(200))
        self.assertIn("**Careful: the machine or the client isn't as it was.** The other databases haven't changed, and there was postgres order_by_id with 1 client -50%", text)

    def test_what_a_reader_has_to_know_is_beside_the_figure(self):
        run = a_run()
        run["results"][0]["notes"] = ["unsteady (99% spread)"]
        text, good = bench.page(run)
        self.assertTrue(good)
        self.assertEqual(rows_of(text, "order_by_id, 1")[0][1], "100~")
        self.assertIn("- hemolith order_by_id 1: unsteady (99% spread)", text)

    def test_what_a_database_cannot_do(self):
        run = a_run()
        run["databases"]["hemolith"] |= {"cannot": {"filtered_route": "it can't yet"}, "notes": ["Slow."]}
        text, good = bench.page(run)
        self.assertTrue(good)
        self.assertIn("- Hemolith: `filtered_route` is left out, because it can't yet.\n- Hemolith: Slow.\n", text)


SPEC = {"workloads": WORKLOADS, "writes": WRITES, "databases": [
    {"name": "hemolith", "label": "Hemolith", "image": "i", "is_database": True, "cannot": {"filtered_route": "it can't"}, "program": "p"},
    {"name": "postgres", "label": "Postgres", "image": "j", "is_database": True}, {"name": "noop", "label": "Nothing", "is_database": False}]}


class Runs(Quiet):
    """A run from start to end, with stand-ins for whatever needs a database."""

    def setUp(self):
        super().setUp()
        self.did = []
        self.patch(bench, "TOLD", [])
        self.patch(bench, "STARTED", {})
        self.patch(bench, "containers", lambda name="": [])
        self.patch(bench, "machine", lambda folder: a_run()["machine"])
        self.patch(bench.signal, "signal")
        self.patch(bench, "run", self.no_program)

    def no_program(self, command, *a, **k):
        self.did.append(command)
        said = json.dumps(SPEC) if command[-1] == "spec" else "0123456789abcdef\n" if "rev-parse" in command else "image\n"
        if "-o" in command and "build" in command:
            bench.write(command[-1], "program")
        return subprocess.CompletedProcess(command, 0, said, "")

    def go(self, *options, before=None, steps=None):
        """Do a whole run and return its exit code, its results.json and its page."""
        out = os.path.join(self.dir, f"run-{len(os.listdir(self.dir))}")
        if before:
            options = [*options, "--before", os.path.join(self.dir, "before.json")]
            bench.write(options[-1], json.dumps(before))
        steps = steps or {}

        def step(name, does):
            def job(b, db, *a):
                self.did.append((name, db["name"], b.size, *a))
                if name in steps:
                    steps[name](b, db, *a)
                does(b, db, *a)
            job.__name__ = name
            return job

        def data(b):
            b.run |= {"data": "d", "questions": "q"}

        def check(b, db):
            b.may_time[db["name"]] = [w for w in b.run["wanted"][db["name"]] if w not in WRITES]

        def flushes(b, db):
            b.may_time[db["name"]] += [w for w in b.run["wanted"][db["name"]] if w in WRITES]

        def timed(b, db, ws):
            b.run["results"] += [measurement([100], database=db["name"], workload=w, clients=n) for w in ws for n in b.args.clients]

        stand_ins = {"make_data": data, "load": step("load", lambda b, db: None), "check": step("check", check), "count_flushes": step("count_flushes", flushes), "time": step("time", timed)}
        with patch.multiple(bench.Bench, **stand_ins), self.assertRaises(SystemExit) as e:
            bench.main(["HEAD", "--out", out, "--lock", "", *options])
        self.left = os.listdir(out) if os.path.exists(out) else None
        if not self.left:
            return e.exception.code, None, None
        return e.exception.code, bench.read_json(os.path.join(out, "results.json")), bench.text_of(os.path.join(out, "page.md"))

    def timed(self, db):
        return [ws for name, who, _, *ws in (d for d in self.did if d[0] == "time") if who == db for ws in ws]

    def test_everything_is_timed_once_and_a_write_has_its_server_to_itself(self):
        code, run, text = self.go()
        self.assertEqual(code, 0, text)
        for db, cannot in (("hemolith", ["filtered_route"]), ("postgres", [])):
            jobs = self.timed(db)
            self.assertEqual(sorted(w for ws in jobs for w in ws), sorted(w for w in WORKLOADS if w not in cannot))
            self.assertTrue(all(len(ws) == 1 for ws in jobs if set(ws) & set(WRITES)), jobs)
            self.assertEqual([d[2] for d in self.did if d[:2] == ("check", db)], ["tiny", "small"])
        self.assertEqual((run["program"]["commit"], self.left.count("work")), ("0123456789abcdef", 0))

    def test_no_turn_with_the_lock_is_too_long(self):
        for preset, size in (("again", "small"), ("final", "small"), ("again", "large")):
            b = bench.Bench(bench.options().parse_args(["HEAD", "--out", self.dir, "--preset", preset, "--size", size]))
            b.spec, b.databases, b.run["wanted"] = SPEC, SPEC["databases"][:2], {"hemolith": WORKLOADS, "postgres": bench.A_FEW}
            jobs = list(b.jobs())
            self.assertLessEqual(max(sum(map(b.seconds_for, ws)) for _, ws in jobs), bench.LONGEST_TURN)
            self.assertTrue(size != "large" or all(len(ws) == 1 for _, ws in jobs))
            mine = [i for i, (db, _) in enumerate(jobs) if db["name"] == "postgres"]
            self.assertTrue(mine[0] < 2 and mine[-1] > len(jobs) - 2 - (preset == "final") * 5 - (size == "large") * 5, mine)  # spread over the run
        self.assertIn("NOT STARTED: with that many --clients", self.go("--clients", ",".join(map(str, range(1, 40))))[0])

    def test_with_an_earlier_run_the_others_do_a_few(self):
        code, run, text = self.go("--clients", "1,8", before=a_run() | {"wanted": {}, "results": [measurement([100], database=db, workload=w, clients=n) for db in ("hemolith", "postgres") for w in WORKLOADS for n in (1, 8)],
                                  "server_cores": "48-51", "client_cores": "40-47", "databases": self.theirs()})
        self.assertEqual((code, sorted(w for ws in self.timed("postgres") for w in ws)), (0, sorted(bench.A_FEW)), text)
        self.assertEqual(len([w for ws in self.timed("hemolith") for w in ws]), 13)

    def theirs(self, **postgres):
        ids = {db: {"label": db, "image": image, "settings_files": bench.folder_id(os.path.join(bench.SETTINGS, db))} for db, image in (("hemolith", "i"), ("postgres", "j"))}
        ids["postgres"] |= postgres
        return ids

    def test_nothing_is_timed_if_nothing_could_be_compared(self):
        good = a_run() | {"server_cores": "48-51", "client_cores": "40-47", "databases": self.theirs()}
        for change, says in (({"size": "large"}, "size of the data"), ({"data": "x"}, "data"), ({"questions": "x"}, "questions"), ({"limit": 5}, "time limit"), ({"server_cores": "1"}, "server cores"),
                             ({"client_cores": "1"}, "client cores"), ({"databases": self.theirs(image="x")}, "Postgres"), ({"databases": self.theirs(settings_files="x")}, "Postgres"),
                             ({"finished": None}, "never finished"), ({"preset": "try"}, "only a trial")):
            code, run, _ = self.go(before=good | change)
            self.assertRegex(str(code), f"^NOT STARTED: .*{says}")
            self.assertEqual((run, self.left), (None, None))  # and there's no folder in the way of the next try
        ids = self.theirs()
        ids["hemolith"] |= {"image": "x", "settings_files": "x"}  # these may be what's being tried
        self.assertIn("Careful: Hemolith's base image and settings", self.go("--db", "hemolith", before=good | {"databases": ids})[2])
        self.did.clear()
        self.assertIn("options for the other databases", self.go("--opt", "log_mb=64", before=good)[0])
        self.assertEqual([d for d in self.did if d[0] == "load"], [])

    def test_one_that_fails_has_no_figures_and_the_others_go_on(self):
        def breaks(b, db):
            if db["name"] == "postgres":
                raise bench.Trouble("gave a wrong answer", f"in {b.out}/x and {os.path.expanduser('~')}/y")

        for name, first in (("load", "tiny"), ("check", "tiny"), ("count_flushes", "small")):
            self.did.clear()
            code, run, text = self.go(steps={name: breaks})
            self.assertEqual((code, self.timed("postgres"), len(self.timed("hemolith"))), (1, [], 7), name)
            self.assertEqual([(x["database"], x["kind"], x["why"]) for x in run["failed"]], [("postgres", "gave a wrong answer", "in OUT/x and HOME/y")])
            self.assertIn(f"- postgres, {name.replace('_', ' ')}{' with the tiny data' if first == 'tiny' else ''}: it **gave a wrong answer**", text)
            self.assertIn("- postgres: there are no figures with 1, 8 or 32 clients for order_by_id", text)

    def test_a_failed_timing_costs_only_its_own_figures(self):
        def breaks(b, db, ws):
            if db["name"] == "hemolith" and "mixed" in ws:
                raise ValueError("a mistake of ours")

        code, run, text = self.go(steps={"time": breaks})
        self.assertEqual((code, len(run["results"])), (1, 3 * (12 + 14)))
        self.assertIn("- hemolith, time of mixed: it **failed**. ValueError: a mistake of ours", text)
        self.assertIsNotNone(run["finished"])

    def test_being_told_to_stop_is_not_a_failure_of_a_database(self):
        def stop(b, db, ws):
            if "mixed" in ws:
                raise bench.Stopped

        code, run, text = self.go(steps={"time": stop})
        self.assertEqual((code, run["failed"], run["finished"], sorted(self.left)), (1, [], None, ["page.md", "results.json"]))
        self.assertIn("This run isn't finished", text)

    def test_what_nobody_knows_is_refused(self):
        self.assertIn("nobody knows mongo. There are hemolith, postgres, order_by_id", self.go("--db", "mongo")[0])
        self.assertIn("nobody knows sums", self.go("--workloads", "sums")[0])
        self.assertIn("nobody knows noop", self.go("--db", "noop")[0])
        with self.assertRaisesRegex(SystemExit, "is there already"):
            bench.main(["HEAD", "--out", self.dir])
        self.assertTrue(os.path.exists(self.dir))

    def test_a_server_that_is_built_already(self):
        path = os.path.join(self.dir, "server")
        bench.write(path, "x")
        with patch.object(sys, "argv"):
            out, b = os.path.join(self.dir, "out"), bench.options().parse_args([path, "--out", os.path.join(self.dir, "out"), "--workloads", "mixed,order_by_id"])
        os.mkdir(out)
        b = bench.Bench(b)
        b.build()
        self.assertEqual((b.run["program"], b.run["wanted"]["hemolith"]), ({"id": bench.file_id(path), "commit": None}, ["mixed", "order_by_id"]))
        self.assertIn("a server that was built already", bench.program_words(b.run))


class Steps(Quiet):
    """The steps themselves, with a client that says what we tell it to."""

    def setUp(self):
        super().setUp()
        self.b = b = bench.Bench(bench.options().parse_args(["HEAD", "--out", self.dir, "--size", "tiny"]) if self.patch(bench, "machine", lambda folder: {}) else None)
        os.makedirs(b.pool)
        b.spec, self.db = SPEC, SPEC["databases"][0]
        b.run["wanted"], b.run["databases"] = {"hemolith": ["order_by_id", "friend_feed", "mixed"]}, {"hemolith": {}}
        nothing = lambda *a, **k: contextlib.nullcontext(self.dir + "/copy")
        os.makedirs(self.dir + "/copy")
        b.copy = b.server = nothing

    def says(self, client=(0, "", ""), marking=(0, "  order_by_id: 9 answers checked\nevery answer is right\n", ""), rules=()):
        def run(command, *a, **k):
            code, out, err = marking if "compare" in command else client
            self.marked = command if "compare" in command else None
            return subprocess.CompletedProcess(command, code, out, err)

        self.patch(bench, "run", run)
        self.b.ask = lambda db, command, **k: {"tried": 6, "problems": list(rules)}

    def test_checking(self):
        self.says()
        self.b.check(self.db)
        self.assertEqual((self.b.may_time, self.b.run["failed"]), ({"hemolith": ["order_by_id", "friend_feed"]}, []))
        only = self.marked[self.marked.index("--only") + 1].split(",")
        self.assertEqual(only, [w for w in WORKLOADS if w not in WRITES and w != "filtered_route"])

    def test_a_check_that_finds_something(self):
        wrong = (1, "  order_by_id: 9 answers checked\n  WRONG order_by_id [1]: got 1\n  WRONG order_by_id [2]: got 1\n  WRONG friend_feed: no answers file\n3 problems\n", "")
        for kind, says, words in (
                ("gave a wrong answer", {"marking": wrong}, "WRONG order_by_id [1]: got 1; WRONG friend_feed: no answers file"),
                ("gave a wrong answer", {"marking": (0, "", "Traceback")}, "Traceback"),
                ("gave a wrong answer", {"marking": (1, "", "")}, "The marking said"),
                ("gave a wrong answer", {"client": (1, "", "driver ask: 3 wrong answers")}, "the client said: driver ask: 3 wrong answers"),
                ("broke a rule", {"rules": ["it took an order for nobody"]}, "it took an order for nobody"),
                ("stopped answering", {"client": (3, "", "order_by_id: no answer for 12 s")}, "no answer for 12 s"),
                ("failed", {"client": (1, "", "driver ask: disk full")}, "disk full"),
                ("couldn't do everything", {"client": (1, "".join(f"CAN'T {w}: no\n" for w in WORKLOADS), "couldn't be answered")}, "no")):
            self.says(**says)
            self.assertIn(words, self.fails(kind, self.b.check, self.db))
            self.assertEqual(self.b.may_time, {})

    def test_what_it_could_not_do_has_no_figure_and_the_rest_is_marked(self):
        self.says(client=(1, "CAN'T friend_feed: too slow: 30 s\n", "driver ask: friend_feed couldn't be answered"))
        self.b.check(self.db)
        self.assertEqual(self.b.may_time, {"hemolith": ["order_by_id"]})
        self.assertEqual([(x["workloads"], x["kind"], x["why"]) for x in self.b.run["failed"]], [(["friend_feed"], "couldn't do everything", "too slow: 30 s")])
        self.assertNotIn("friend_feed", self.marked[self.marked.index("--only") + 1])
        self.says()  # and with the next size it could
        self.b.check(self.db)
        self.assertEqual(self.b.may_time, {"hemolith": ["order_by_id"]})

    def test_rows_that_are_off_are_named(self):
        bench.write(os.path.join(self.b.pool, "totals.json"), '{"orders": 5, "likes": 2}')
        self.patch(bench, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
        self.b.ask = lambda db, command, *a, **k: {"orders": 4, "likes": 2} if command == "totals" else {}
        self.assertEqual(self.fails("has the wrong rows", self.b.load, self.db), "totals are off by {'orders': -1}")

    def test_the_balance_after_writing(self):
        ledger = os.path.join(self.dir, "ledger.json")
        bench.write(ledger, '{"unknown": 2}')
        self.patch(bench, "capture", lambda command, **k: json.dumps({"orders": 5, "asked": "--changes" in command}))
        said = {"totals": {"orders": 4, "asked": False}, "changes": {"orders": 5, "asked": True}, "readback": {"wrong": 1, "checked": 7}}
        self.b.ask = lambda db, command, *a, **k: said[command]
        self.assertEqual(self.b.balance(self.db, "", ledger), {"off_by": {"orders": -1}, "wrong_rows": 1, "read_back": 7, "unknown": 2})
        self.b.args.size = "large"
        self.assertEqual(self.b.balance(self.db, "", ledger)["off_by"], {})

    def test_the_memory_cap_is_read_back_from_linux(self):
        for cap, swap, right in ((str(bench.MEMORY), "0", True), (str(bench.MEMORY), "1", False), ("max", "0", False)):
            for name, text in (("memory.max", cap), ("memory.swap.max", swap), ("memory.peak", "77")):
                bench.write(os.path.join(self.dir, name), text + "\n")
            if right:
                self.assertEqual(bench.memory_of(self.dir), 77)
            else:
                self.fails("had another memory cap", bench.memory_of, self.dir)

    def test_an_option_changes_a_setting_that_a_server_starts_with(self):
        started = []
        self.patch(bench, "run", lambda command, *a, **k: started.append(command) or subprocess.CompletedProcess(command, "wait" in command and len(started) == 1, "true false 0", ""))
        self.patch(bench, "containers", lambda name: [])
        self.b.args.opt = ["log_mb=64", "batch=9"]
        with bench.Bench.server(self.b, self.db | {"args": ["serve", "log_mb=256", "rows=5"]}, self.dir, "0"):
            pass
        self.assertEqual(next(c for c in started if c[:2] == ["docker", "run"])[-4:], ["i", "serve", "log_mb=64", "rows=5"])
        self.assertEqual(self.b.client(self.db, "time", data=self.dir)[-4:], ["-opt", "log_mb=64", "-opt", "batch=9"])

    def test_a_port_that_somebody_uses_is_left_alone(self):
        started = []
        self.patch(bench, "run", lambda command, *a, **k: started.append(command) or subprocess.CompletedProcess(command, 0, "", ""))
        with self.assertRaises(bench.Trouble) as e, bench.Bench.server(self.b, self.db, self.dir, "0"):
            pass
        self.assertIn("another server already answers on its port", e.exception.why)
        self.assertEqual([c for c in started if c[0] == "docker"], [])

    def test_a_copy_has_logs_of_its_own_and_goes_away(self):
        source = self.b.loaded({"name": "a"})
        os.makedirs(source + "/wal")
        for name in ("rows", "log1", "log2", "wal/x"):
            bench.write(os.path.join(source, name), name)
        commands, run = [], bench.run
        self.patch(bench, "run", lambda command, *a, **k: commands.append(command) or run(command, *a, **k))
        with bench.Bench.copy(self.b, {"name": "a", "log_dirs": ["log?", "wal"]}) as copy:
            self.assertEqual(sorted(os.listdir(copy)), ["log1", "log2", "rows", "wal"])
            self.assertEqual((os.listdir(copy + "/wal"), bench.text_of(copy + "/wal/x")), (["x"], "wal/x"))
        self.assertEqual(sorted(os.path.basename(c[3]) for c in commands if "--reflink=never" in c), ["log1", "log2", "wal"])
        self.assertFalse(os.path.exists(copy))
        with self.assertRaises(bench.Trouble), bench.Bench.copy(self.b, {"name": "a", "log_dirs": ["none"]}):
            pass


if __name__ == "__main__":
    unittest.main()
