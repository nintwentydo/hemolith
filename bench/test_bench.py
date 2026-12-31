"""Tests for the oracle and the runner. No database needed: python3 -m unittest discover -s bench"""

import argparse
import contextlib
import datetime
import io
import itertools
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench  # noqa: E402
import oracle  # noqa: E402
import trouble  # noqa: E402

# No test may reach the real Docker. The runner removes containers, so a mistake in it could remove everybody's. That has happened: a planted mistake took out
# one filter, and a test that only used the real Docker to find nothing then removed every container on the machine.
NO_DOCKER = "This is the stand-in for Docker"
STAND_IN = tempfile.TemporaryDirectory()
with open(os.path.join(STAND_IN.name, "docker"), "w") as f:  # it has no containers, and can't do anything
    f.write(f"""#!/bin/sh
case "$1" in ps) exit 0;; stand-in) echo "{NO_DOCKER}"; exit 0;; esac
echo "a test asked Docker for: $*" >&2
exit 97
""")
os.chmod(f.name, 0o755)
os.environ["PATH"] = STAND_IN.name + os.pathsep + os.environ["PATH"]
os.environ["DOCKER_HOST"] = "unix:///nowhere"  # so the real one couldn't do anything either


def setUpModule():
    found = shutil.which("docker")
    if found != os.path.join(STAND_IN.name, "docker") or subprocess.run([found, "stand-in"], capture_output=True, text=True).stdout.strip() != NO_DOCKER or os.environ["DOCKER_HOST"] != "unix:///nowhere":
        raise SystemExit(f"NOT STARTED: these tests would use {found}, which may be the real Docker")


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
            write_csv(d, "products", "id,sku,name,category,price,stock", [(i, "s", "N", "x", 10, 250) for i in (518, 519, 8482, 8483)])
            for name in ("orders", "order_lines"):
                start |= oracle.part_of_totals((d, name))
            nothing = dict.fromkeys(("orders", "order_total", "order_lines", "line_quantity", "line_value", "line_products", "order_ids", "line_marks"), 0)
            for name, value in (("totals.json", start), ("ledger.json", nothing | {"deleted": None, "updated": None, "taken": None} | ledger)):
                with open(os.path.join(d, name), "w") as f:
                    json.dump(value, f)
            got = oracle.after(d, d, os.path.join(d, "ledger.json"), changes)
            self.marks, self.stock = got.pop("line_marks"), {k: got.pop(k) for k in list(got) if k.startswith("stock of ")}
            return got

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

    def test_each_product_has_a_stock_of_its_own(self):
        for changes in (False, True):
            self.after(changes, line_marks=-5)
            self.assertEqual((self.marks, set(self.stock.values())), (-5, {250}))
            self.after(changes, taken={"518": 1, "8483": 1}, line_quantity=2)
            self.assertEqual(self.stock, {"stock of 518": 249, "stock of 519": 250, "stock of 8482": 250, "stock of 8483": 249})
            # The right orders, and what they took came from other products. The sum of the stock is right, and so was the sum of a simple hash
            wrong = {"stock of 518": 250, "stock of 519": 249, "stock of 8482": 249, "stock of 8483": 250}
            self.assertEqual(sum(wrong.values()), sum(self.stock.values()))
            off = bench.off_by(wrong, self.stock)
            self.assertEqual(off, {"stock of 518": 1, "stock of 519": -1, "stock of 8482": -1, "stock of 8483": 1})
            self.assertEqual(bench.why_void(measurement([1]), GOOD | {"off_by": off}), ["4 products have the wrong stock, such as number 518"])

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
        self.dir, self.said = os.path.realpath(folder.name), io.StringIO()
        self.patch(bench, "STARTED", {})
        self.patch(bench, "MINE", {})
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
        self.patch(bench, "TOLD", [])

    def docker(self, script):
        """Put another stand-in for `docker` first in the path."""
        path = os.path.join(self.dir, "docker")
        with open(path, "w") as f:
            f.write(f"#!{sys.executable}\nimport os, sys, time\n{script}")
        os.chmod(path, 0o755)
        p = patch.dict(os.environ, {"PATH": self.dir + os.pathsep + os.environ["PATH"]})
        p.start()
        self.addCleanup(p.stop)

    def shared_docker(self):
        """A stand-in with a container of this run between two of other people. It really removes what it's told to. Returns a function that lists what's there."""
        folder = tempfile.mkdtemp(dir=self.dir)
        for name, run in (("a-theirs", str(os.getpid())), ("b-ours", bench.RUN), ("c-nobodys", "")):  # theirs had our process number before us
            bench.write(os.path.join(folder, name), run)
        self.docker(f"""
asked = sys.argv[1:]
os.chdir({folder!r})
if asked[0] == "ps":
    labels = [a.removeprefix("label=baselines.run=") for a in asked if a.startswith("label=")]
    print(*[n for n in sorted(os.listdir()) if not labels or open(n).read() in labels], sep="\\n")
elif asked[:2] == ["container", "inspect"]:
    print(asked[-1], open(asked[-1]).read())
elif asked[0] == "rm":
    for name in asked[3:]:
        os.unlink(os.path.basename(name))
""")
        return lambda: sorted(os.listdir(folder))

    def test_somebody_elses_container_stays_even_if_the_filter_is_missing(self):
        self.patch(bench.time, "sleep")
        there = self.shared_docker()
        self.assertTrue(bench.leave_nothing())
        self.assertEqual(there(), ["a-theirs", "c-nobodys"])
        there, real = self.shared_docker(), subprocess.run
        self.patch(bench.subprocess, "run", lambda command, **k: real([w for w in command if w != "--filter" and not w.startswith("label=")], **k))
        self.assertEqual(bench.containers(), ["a-theirs", "b-ours", "c-nobodys"])  # so it would remove them all
        self.assertFalse(bench.leave_nothing())
        self.assertEqual(there(), ["a-theirs", "c-nobodys"])
        self.assertIn("something asked to remove a-theirs, c-nobodys, which this run didn't make", self.said.getvalue())
        self.fails("failed", bench.remove, ["a-theirs"])
        self.assertEqual(there(), ["a-theirs", "c-nobodys"])

    def test_only_folders_that_this_run_made_are_deleted(self):
        for name in ("work/copy", "work-of-others", "other"):
            os.makedirs(os.path.join(self.dir, name))
        bench.write(os.path.join(self.dir, "work", "file"), "x")
        os.symlink(os.path.join(self.dir, "other"), os.path.join(self.dir, "work", "link"))
        self.fails("failed", bench.delete, os.path.join(self.dir, "work"))  # nobody has said yet that it's ours
        bench.MINE[os.path.join(self.dir, "work")] = os.open(os.path.join(self.dir, "work"), os.O_DIRECTORY)
        for name in ("", "other", "work-of-others", "work/../other", "work/link"):
            self.fails("failed", bench.delete, os.path.join(self.dir, name))
        os.rename(os.path.join(self.dir, "work"), os.path.join(self.dir, "moved"))
        os.makedirs(os.path.join(self.dir, "work", "copy"))  # somebody else's, in the place of ours
        for name in ("work/copy", "work"):
            self.fails("failed", bench.delete, os.path.join(self.dir, name))
        os.rename(os.path.join(self.dir, "work"), os.path.join(self.dir, "theirs"))
        os.rename(os.path.join(self.dir, "moved"), os.path.join(self.dir, "work"))
        for name in ("work/copy", "work/file", "work"):
            bench.delete(os.path.join(self.dir, name))
            self.assertFalse(os.path.exists(os.path.join(self.dir, name)))
        self.assertEqual(sorted(os.listdir(self.dir)), ["other", "theirs", "work-of-others"])

    def test_every_container_says_whose_it_is(self):
        b = bench.Bench(bench.options().parse_args(["HEAD", "--out", self.dir]))
        self.assertIn(f"--label baselines.run={bench.RUN} ", " ".join(b.docker(SPEC["databases"][0], "n", "d", "0")))
        self.docker("print(*sys.argv)")
        build = [os.path.join(bench.HERE, "driver", "build.sh"), self.dir + "/cache", self.dir + "/out"]
        p = bench.begin(build, stdout=subprocess.PIPE, env=os.environ | {"RUN": bench.RUN})
        self.assertIn(f"--name {bench.STARTED[p][1]} --label baselines.run={bench.RUN} ", p.communicate(timeout=5)[0])
        self.assertIn(bench.RUN, bench.STARTED[p][1])  # a number of its own in every name, because stopping and moving go by name
        self.assertIn(bench.RUN, b.name(SPEC["databases"][0], "server"))

    def test_somebody_elses_program_goes_on(self):
        other = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
        try:
            mine = bench.begin(["sleep", "60"])
            gone = bench.begin(["true"])
            gone.wait()
            gone.pid = other.pid  # as if Linux had given its number to another program since
            bench.leave_nothing()
            self.assertEqual(mine.wait(5), -9)
            self.assertEqual(other.communicate("still here", timeout=5)[0], "still here")  # one that's being ended can look alive for a moment, but it can't answer
        finally:
            other.kill()
            other.wait()

    def test_a_group_that_isnt_the_containers_is_refused(self):
        self.docker("print('somebody 77 abc')")
        self.assertIn("which this run didn't start", self.fails("failed", bench.Server("x").group))
        self.docker(f"print('{bench.RUN} 77 abc')")
        for path, right in (("/system.slice/docker-abc.scope", True), ("/user.slice/somebody-else.scope", False)):
            self.patch(bench, "text_of", lambda p: {"/proc/77/cgroup": f"0::{path}\n"}[p])
            if right:
                self.assertEqual(bench.Server("x").group(), "/sys/fs/cgroup" + path)
            else:
                self.fails("stopped by itself", bench.Server("x").group)

    def test_the_tests_refuse_another_docker(self):
        setUpModule()
        with patch.dict(os.environ, {"DOCKER_HOST": "unix:///run/docker.sock"}):
            self.assertRaisesRegex(SystemExit, "NOT STARTED: these tests would use .*, which may be the real Docker", setUpModule)
        self.docker(f"print({NO_DOCKER!r})")  # it says the right thing, but it isn't ours
        self.assertRaisesRegex(SystemExit, "NOT STARTED", setUpModule)
        self.docker("print('Docker version 99')")  # it's where ours should be, but it says something else
        with patch.object(sys.modules[__name__], "STAND_IN", argparse.Namespace(name=self.dir)):
            self.assertRaisesRegex(SystemExit, "NOT STARTED", setUpModule)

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

    def test_workers_end_too_when_what_started_them_has_already_gone(self):
        child = "import os, sys, time; pid = os.fork(); print(pid or '', end='', flush=True); pid or time.sleep(60); os._exit(9)"
        for how in ("run", "leave_nothing"):
            path = os.path.join(self.dir, how)
            with open(path, "w") as f:
                if how == "run":
                    bench.run([sys.executable, "-c", child], check=False, stdout=f)
                else:
                    p = bench.begin([sys.executable, "-c", child], stdout=f)
                    time.sleep(0.5)
                    self.assertTrue(going(bench.text_of(path)))
                    p.wait(5)
                    bench.leave_nothing()
            time.sleep(0.1)
            self.assertFalse(going(bench.text_of(path)), how)

    def test_a_client_that_only_closes_its_output_is_stopped_too(self):
        began, p = time.time(), bench.begin([sys.executable, "-c", "import os, time; os.close(1); time.sleep(20)"], stdout=subprocess.PIPE)
        self.fails("stopped answering", bench.expect, p, "READY", 0.5)
        p.stdout.close()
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
elif sys.argv[1] == "container":
    print("abc", {bench.RUN!r})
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

    def test_starting_is_counted_from_when_the_program_began(self):
        began = datetime.datetime.fromtimestamp(time.time() - 90, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f789Z")  # Docker says it with nanoseconds
        self.docker(f"print({began!r} if sys.argv[1:] == ['inspect', '-f', '{{{{.State.StartedAt}}}}', 'x'] else 'what?')")
        self.assertAlmostEqual(bench.Server("x").up_for(), 90, delta=5)

    def test_only_our_own_containers_are_removed(self):
        self.patch(bench.time, "sleep")
        asked, mine = os.path.join(self.dir, "asked"), f"ps -aq --filter label=baselines.run={bench.RUN}"
        look = 'container inspect -f {{.Id}} {{index .Config.Labels "baselines.run"}} abc'
        for works in (True, False):
            bench.write(asked, "")
            self.docker(f"""
said = open({asked!r}).read()
with open({asked!r}, "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "ps" and not ({works} and "rm" in said):
    print("abc")
if sys.argv[1] == "container":
    print("abcdef", {bench.RUN!r})
sys.exit(sys.argv[1] == "rm" and not {works})
""")
            self.assertEqual(bench.leave_nothing(), works)
            self.assertEqual(bench.text_of(asked).splitlines()[:4], [mine, look, "rm -f -v abcdef", mine])
            self.assertEqual("LEFT BEHIND: abc" in self.said.getvalue(), not works)
        self.docker("sys.exit('no such service')")  # so nobody knows
        self.assertFalse(bench.leave_nothing())
        self.assertIn("LEFT BEHIND: Docker couldn't say which containers are ours: no such service", self.said.getvalue())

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

    def test_being_told_to_stop_while_python_closes_down(self):
        # Python has put back its own way of taking signals by the time that it lets go of `late`. This run ends at once, because the tests have no Docker
        program = """if True:
            import os, signal, sys
            import bench

            class Late:
                def __del__(self, kill=os.kill, me=os.getpid(), number=signal.SIGTERM):
                    print("told", flush=True)
                    kill(me, number)

            late = Late()
            bench.containers = lambda name="": []
            bench.main(["HEAD", "--out", sys.argv[1]])
            """
        got = subprocess.run([sys.executable, "-c", program, os.path.join(self.dir, "out")], cwd=bench.HERE, capture_output=True, text=True, timeout=20)
        self.assertEqual((got.stdout.split("\n")[-2:], got.returncode), (["told", ""], 1), got.stderr)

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
        self.assertEqual(bench.flushes_in("7 fdatasync(5 <unfinished ...>\n8 fsync(3)       = 0\n7 <... fdatasync resumed>) = 0\n9 fsync(3 <unfinished ...>\n9 <... fsync resumed>) = 0\n9 write(1) = 0\n"), 3)
        self.assertEqual(bench.flushes_in("7 fdatasync(5 <unfinished ...>\n8 fsync(3) = -1 EIO (Input/output error)\n7 <... fdatasync resumed>) = ?\n"), 0)
        with bench.only_us("test 1"), bench.only_us("test 2"):
            self.assertIn("another run is using its port", self.fails("never started", bench.only_us("test 1").__enter__))
        with bench.only_us("test 1"):
            pass
        was = {}
        for name, text in (("a", "1"), ("a", "2"), ("b", "2")):
            bench.write(os.path.join(self.dir, name), text)
            was[bench.folder_id(self.dir)] = bench.folder_id(self.dir, lambda n: n == "a")
        self.assertEqual((len(was), len(set(was.values()))), (3, 2))

    def test_room_that_is_only_set_aside_is_not_counted(self):
        path = os.path.join(self.dir, "log")
        bench.write(path, "x" * 5000)
        subprocess.run(["fallocate", "--keep-size", "--length", "1M", path], check=True)
        self.assertGreaterEqual(os.lstat(path).st_blocks * 512, 1 << 20)  # it has the room, or this shows nothing
        self.assertEqual((bench.folder_size(path), bench.folder_size(self.dir)), (8192, 8192))
        with open(os.path.join(self.dir, "holes"), "wb") as f:
            f.truncate(1 << 20)  # and a file can also have less than its length
        self.assertEqual(bench.folder_size(self.dir), 8192)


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
        self.assertEqual(void(repeats=[{"requests": 999, "per_second": 9}], errors=1), "")
        self.assertEqual("2 requests failed, and 0 while it warmed up, which is more than one in a thousand", void(repeats=[{"requests": 999, "per_second": 9}], errors=2, timeouts=1))
        self.assertIn("2 requests failed", void(repeats=[{"requests": 999, "per_second": 9}], timeouts=2))
        self.assertEqual(void(repeats=[{"requests": 999, "per_second": 9}], thrown_away=[{"requests": 999, "per_second": 9}], errors=2), "")  # it's a share of all
        warm = {"requests": 1999, "errors": 0, "timeouts": 0, "wrong": 0}
        self.assertEqual(void(warming=warm | {"errors": 1}), "")
        self.assertEqual("0 requests failed, and 3 while it warmed up, which is more than one in a thousand", void(warming=warm | {"errors": 3}))
        self.assertEqual("1 wrong answers while it warmed up", void(warming=warm | {"wrong": 1}))
        self.assertEqual(void(GOOD | {"off_by": {"stock of 7": 1}}), "1 products have the wrong stock, such as number 7")
        self.assertEqual(void(GOOD | {"off_by": {"line_marks": 12345, "stock": 1}}), "some new order line isn't what was ordered; counts are off by {'stock': 1}")
        self.assertIn("counts are off by {'orders': -1}", void(GOOD | {"off_by": {"orders": -1}}))
        self.assertIn("2 rows were wrong", void(GOOD | {"wrong_rows": 2}))
        self.assertIn("what became of 9 writes", void(GOOD | {"unknown": 9}))
        self.assertIn("nothing was answered in 1 repeats", void(repeats=[{"requests": 0, "per_second": 0}, {"requests": 5, "per_second": 9}]))
        self.assertIn("nothing was answered in 1 repeats", void(thrown_away=[{"requests": 0, "per_second": 0}]))
        self.assertIn("ran out of orders to delete before one whole repeat", void(repeats=[], stopped_early=True))

    def test_what_a_reader_has_to_know(self):
        notes = lambda speeds=(100, 101), **changes: "; ".join(measurement(speeds, **changes)["notes"])
        busy = lambda **more: [{"requests": 5, "seconds": 10, "per_second": 100, "client_cores": 1.0} | more]
        self.assertEqual(notes(), "")
        self.assertEqual(notes(errors=3, timeouts=2), "3 requests failed, and 2 of them had no answer in time")
        self.assertEqual(notes(warming={"requests": 9999, "errors": 1, "timeouts": 2, "wrong": 0}), "2 requests failed while it warmed up")
        self.assertIn("unsteady (50% spread)", notes([50, 100, 100]))
        self.assertIn("the client's cores were full", notes(repeats=busy(client_cores=3.3)))
        self.assertIn("the client's cores were full", notes(repeats=busy(client_cores_busy=3.3)))  # somebody else's work on its cores
        self.assertNotIn("the client's cores were full", notes(repeats=busy(client_cores=3.3, client_cores_busy=3.3), database="sqlite"))
        self.assertEqual("other programs took up to 0.5 of the timing cores", notes(repeats=busy(other_cores=0.5, stolen_cores=0.04)))
        self.assertEqual("the computer that this virtual machine runs on took up to 0.8 of the timing cores", notes(repeats=busy(other_cores=0.04, stolen_cores=0.8)))
        self.assertEqual("other programs took up to 0.3 and the computer that this virtual machine runs on took up to 0.2 of the timing cores",
                         notes(repeats=busy(other_cores=0.3, stolen_cores=0.2)))  # neither is much alone
        self.assertEqual("", notes(repeats=busy(other_cores=0.3) + busy(stolen_cores=0.3)))  # never more than 0.3 at once
        self.assertIn("the machine froze for 0.5 s", notes(repeats=busy(frozen_seconds=0.5)))
        self.assertIn("2 frozen repeats were done again. Counting those too, the median is 60", notes([100, 102], thrown_away=[{"requests": 5, "per_second": 20}] * 2))
        self.assertEqual("2 frozen repeats were done again", notes([100, 102], thrown_away=[{"requests": 5, "per_second": 97}] * 2))
        self.assertIn("ran out of orders to delete after 2 whole repeats", notes(stopped_early=True))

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

    def test_only_a_change_that_is_big_enough_gets_a_word(self):
        m = lambda speed, **k: measurement([speed], **k)
        for old, new, write, want in ((100, 119, False, ("+19%", "")), (100, 121, False, ("+21%", "faster")), (100, 82, False, ("-18%", "SLOWER")), (100, 84, False, ("-16%", "")),
                                      (100, 149, True, ("+49%", "")), (100, 151, True, ("+51%", "faster")), (100, 60, True, ("-40%", "SLOWER")), (100, 70, True, ("-30%", ""))):
            self.assertEqual(bench.change(m(old), m(new), write), want)
        failed = {"requests": 9999, "errors": 1, "timeouts": 0, "wrong": 0}
        for old, new in ((None, m(1)), (m(1), None), (m(1, void=["x"]), m(1)), (m(1), m(1, void=["x"])), (m(0), m(1)), (m(1, errors=1), m(9)), (m(1), m(9, errors=1)), (m(1), m(9, timeouts=1)),
                         (m(1, warming=failed), m(9)), (m(1), m(9, warming=failed))):
            self.assertEqual(bench.change(old, new, False), ("–", ""))

    def test_waits(self):
        stops = [{"seconds": 2.0}, {"seconds": 1.5}]
        self.assertEqual(bench.writing(measurement([1, 1], slowest_us=2e6, stops=stops, orders=1234567)), ("1,234,567", "2.00 s", "3.5 s in 2, of 20 s"))
        self.assertEqual(bench.writing(measurement([1], slowest_us=2e6, stops=stops, clients=1, p50_us=1e6)), ("nobody counted", "2.00 s", "none in 10 s"))
        self.assertEqual(bench.writing(measurement([1], slowest_us=2e6, stops=None, orders=0)), ("0", "2.00 s", "nobody counted"))
        self.assertEqual(bench.writing(measurement([1], void=["x"], stops=stops, orders=5)), ("–", "–", "–"))
        self.assertEqual(bench.writing(None), ("–", "–", "–"))
        self.assertEqual([bench.duration(us) for us in (4321, 45678, 999_000, 1_234_000)], ["4.3 ms", "46 ms", "999 ms", "1.23 s"])


def a_run(speed=100, dbs=("hemolith", "postgres"), counts=(1, 8), **changes):
    """A run that went well."""
    run = {"started": "2026-12-31T00:00:00+00:00", "finished": "2026-12-31T01:00:00+00:00", "size": "small", "preset": "again", "limit": 10, "clients": list(counts), "options": [], "server_cores": "4-7",
           "client_cores": "8-15", "machine": {"processor": "P", "cores": 56, "memory_gb": 101, "kernel": "6", "file_system": "xfs"}, "failed": [], "writes": WRITES, "client": "c", "data": "d", "questions": "q",
           "program": {"id": "i", "commit": "0123456789abcdef"},
           "databases": {db: {"label": db.title(), "image": "i", "settings_files": "s", "notes": [], "cannot": {}, "embedded": False, "asked": f"{db} is asked nicely", "isolation": "some", "load": {"seconds": 9, "files": 5e6, "stops": []},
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
        self.assertIn("before its timings: every answer it gave was right, 6 orders that must be refused were, and Linux saw 600 flushes for 599 commits", text)
        self.assertNotIn("isn't a comparison", text)
        self.assertIn("\n- Hemolith: hemolith is asked nicely. Isolation: some.\n- Postgres: postgres is asked nicely. Isolation: some.\n", text)
        for words in ("at least 1.2 times the other for reads, or 1.5 times for writes. That's a rule of thumb", "They don't show which flush belongs to which commit", "with the client's own work in them"):
            self.assertIn(words, text)
        self.assertNotIn("What isn't checked", text)
        self.assertNotIn("Thrown away", text)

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
        self.assertLess(text.index("This isn't a comparison of databases"), text.index("**Before:**"))
        self.assertIn("for a read, -17% is enough", text)
        self.assertNotIn("Careful", text)
        self.assertNotIn("Not compared", text)
        self.assertNotIn("chance", text)

    def test_sizes_and_starts_that_were_counted_in_another_way_are_not_shown(self):
        now, before = a_run(), a_run()
        now["databases"]["hemolith"]["load"] = {"seconds": 111, "files": 1_597_554_688, "stops": [{}], "up_after": 0.6}
        before["databases"]["hemolith"]["load"] = {"seconds": 122, "bytes": 1_716_596_736, "stops": [], "start_seconds": 2.1}
        text, _ = bench.page(now, before)
        self.assertEqual(rows_of(text, "hemolith now"), [["hemolith now", "111", "1598", "1", "0.6"]])
        self.assertEqual(rows_of(text, "hemolith before"), [["hemolith before", "122", "counted in another way", "0", "counted in another way"]])
        self.assertEqual(rows_of(text, "postgres now"), [["postgres now", "9", "5", "0", "–"]])  # nobody timed how it starts

    def test_after_a_failed_request_there_is_no_verdict(self):
        for which in ("now", "before"):
            runs = {"now": a_run(150), "before": a_run(100)}
            for r in runs.values():
                for m in r["results"]:
                    m["repeats"][0]["requests"] = 5000
            m = next(m for m in runs[which]["results"] if m["workload"] == "order_by_id" and m["clients"] == 8)
            m |= {"errors": 1, "notes": ["1 requests failed"]}
            text, good = bench.page(runs["now"], runs["before"])
            self.assertTrue(good)
            self.assertEqual(rows_of(text, "order_by_id, 8")[0][1:5], ["100", "150~", "–", ""] if which == "now" else ["100~", "150", "–", ""])
            self.assertIn("Of 3 speeds, 1 are faster", text)
            self.assertIn("**Not compared, because requests failed before or now:** hemolith order_by_id with 8 clients.\n", text)

    def test_what_the_timing_could_not_show_is_said(self):
        run = a_run()
        run["wanted"]["postgres"].append("shortest_route")
        run["results"] += [measurement([5], workload="shortest_route", clients=n) for n in run["clients"]]
        run["results"][0]["thrown_away"] = [{"requests": 5, "per_second": 1}] * 2
        run["results"][1] |= {"thrown_away": [{"requests": 5, "per_second": 1}], "void": ["x"]}
        next(m for m in run["results"] if m["workload"] == "insert_order")["orders"] = 500123
        text, _ = bench.page(run)
        self.assertIn("**What isn't checked while timing:** for `shortest_route`, only the length of each route and both its ends", text)
        self.assertIn("**Thrown away and done again, because the whole machine stood still:** 3 of the repeats of hemolith.\n", text)
        self.assertEqual(rows_of(text, "hemolith insert_order, 1"), [["hemolith insert_order, 1", "500,123", "9.0 ms", "none in 10 s"]])
        before = a_run()
        self.assertEqual(rows_of(bench.page(run | {"wanted": before["wanted"]}, before)[0], "hemolith insert_order, 1"),
                         [["hemolith insert_order, 1", "nobody counted", "9.0 ms", "none in 10 s", "500,123", "9.0 ms", "none in 10 s"]])

    def test_how_many_orders_were_left_to_delete(self):
        run = a_run()
        for db in run["wanted"]:
            run["wanted"][db].append("mixed")
        self.assertNotIn("left to delete", bench.page(run)[0])
        run["results"] += [measurement([5], workload="mixed", database=db, clients=n, void=void, **left) for db, n, void, left in
                           (("hemolith", 1, [], {"to_delete": [41234, 50000]}), ("hemolith", 8, ["x"], {"to_delete": [0, 50000]}), ("postgres", 1, [], {}))]
        text, _ = bench.page(run)
        self.assertIn("**Orders left to delete when each timing ended.**", text)
        self.assertEqual([rows_of(text, f"mixed, {n}")[-1] for n in (1, 8)], [["mixed, 1", "41,234 of 50,000", "nobody counted"], ["mixed, 8", "0 of 50,000", "–"]])

    def test_a_second_way_to_ask_the_same_server(self):
        runs = [a_run(speed, ("hemolith", "hemolith-by-hand", "postgres")) for speed in (150, 100)]
        for run in runs:
            run["databases"]["hemolith-by-hand"] |= {"label": "By hand", "same_server_as": "hemolith"}
        for m in runs[0]["results"]:
            if m["database"] == "postgres":
                m["repeats"][0]["per_second"] = 100
        text, good = bench.page(*runs)
        self.assertTrue(good, text)
        self.assertEqual([r[1:] for r in rows_of(text, "order_by_id, 8")], [["100", "150", "+50%", "faster"] * 2 + ["100", "100", "+0%"]])
        self.assertIn("Of 8 speeds, 4 are faster", text)  # those of Hemolith, in both ways
        self.assertNotIn("Careful", text)  # so nothing here says that the machine has changed
        text, good = bench.page(runs[0])
        self.assertEqual(rows_of(text, "order_by_id, 8"), [["order_by_id, 8", "150", "1.50", "150", "1.50", "100", "1.50"]])
        self.assertIn("\n- By hand: hemolith-by-hand is asked nicely.", text)

    def test_the_server_is_known_through_either_way_to_ask_it(self):
        def run(*dbs, **server):
            r = a_run(100, dbs)
            for name in dbs:
                r["databases"][name] |= {"image": "i", "settings_files": "s"} | server | ({"same_server_as": "hemolith"} if name == "hemolith-by-hand" else {})
            return r

        both, one, other = ("hemolith", "hemolith-by-hand"), ("hemolith-by-hand",), ("hemolith",)
        for now, before in ((one, one), (one, both), (other, both), (one, other), (both, both)):
            self.assertNotIn("Careful: Hemolith's", bench.page(run(*now), run(*before))[0], (now, before))
            self.assertIn("**Careful: Hemolith's base image and settings or queries changed too,**", bench.page(run(*now), run(*before, image="old", settings_files="old"))[0], (now, before))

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
        text, good = bench.page(a_run(), a_run(failed=[failed]))
        self.assertTrue(good)
        self.assertNotIn("mixed", text)  # nobody asked for that
        run = a_run(failed=[failed | {"workloads": ["order_by_id", "mixed"]}])
        for text, good in (bench.page(run), bench.page(a_run(), run)):
            self.assertFalse(good)
            self.assertIn("postgres, time of order_by_id, mixed: it **stopped by itself**. exit code 1 / 'x' y\n", text)
        text, good = bench.page(a_run(failed=[failed | {"workloads": []}]))
        self.assertFalse(good)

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
        self.assertIn("**This run had log_mb=64.** What's said here about a setting is about the usual one", text)
        before = a_run()
        before["databases"]["hemolith"] |= {"image": "old", "settings_files": "old"}
        self.assertIn("**Careful: Hemolith's base image and settings or queries changed too,**", bench.page(a_run(), before)[0])
        text, _ = bench.page(a_run(100), a_run(200))
        self.assertIn("**Careful: the machine or the client isn't as it was.** The other databases haven't changed, and there was postgres order_by_id with 1 client -50%", text)

    def feeds(self, speed, *ways):
        """A run that also asked for friend_feed. Beside every figure of Hemolith's, also for other questions, its client says in which of these ways it asks for
        that, or nothing about it. There's one for each number of clients."""
        run = a_run(speed)
        for db in run["wanted"]:
            run["wanted"][db] = [*run["wanted"][db], "friend_feed"]
            run["results"] += [measurement([speed], database=db, workload="friend_feed", clients=n) for n in run["clients"]]
        for m in run["results"]:
            way = ways[run["clients"].index(m["clients"])]
            m["settings"] = {"saves writes": "always"} | ({"friend_feed": way} if way and m["database"] == "hemolith" else {})
        return run

    def test_a_question_that_was_asked_in_another_way_is_not_compared(self):
        old, one, other = (None, None), ("one request",) * 2, ("the client picks",) * 2
        for before, now, was, is_ in ((old, one, "nobody kept a note", "one request"), (one, old, "one request", "nobody kept a note"), (other, one, "the client picks", "one request")):
            text, good = bench.page(self.feeds(150, *now), self.feeds(100, *before))
            self.assertFalse(good)
            self.assertEqual(text.count(f"- hemolith: friend_feed can't be compared, because it was asked in another way. Before: {was}. Now: {is_}\n"), 1, text)
            self.assertEqual([r[1:5] for r in rows_of(text, "friend_feed")], [["100", "150", "–", ""]] * 2)
            self.assertIn("Of 4 speeds, 2 are faster", text)  # those of the other two questions
        text, good = bench.page(self.feeds(150, "one request", "the client picks"), self.feeds(100, *one))  # only one of its two figures
        self.assertFalse(good)
        self.assertEqual([r[3] for r in rows_of(text, "friend_feed")], ["+50%", "–"])

    def test_everything_that_was_asked_in_the_same_way_is_compared(self):
        for before, now in (((None, None), ("one request",) * 2), (("one request",) * 2,) * 2, ((None, None),) * 2):  # also when friend_feed isn't
            text, good = bench.page(self.feeds(150, *now), self.feeds(100, *before))
            self.assertEqual(good, before == now, text)
            for name in ("order_by_id", "insert_order", *(["friend_feed"] if good else [])):
                self.assertEqual([(r[3], r[7]) for r in rows_of(text, name)][:2], [("+50%", "+50%")] * 2, name)  # hemolith's and the other one's
            self.assertEqual([r[7] for r in rows_of(text, "friend_feed")], ["+50%"] * 2)  # the other one never had two ways
            self.assertEqual("can't be compared" in text, not good)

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
        self.patch(bench, "containers", lambda name="": [])
        self.patch(bench, "machine", lambda folder: a_run()["machine"])
        self.patch(bench.signal, "signal")
        self.patch(bench, "run", self.no_program)

    def no_program(self, command, *a, **k):
        self.did.append(command)
        if command[0].endswith("build.sh"):
            self.assertEqual(k["env"]["RUN"], bench.RUN)
        said = json.dumps(SPEC) if command[-1] == "spec" else "0123456789abcdef\n" if "rev-parse" in command else "image\n"
        if "-o" in command and "build" in command:
            bench.write(command[-1], "program")
        return subprocess.CompletedProcess(command, 0, said, "")

    def go(self, *options, before=None, steps=None, ends=SystemExit):  # `before` is a run, or whatever else is in that file
        """Do a whole run and return its exit code, its results.json and its page."""
        out = os.path.join(self.dir, f"run-{len(os.listdir(self.dir))}")
        if before is not None:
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
        with patch.multiple(bench.Bench, **stand_ins), self.assertRaises(ends) as e:
            bench.main(["HEAD", "--out", out, "--lock", "", *options])
        self.left = os.listdir(out) if os.path.exists(out) else None
        code = getattr(e.exception, "code", None)
        if not self.left:
            return code, None, None
        return code, bench.read_json(os.path.join(out, "results.json")), bench.text_of(os.path.join(out, "page.md"))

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

    def test_it_can_wait_for_a_quiet_machine_before_it_times(self):
        def sleep(seconds):
            self.did.append(("waits",))
            if len([d for d in self.did if d == ("waits",)]) == 3:
                bench.write(os.path.join(self.dir, "run-0", "go"), "")

        self.patch(bench.time, "sleep", sleep)
        code, run, text = self.go("--wait")
        self.assertEqual(code, 0, text)
        did = [d[0] for d in self.did if isinstance(d, tuple)]
        first = did.index("waits")
        self.assertEqual(did[first:first + 4], ["waits"] * 3 + ["time"])
        self.assertEqual({"load", "check", "count_flushes", "time"} & set(did[:first]), {"load", "check", "count_flushes"})
        self.assertEqual(set(did[first + 3:]), {"time"})
        self.assertIn("READY TO TIME. Failed steps so far: 0.", self.said.getvalue())

        def broken(*_):
            raise bench.Trouble("failed", "it's broken")

        self.did.clear()
        self.assertEqual(self.go("--wait", steps={"load": broken})[0], 1)  # there's nothing to time, so there's nothing to wait for
        self.assertNotIn(("waits",), self.did)

    def test_a_second_way_to_ask_is_only_timed_if_somebody_wants_it(self):
        by_hand = {"name": "hemolith-by-hand", "label": "By hand", "image": "i", "is_database": True, "cannot": {"filtered_route": "it can't"}, "program": "p", "same_server_as": "hemolith"}
        self.patch(sys.modules[__name__], "SPEC", SPEC | {"databases": [SPEC["databases"][0], by_hand, *SPEC["databases"][1:]]})
        code, run, _ = self.go()
        self.assertEqual((code, list(run["databases"])), (0, ["hemolith", "postgres"]))
        for chosen in ("hemolith,hemolith-by-hand,postgres", "hemolith-by-hand"):
            self.did.clear()
            code, run, text = self.go("--db", chosen)
            self.assertEqual((code, list(run["databases"])), (0, chosen.split(",")), text)
            self.assertEqual(sorted(w for ws in self.timed("hemolith-by-hand") for w in ws), sorted(w for w in WORKLOADS if w != "filtered_route"))
            self.assertEqual(run["program"]["commit"], "0123456789abcdef")  # its server is Hemolith's, so that has to be built
            mine = run["databases"]["hemolith-by-hand"]
            self.assertEqual((mine["same_server_as"], mine["settings_files"]), ("hemolith", bench.folder_id(os.path.join(bench.HERE, "settings", "hemolith"))))
        # Beside an earlier run, it's no other database that only does a few things and has to be as it was.
        before = self.whole(databases=self.theirs() | {"hemolith-by-hand": self.theirs()["hemolith"] | {"image": "x", "settings_files": "x", "same_server_as": "hemolith"}})
        before["results"] += [m | {"database": "hemolith-by-hand"} for m in before["results"] if m["database"] == "hemolith"]
        self.did.clear()
        code, run, text = self.go("--clients", "1,8", "--db", "hemolith,hemolith-by-hand", "--opt", "log_mb=64", before=before)
        self.assertEqual((code, len([w for ws in self.timed("hemolith-by-hand") for w in ws])), (0, 13), text)
        self.assertIn("options, which may change the other databases too", self.go("--db", "hemolith-by-hand,postgres", "--opt", "log_mb=64", before=before)[0])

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
        code, run, text = self.go("--clients", "1,8", before=self.whole())
        self.assertEqual((code, sorted(w for ws in self.timed("postgres") for w in ws)), (0, sorted(bench.A_FEW)), text)
        self.assertEqual(len([w for ws in self.timed("hemolith") for w in ws]), 13)
        self.did.clear()  # but they do whatever is asked for by name
        code, run, text = self.go("--clients", "1,8", "--db", "postgres", "--workloads", "mixed,shortest_route", before=self.whole())
        self.assertEqual((code, sorted(w for ws in self.timed("postgres") for w in ws)), (0, ["mixed", "shortest_route"]), text)
        self.assertIn("Hemolith can't do any of that", self.go("--workloads", "filtered_route")[0])

    def theirs(self, **postgres):
        ids = {db: {"label": db, "image": image, "settings_files": bench.folder_id(os.path.join(bench.HERE, "settings", db)), "check": {"refused": 6}, "flushes": {"flushes": 9}}
               for db, image in (("hemolith", "i"), ("postgres", "j"))}
        ids["postgres"] |= postgres
        return ids

    def whole(self, **changes):
        """An earlier run of everything, on the cores that a run usually has."""
        return a_run() | {"wanted": {}, "results": [measurement([100], database=db, workload=w, clients=n, balance=None) for db in ("hemolith", "postgres") for w in WORKLOADS for n in (1, 8)],
                          "server_cores": "48-51", "client_cores": "40-47", "databases": self.theirs()} | changes

    def test_an_earlier_run_is_judged_again(self):
        results = self.whole()["results"]
        lost = next(m for m in results if (m["database"], m["workload"], m["clients"]) == ("hemolith", "mixed", 8))
        lost |= {"wrong": 12, "void": []}
        code, _, text = self.go("--clients", "1,8", before=self.whole(results=results))
        self.assertEqual(code, 1)
        self.assertIn("before: hemolith, mixed with 8 clients: void, 12 wrong answers", text)
        self.did.clear()
        proof = self.theirs()
        del proof["postgres"]["check"]
        for what in ({}, [], self.whole(databases=self.theirs(flushes=None)), self.whole(databases=proof)):
            self.assertIn("doesn't have the results of a whole run", self.go(before=what)[0])
        self.assertIn("doesn't have the results of a whole run", self.go("--before", "")[0])
        self.assertEqual(self.did, [])

    def test_nothing_is_timed_if_nothing_could_be_compared(self):
        good = self.whole()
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
        self.assertIn("options, which may change the other databases too", self.go("--opt", "log_mb=64", before=good)[0])
        self.assertIn("options, which may change the other databases too", self.go(before=good | {"options": ["isolation=serializable"]})[0])
        self.assertEqual([d for d in self.did if d[0] == "load"], [])
        self.assertEqual(self.go("--clients", "1,8", "--opt", "log_mb=64", before=good | {"options": ["log_mb=64"]})[0], 0)
        self.did.clear()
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

    def test_being_told_to_stop_while_the_results_are_saved(self):
        # Then both files are written first, so they always say the same
        real = bench.write

        def write(path, text):
            if path.endswith("page.md") and "This run isn't finished" not in text:
                bench.told_to_stop(15, None)
            real(path, text)

        self.patch(bench, "write", write)
        code, run, text = self.go()
        self.assertEqual((code, sorted(self.left), "isn't finished" in text, run["finished"] is None), (0, ["page.md", "results.json"], False, False))

    def test_a_disk_that_fills_up_at_the_end_leaves_no_finished_figures(self):
        real = bench.write

        def write(path, text):
            if path.endswith("page.md") and "This run isn't finished" not in text:
                raise OSError("disk full")
            real(path, text)

        self.patch(bench, "write", write)
        self.assertIsNone(self.go(ends=OSError)[1]["finished"])

    def test_a_container_that_stays_ends_as_a_failure(self):
        self.patch(bench, "containers", lambda name="": ["abc"])
        self.patch(bench, "remove", lambda ids: None)
        self.patch(bench.time, "sleep")
        self.assertEqual(self.go()[0], 1)
        self.assertIn("LEFT BEHIND: abc", self.said.getvalue())

    def test_the_tools_are_copied_before_anything_uses_them(self):
        self.go("--db", "postgres")
        self.assertEqual([w for c in self.did for w in c if bench.HERE in str(w)], [])
        b = bench.Bench(bench.options().parse_args(["HEAD", "--out", self.dir]))
        self.assertNotIn(bench.HERE, " ".join([*b.docker(SPEC["databases"][1], "n", "d", "0"), *b.client(SPEC["databases"][1], "time", data=self.dir)]))

    def test_what_nobody_knows_is_refused(self):
        self.assertIn("nobody knows mongo. There are hemolith, postgres, order_by_id", self.go("--db", "mongo")[0])
        self.assertIn("nobody knows sums", self.go("--workloads", "sums")[0])
        self.assertIn("nobody knows noop", self.go("--db", "noop")[0])
        with self.assertRaisesRegex(SystemExit, "is there already"):
            bench.main(["HEAD", "--out", self.dir])
        self.assertTrue(os.path.exists(self.dir))

    def test_what_a_database_and_the_client_are_known_by(self):
        # SQLite has no image of its own. It's built into the client, from the tools image
        here = os.path.join(self.dir, "here")
        os.makedirs(here + "/driver")
        self.patch(bench, "HERE", here)
        spec = SPEC | {"databases": [*SPEC["databases"], {"name": "sqlite", "label": "SQLite", "image": "", "is_database": True, "embedded": True}]}
        self.patch(sys.modules[__name__], "SPEC", spec)
        ids = []
        for name in (None, "Dockerfile", "go.sum", "main.go", "main_test.go"):
            if name:
                bench.write(os.path.join(here, "driver", name), "x")
            run = self.go("--db", "postgres,sqlite")[1]
            ids.append(run["client"])
        self.assertEqual((len(set(ids)), ids[-1]), (4, ids[-2]))  # the tests don't change what it does
        self.assertEqual([run["databases"][db]["image"] for db in ("postgres", "sqlite")], ["j", "image"])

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


class AStep(Quiet):
    """One step of a run, with stand-ins for what's around it."""

    def setUp(self):
        super().setUp()
        self.b = b = bench.Bench(bench.options().parse_args(["HEAD", "--out", self.dir, "--size", "tiny"]) if self.patch(bench, "machine", lambda folder: {}) else None)
        os.makedirs(b.pool)
        b.spec, self.db = SPEC, SPEC["databases"][0]
        b.run["wanted"], b.run["databases"] = {"hemolith": ["order_by_id", "friend_feed", "mixed"]}, {"hemolith": {}}
        nothing = lambda *a, **k: contextlib.nullcontext(self.dir + "/copy")
        os.makedirs(self.dir + "/copy")
        b.copy = b.server = nothing


class Steps(AStep):
    """The steps that only ask the client something."""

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

    def test_the_same_server_is_loaded_once_for_both_ways_to_ask_it(self):
        self.db = self.db | {"start_clears_log": True}
        by_hand, asked = self.db | {"name": "hemolith-by-hand", "same_server_as": "hemolith"}, []
        bench.write(os.path.join(self.b.pool, "totals.json"), '{"orders": 5}')
        self.b.run["databases"]["hemolith-by-hand"] = {}
        self.b.ask = lambda db, command, *a, **k: asked.append((db["name"], command)) or ({"orders": 5} if command == "totals" else {})
        ups = iter([9.0, 0.61])  # the first start clears the log, so only the second one counts
        self.b.server = lambda *a, **k: contextlib.nullcontext(types.SimpleNamespace(up_for=lambda: next(ups)))
        self.assertEqual(self.b.loaded(by_hand), self.b.loaded(self.db))
        self.b.load(self.db)
        self.b.load(by_hand)
        self.assertEqual(asked, [("hemolith", "load"), ("hemolith", "totals")])
        self.assertEqual([bool(d.get("load")) for d in self.b.run["databases"].values()], [True, False])
        self.assertEqual({k: self.b.run["databases"]["hemolith"]["load"].get(k) for k in ("up_after", "files")}, {"up_after": 0.6, "files": 0})  # these folders are empty
        self.b.size = "small"  # and if it comes first, or alone, it loads them itself
        os.makedirs(self.b.pool)
        bench.write(os.path.join(self.b.pool, "totals.json"), '{"orders": 6}')
        self.fails("has the wrong rows", self.b.load, by_hand)
        self.assertEqual(asked[2:], [("hemolith-by-hand", "load"), ("hemolith-by-hand", "totals")])
        self.assertIn("asks the same server as hemolith, and that one couldn't be loaded", self.fails("never started", self.b.load, self.db))
        self.assertEqual(len(asked), 4)

    def test_the_balance_after_writing(self):
        ledger = os.path.join(self.dir, "ledger.json")
        bench.write(ledger, '{"unknown": 2}')
        self.patch(bench, "capture", lambda command, **k: json.dumps({"orders": 5, "asked": "--changes" in command, "line_marks": 8}))
        said = {"totals": {"orders": 4, "asked": False}, "changes": {"orders": 5, "asked": True}, "readback": {"wrong": 1, "checked": 7}, "rows": {"line_marks": 8}}
        self.b.ask = lambda db, command, *a, **k: said[command]
        self.assertEqual(self.b.balance(self.db, "", ledger), {"off_by": {"orders": -1}, "wrong_rows": 1, "read_back": 7, "unknown": 2})
        self.b.args.size = "large"
        self.assertEqual(self.b.balance(self.db, "", ledger)["off_by"], {})
        said["rows"]["line_marks"] = 9
        self.assertEqual(self.b.balance(self.db, "", ledger)["off_by"], {"line_marks": 1})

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
        for db in (self.db, self.db | {"name": "hemolith-by-hand", "same_server_as": "hemolith"}):
            with bench.only_us(f"hemolith {self.b.args.port_shift}"), self.assertRaises(bench.Trouble) as e, bench.Bench.server(self.b, db, self.dir, "0"):
                pass
            self.assertIn("another run is using its port", e.exception.why)
        self.assertEqual([c for c in started if c[0] == "docker"], [])

    def test_a_copy_has_logs_of_its_own_and_goes_away(self):
        bench.MINE[self.b.work] = os.open(self.b.work, os.O_DIRECTORY)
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


# Says these lines, and waits for an answer at every "wait"
CLIENT = """import json, sys
for line in json.loads(sys.argv[1]):
    sys.stdin.readline() if line == "wait" else print(line, flush=True)
sys.stdin.read()
sys.exit(int(sys.argv[2]))
"""


class Conversations(AStep):
    """The steps in which the client waits for us while the server does its work."""

    def setUp(self):
        super().setUp()
        self.patch(bench, "move_process")
        for name, text in (("memory.max", str(bench.MEMORY)), ("memory.swap.max", "0"), ("memory.peak", "77"), ("cgroup.procs", "1")):
            bench.write(os.path.join(self.dir, name), text)
        self.moves, self.gone = [], None
        server = argparse.Namespace(name="s", group=lambda: self.dir, move=self.moves.append, ended=lambda: self.gone)
        self.b.server = lambda *a, **k: contextlib.nullcontext(server)
        self.b.ask = lambda *a, **k: {}
        self.b.args.lock, self.b.args.clients = "", [8]

    def client(self, *said, code=0, found=()):
        def command(db, what, *a, **k):
            if "-out" in a:
                bench.write(os.path.join(a[a.index("-out") + 1], "measurements.json"), json.dumps(found))
            return [sys.executable, "-c", CLIENT, json.dumps(said), str(code)]

        self.b.client = command

    def test_counting_flushes(self):
        real = bench.begin
        self.patch(bench, "wait_for_trace")
        self.patch(bench, "run")
        for flush, code, kind in (("fsync(3) = 0", 0, None), ("fsync(3) = -1 EIO (Input/output error)", 0, "didn't flush every commit"), ("fsync(3) = 0", 1, "failed")):
            def begin(command, flush=flush, **k):
                if command[0] == "docker":
                    self.assertIn(f"baselines.run={bench.RUN}", command)
                    bench.write(os.path.join(self.b.work, "flushes.txt"), f"7 {flush}\n" * 5)
                    return real(["true"], **k)
                return real(command, **k)

            self.patch(bench, "begin", begin)
            self.client("BEGIN", "wait", '{"insert_order": 3, "place_order": 2}', "END", code=code)
            self.b.may_time = {"hemolith": ["order_by_id"]}
            if kind:
                self.fails(kind, self.b.count_flushes, self.db)
            else:
                self.b.count_flushes(self.db)
                self.assertEqual(self.b.run["databases"]["hemolith"]["flushes"], {"commits": 5, "flushes": 5})
            self.assertEqual(self.b.may_time["hemolith"], ["order_by_id"] if kind else ["order_by_id", "mixed"])

    def test_timing(self):
        good, wrong = measurement([100], database="hemolith"), measurement([100], database="hemolith", wrong=3)
        for workload, found, balance, void in (("order_by_id", good, None, []), ("order_by_id", wrong, None, ["3 wrong answers"]),
                                               ("mixed", good, GOOD, []), ("mixed", good, GOOD | {"unknown": 2}, ["nobody knows what became of 2 writes"])):
            self.client("READY", "wait", "RESULT", "DONE", found=[found | {"workload": workload}])
            self.b.balance, self.b.run["results"] = lambda *a, balance=balance: balance, []
            self.moves.clear()
            self.b.time(self.db, [workload])
            [m] = self.b.run["results"]
            self.assertEqual((m["void"], m["balance"], m["memory"], self.moves), (void, balance, 77, ["48-51", "24-27"]))

    def test_a_timing_that_goes_wrong_leaves_no_figure(self):
        good = [measurement([100], database="hemolith")]
        said = ["READY", "wait", "DONE"]
        for kind, how in (("failed", {"code": 1}), ("stopped answering", {"code": bench.HUNG, "said": said[:2]}), ("stopped by itself", {"gone": bench.Trouble("stopped by itself")}),
                          ("had another memory cap", {"cap": "max"})):
            self.gone = how.get("gone")
            bench.write(os.path.join(self.dir, "memory.max"), how.get("cap", str(bench.MEMORY)))
            self.client(*how.get("said", said), code=how.get("code", 0), found=good)
            if how.get("said"):  # it doesn't wait for more from us
                self.b.client = lambda *a, **k: ["sh", "-c", "echo READY; read go; exit 3"]
            self.fails(kind, self.b.time, self.db, ["order_by_id"])
            self.assertEqual(self.b.run["results"], [])


class Planted(Quiet):
    """A planted mistake has only been noticed if nobody can use what it spoiled."""

    def test_judging(self):
        b = argparse.Namespace(run={"results": []})
        b.failed = lambda step, db, e, *a: b.run["failed"].append({"kind": e.kind, "why": e.why})

        def timing(db, figure, why):
            b.run["results"] += [figure] if figure else []
            if why:
                raise bench.Trouble("failed", why)

        def check(db, may, why):
            b.may_time[db["name"]] = may
            raise bench.Trouble("failed", why)

        b.time, b.check = timing, check
        figure = lambda void=(), notes=(): {"void": list(void), "notes": list(notes)}
        for right, step, words, note, *args in (
                (True, timing, ["12 wrong"], False, figure(["12 wrong"]), None), (False, timing, ["12 wrong"], False, figure([], ["12 wrong"]), None), (False, timing, ["12 wrong"], False, figure(), None),
                (True, timing, ["died"], False, None, "died"), (False, timing, ["died"], False, figure(), "died"), (False, timing, ["died"], False, None, "hung"),
                (True, timing, ["busy"], True, figure([], ["busy"]), None), (False, timing, ["busy"], True, figure(["busy"]), None), (False, timing, ["busy"], True, figure(["x"], ["busy"]), None),
                (False, timing, ["busy"], True, figure(), None), (False, timing, ["busy"], True, None, "busy"),
                (True, timing, [], False, figure(), None), (True, timing, [], False, figure([], ["a note"]), None), (False, timing, [], False, figure(["x"]), None), (False, timing, [], False, None, None),
                (True, check, ["12 wrong"], False, [], "12 wrong"), (False, check, ["12 wrong"], False, ["order_by_id"], "12 wrong")):
            k = trouble.Kinds(b, {"name": "x"})
            k.judge("a mistake", step, words, *args, only_a_note=note)
            self.assertEqual(not k.bad, right, (words, note, args))

    def test_whole_runs_are_only_stopped_with_hemolith(self):
        self.patch(trouble.signal, "signal")
        self.patch(bench, "TOLD", [])
        self.patch(bench, "leave_nothing", lambda: True)
        self.patch(trouble, "Bench").return_value.databases = [{"name": "postgres"}]
        kinds, stopped = self.patch(trouble, "Kinds"), self.patch(trouble, "stopped", return_value=[])
        kinds.return_value.bad = []
        for number, (options, looked, stops) in enumerate(((["--db", "postgres"], 1, 0), (["--db", "hemolith", "--only", "kinds"], 1, 0), (["--only", "stops"], 0, len(trouble.MOMENTS)), ([], 1, len(trouble.MOMENTS)))):
            kinds.reset_mock()
            stopped.reset_mock()
            with patch.object(sys, "argv", ["trouble.py", "HEAD", "--out", f"{self.dir}/{number}", *options]), self.assertRaises(SystemExit) as e:
                trouble.main()
            self.assertEqual((e.exception.code, kinds.return_value.everything.call_count, stopped.call_count), (0, looked, stops), options)

    def test_a_misspelt_choice_is_refused(self):
        for options in (["--only", "stop"], ["--only", "stops", "--db", "postgres"]):
            with patch.object(sys, "argv", ["trouble.py", "HEAD", "--out", self.dir + "/new", *options]), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
                trouble.main()
            self.assertEqual((e.exception.code, os.path.exists(self.dir + "/new")), (2, False))


if __name__ == "__main__":
    unittest.main()
