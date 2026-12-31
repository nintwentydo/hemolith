#!/usr/bin/env python3
"""Asks the real server random requests over HTTP, and compares its answers with the reference in Python. The cases come from
conformance/generate.py. Each seed has a server of its own.

    python3 hemolith/program/checks/random_cases.py [--program HEMOLITH] [--straight CONFORM] [--seed 1] [--seeds 4] [--count 250]

Every difference from the reference fails this, apart from NULL_NAME and DROPPED_ROUTE. The last line says how many there were of each. A request that
differs also goes to `hemolith.conform`, which is the same engine without a server or files, to say whose doing it is.
"""

import argparse
import collections
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from over_http import WithoutTextIndexes
from questions import OVER_HTTP
from real import WORKSPACE, build

sys.path.insert(0, str(WORKSPACE))
from conformance import generate  # noqa: E402
from conformance.reference import database, evaluate  # noqa: E402
from conformance.reference import text as t  # noqa: E402
from conformance.targets import Program  # noqa: E402

HERE = Path(__file__).resolve().parent

# The differences that are meant to be there. In the first, both refuse, and the server's code says more. The second is `cost-overflow` in
# conformance/readings.md: a program that never looks at a route that `where` drops can answer.
NULL_NAME = "null where a name should be"
DROPPED_ROUTE = "a route that `where` drops costs too much"
KNOWN_BECAUSE = "it's a known difference: "


class DropsFirst(evaluate.Evaluator):
    """The reference, except that a route may cost too much as long as `where` drops it."""

    def routes(self, source):
        exact, evaluate.exact = evaluate.exact, lambda value, type, at=None: value
        try:
            return super().routes(source)
        finally:
            evaluate.exact = exact

    def read(self, plan):
        if isinstance(plan.source, evaluate.Routes) and plan.source.cost:
            self.look_up_ones(*filter(None, [plan.where]))
            for route in self.routes(plan.source):
                if not plan.where or self.value(plan.where, evaluate.Frame({0: route})) is True:
                    evaluate.exact(sum(self.stored(link)[plan.source.cost] for link in route.values["edges"]), evaluate.INT, plan.source.at)
        return super().read(plan)


class Server(Program):
    """Making a database is slow on a busy disk, so a request that can only read leaves its database for the next one."""

    loaded, two_way, said = None, {}, None

    def ask(self, text, params):
        self.said = super().ask(text, params)
        return self.said

    def open(self, schema, rows):
        data = (schema, json.dumps(rows))
        if self.process and data == self.loaded:
            return None
        self.loaded = None
        refused = super().open(schema, rows)
        self.loaded = None if refused else data
        return refused

    def dump(self):
        self.left = in_order(super().dump(), self.two_way)
        return self.left


class OverHttp(generate.Checks):
    straight = None  # the command for the engine without a server

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.program:
            self.program = Server(self.against, self.program.timeout)
            self.without = Server(self.straight, self.program.timeout)

    def compare_program(self, case, asked):
        trees = [tree for tree in (*case.tables, *case.request) if isinstance(tree, t.Create)]
        self.program.two_way = {tree.table: (ends.a, ends.b) for tree in trees for ends in tree.ends if ends.both_ways}
        self.without.two_way = self.program.two_way
        asked.dump, self.program.said, self.program.left = in_order(asked.dump, self.program.two_way), None, None
        try:
            return super().compare_program(case, asked)
        except generate.Different as why:
            self.program.loaded = None
            if self.program.left is not None:
                code = (self.program.said.get("error") or {}).get("code")
                if (asked.code == "syntax" and code in ("reserved_word", "null_comparison") and re.search(r"\bnull\b", case.text)
                        and generate.saved(self.program.left, case.floats) == generate.saved(asked.dump, case.floats)):
                    return f"skipped because {KNOWN_BECAUSE}{NULL_NAME}"
                if asked.code == "number_overflow" and code is None and self.is_right_without_dropped_routes(case):
                    return f"skipped because {KNOWN_BECAUSE}{DROPPED_ROUTE}"
            same = self.is_the_same_without(case)
            raise generate.Different(f"{why} Without a server, the engine {'says the same' if same else 'says something else'}.") from None
        finally:
            if not all(isinstance(s, t.Select) for s in case.request):
                self.program.loaded = None

    def is_right_without_dropped_routes(self, case):
        """Whether the server gives exactly what the reference does once it leaves out the routes that `where` drops."""
        database.Evaluator = DropsFirst
        try:
            asked = self.ask(case)
        finally:
            database.Evaluator = evaluate.Evaluator
        asked.dump = in_order(asked.dump, self.program.two_way)
        try:
            return asked.code is None and super().compare_program(case, asked) == "agreed"
        except generate.Different:
            return False
        finally:
            self.program.loaded = None

    def is_the_same_without(self, case):
        """Whether the server's last answer, and what it left in the tables, are what the engine gives by itself."""
        self.without.loaded = None
        if self.program.left is None or self.without.open(case.schema, case.rows):
            return False
        said, left = self.without.ask(case.text, case.params), self.without.dump()
        codes = [(x.get("error") or {}).get("code") for x in (said, self.program.said)]
        same = codes[0] == codes[1] if any(codes) else said == self.program.said
        return same and generate.saved(left, case.floats) == generate.saved(self.program.left, case.floats)

    def close(self):
        super().close()
        self.without.close()


