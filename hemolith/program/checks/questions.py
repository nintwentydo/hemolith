#!/usr/bin/env python3
"""Asks the real server every conformance question over HTTP, a few files of them at once, each with a server of its own.

    python3 hemolith/program/checks/questions.py [--program HEMOLITH] [--file WORDS] [--at-once 4]
"""

import argparse
import collections
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from real import WORKSPACE, build

sys.path.insert(0, str(WORKSPACE))
import conformance.run  # noqa: E402

HERE = Path(__file__).resolve().parent


class Pairs(conformance.run.Expected):
    """The server can't say which end of a two-way link was saved first, so here both orders are right."""

    def swapped(self, table, row):
        ends = self.schema.tables[table].ends if table in self.schema.tables else None
        return row | {ends.a: row[ends.b], ends.b: row[ends.a]} if ends and ends.both_ways else None

    def match(self, wanted, fresh, names, taken):
        if not taken:
            fresh = {table: [*rows, *filter(None, (self.swapped(table, row) for row in rows))] for table, rows in fresh.items()}
        return super().match(wanted, fresh, names, taken)

    def check(self, actual):
        def as_expected(table, row):
            other = self.swapped(table, row)
            return other if other and self.tables[table].get(row["id"]) == other else row
        super().check({table: [as_expected(table, row) for row in rows] if table in self.tables else rows for table, rows in actual.items()})


def ask_here(program, name):
    """One file, in this process."""
    conformance.run.Expected = Pairs
    target = shlex.join([sys.executable, str(HERE / "over_http.py"), "--program", program])
    return conformance.run.main(["--file", name, "--target", target, "--codes", str(WORKSPACE / "hemolith/conform/codes.json"), "--timeout", "120"])


def ask(program, folder, name):
    started = time.monotonic()
    ran = subprocess.run([sys.executable, __file__, "--program", program, "--here", name], capture_output=True, text=True, env={**os.environ, "CHECK_FOLDER": folder})
    return name, ran.stdout + ran.stderr, time.monotonic() - started


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--file", default="")
    options.add_argument("--at-once", type=int, default=4)
    options.add_argument("--here", help=argparse.SUPPRESS)
    given = options.parse_args()
    if given.here:
        return ask_here(given.program, given.here)
    program = Path(given.program or build()).resolve()
    files = sorted((f.stem for f in (WORKSPACE / "conformance/questions").glob("*.txt") if given.file in f.stem))
    # The longest first, so that nothing big is left for the end.
    files.sort(key=lambda f: -(WORKSPACE / f"conformance/questions/{f}.txt").stat().st_size)
    totals = collections.Counter()
    # The runner kills the adapter when an answer makes no sense, and then the adapter's server leaves its folder behind.
    with tempfile.TemporaryDirectory(prefix="hemolith-questions-", dir=os.environ.get("CHECK_FOLDER")) as folder, ThreadPoolExecutor(given.at_once) as pool:
        for job in as_completed([pool.submit(ask, str(program), folder, f) for f in files]):
            name, said, took = job.result()
            count = re.search(r"^(\d+) passed, (\d+) failed", said, re.M)
            totals += collections.Counter(passed=int(count[1]), failed=int(count[2])) if count else collections.Counter(broken=1)
            if not count or int(count[2]):
                print(said)
            print(f"{name}: {count[0] if count else 'it broke'}, in {took:.0f} s", flush=True)
    print(f"{totals['passed']} passed, {totals['failed']} failed" + (f", {totals['broken']} files broke" if totals["broken"] else ""))
    return 1 if totals["failed"] or totals["broken"] or not totals["passed"] else 0


if __name__ == "__main__":
    sys.exit(main())
