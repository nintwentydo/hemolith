#!/usr/bin/env python3
"""Asks the real server every conformance question over HTTP, a few files of them at once, each with a server of its own.

    python3 hemolith/program/checks/questions.py [--program HEMOLITH] [--file WORDS] [--at-once 4]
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
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from real import WORKSPACE, build

sys.path.insert(0, str(WORKSPACE))
import conformance.run  # noqa: E402

HERE = Path(__file__).resolve().parent

# Codes that only a request over HTTP can get, beside the ones in hemolith/conform/codes.json.
OVER_HTTP = {"overflow": "bad_value", "bad_utf8": "bad_value", "bad_text": "bad_value"}

# Questions that can't get the same answer over HTTP, and why. They still have to fail in just the way they're expected to. The rest of
# such a question isn't asked, and `params.py` asks the same things in the way that HTTP has for them.
DIFFERENT = {
    "A JSON number keeps its minus, however it's sent": (r'it has \{"id": "[0-9a-f-]{36}", "n": 1, "j": 0\.0, "f": 0\.0\}\.$', "It sends one -0.0 to a JSON field and a float. Over HTTP a plain -0.0 is an exact decimal, "
                                                         "which has no minus zero. An app that wants the minus sends {\"json\": -0.0}, and gets it back."),
    "A parameter with a table and an ID is only JSON in a JSON field": (r"refused with type_mismatch: Comment\.data is json, and '\$ref' is the ID of a Post", "It sets a JSON field and "
                                                                       "a reference from one parameter. Over HTTP an object with a table and an ID is always a row, and an app that "
                                                                       "means JSON says so with {\"json\": …}. So it needs two."),
}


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
    codes = json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text()) | OVER_HTTP
    with tempfile.NamedTemporaryFile("w", suffix=".json", dir=os.environ.get("CHECK_FOLDER")) as f:
        json.dump(codes, f)
        f.flush()
        return conformance.run.main(["--file", name, "--target", target, "--codes", f.name, "--timeout", "120"])


def marks(name, said):
    """How a file went, from what the runner said."""
    count = re.search(r"^(\d+) passed, (\d+) failed", said, re.M)
    if not count:
        return collections.Counter(broken=1)
    found = collections.Counter(passed=int(count[1]), failed=int(count[2]))
    for title, (how, why) in DIFFERENT.items():
        if f"=== {title}\n" not in (WORKSPACE / f"conformance/questions/{name}.txt").read_text():
            continue
        part = re.search(rf"^✗ {re.escape(title)}\n.*?(?=^✗ |^\d+ passed)", said, re.M | re.S)
        if part and re.search(how, part[0], re.M):
            found.update(failed=-1, different=1)
            print(f"  Different over HTTP, as expected: {title}\n    {why}")
        elif not part:
            found.update(failed=1)
            print(f"✗ {title}\n    This is meant to be different over HTTP, and it wasn't. Look again at DIFFERENT in questions.py.")
    return found


def doubtful(said):
    """The refusals that only passed because one of our codes means several of the questions' codes, from what the runner said."""
    listed = said.rpartition(" passed only because ")[2]
    return collections.Counter({(ours, theirs): int(n) for ours, theirs, n in re.findall(r"^  (\w+) as (\w+): (\d+)$", listed, re.M)})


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
    totals, unsure = collections.Counter(), collections.Counter()
    # The runner kills the adapter when an answer makes no sense, and then the adapter's server leaves its folder behind.
    with tempfile.TemporaryDirectory(prefix="hemolith-questions-", dir=os.environ.get("CHECK_FOLDER")) as folder, ThreadPoolExecutor(given.at_once) as pool:
        for job in as_completed([pool.submit(ask, str(program), folder, f) for f in files]):
            name, said, took = job.result()
            found = marks(name, said)
            totals.update(found)
            unsure.update(doubtful(said))
            if found["failed"] or found["broken"]:
                print(said)
            print(f"{name}: {found['passed']} passed, {found['failed']} failed{', and it broke' if found['broken'] else ''}, in {took:.0f} s", flush=True)
    if unsure:
        # It has to be said for the files that pass, because a translation that's too kind is a reason why one could.
        print(f"{unsure.total()} refusals passed only because hemolith/conform/codes.json gives their code several meanings:")
        print("\n".join(f"  {ours} as {theirs}: {n}" for (ours, theirs), n in unsure.most_common()))
    print(f"{totals['passed']} passed, {totals['failed']} failed" + (f", {totals['different']} can't be the same over HTTP" if totals["different"] else "") + (f", {totals['broken']} files broke" if totals["broken"] else ""))
    return 1 if totals["failed"] or totals["broken"] or not totals["passed"] else 0


if __name__ == "__main__":
    sys.exit(main())