def in_order(dump, two_way):
    """The server can't say which end of a two-way link was saved first, so both sides put the ends in the same order."""
    def one(row, ends):
        return row | dict(zip(ends, sorted((row[e] for e in ends), key=repr)))
    return {name: [one(row, two_way[name]) for row in rows] if name in two_way else rows for name, rows in dump.items()}


def ask_here(program, straight, seed, count):
    """One seed, in this process."""
    generate.Checks, generate.Maker, OverHttp.straight = OverHttp, WithoutTextIndexes, straight
    target = shlex.join([sys.executable, str(HERE / "over_http.py"), "--program", program])
    codes = json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text()) | OVER_HTTP
    with tempfile.NamedTemporaryFile("w", suffix=".json", dir=os.environ.get("CHECK_FOLDER")) as f:
        json.dump(codes, f)
        f.flush()
        return generate.main(["--against", target, "--seed", str(seed), "--count", str(count), "--codes", f.name, "--timeout", "120"])


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--straight")
    options.add_argument("--seed", type=int, default=1, help="the first seed")
    options.add_argument("--seeds", type=int, default=4, help="how many seeds, all at once")
    options.add_argument("--count", type=int, default=250, help="how many requests for each seed")
    options.add_argument("--here", action="store_true", help=argparse.SUPPRESS)
    given = options.parse_args()
    if given.here:
        return ask_here(given.program, given.straight, given.seed, given.count)
    program, straight = str(Path(given.program or build()).resolve()), str(Path(given.straight or build(entry="hemolith.conform.main")).resolve())
    asked, wrong, differ = 0, 0, collections.Counter()
    with tempfile.TemporaryDirectory(prefix="hemolith-random-", dir=os.environ.get("CHECK_FOLDER")) as folder, ThreadPoolExecutor(given.seeds) as pool:
        def ask(seed):
            return seed, subprocess.run([sys.executable, __file__, "--here", "--program", program, "--straight", straight, "--seed", str(seed), "--count", str(given.count)],
                                        capture_output=True, text=True, env={**os.environ, "CHECK_FOLDER": folder})
        for job in as_completed([pool.submit(ask, seed) for seed in range(given.seed, given.seed + given.seeds)]):
            seed, ran = job.result()
            print(f"--- seed {seed}\n{ran.stdout}{ran.stderr}", flush=True)
            count = re.search(r"^(\d+) requests, ", ran.stdout, re.M)
            asked += int(count[1]) if count else 0
            skipped = re.findall(r"^  (\d+) skipped because (.*)", ran.stdout, re.M)
            for n, why in skipped:
                differ[why.removeprefix(KNOWN_BECAUSE)] += int(n)
            for n, why in re.findall(r"^  (\d+) refused (?:for|with) (.*)", ran.stdout, re.M):
                differ[f"both refuse, for {why.removeprefix('for ')}"] += int(n)
            # Nothing else may be left out quietly.
            wrong += ran.returncode != 0 or any(not why.startswith(KNOWN_BECAUSE) for _, why in skipped)
            if ran.returncode:
                first = re.search(r"^# (.*)", ran.stdout, re.M)
                print(f"PROBLEM  seed {seed}: {first[1] if first else 'it broke'}", flush=True)
    print(f"{asked} requests from {given.seeds} seeds. {differ.total()} known differences from the reference: "
          f"{', '.join(f'{n} times {name}' for name, n in differ.items()) or 'none'}. "
          + (f"{wrong} seeds found others" if wrong else "No others"))
    return 1 if wrong or not asked else 0


if __name__ == "__main__":
    sys.exit(main())
