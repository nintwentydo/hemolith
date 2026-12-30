#!/usr/bin/env python3
"""Asks every question in conformance/ twice, straight from the reference and over HTTP, and compares the results.

    conformance_check.py [--conformance FOLDER]       with conformance_server.py, which has the reference behind it
    conformance_check.py --mistakes                   checks that a server with a mistake doesn't pass

The two have to match question by question. FOLDER holds conformance/, and it's the top of this repo unless you say.

Over HTTP, nobody can ask which end of a two-way link was saved as `a`. So those two are compared as a pair here.
`conformance/run.py --target` compares them in order, and fails a question where a new link has the bigger ID first.
"""

import argparse
import copy
import itertools
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def compare_pairs(run):
    """Makes run.py take the ends of a two-way link in either order."""
    plain = run.Expected

    class Expected(plain):
        def ends(self, table):
            found = self.schema.tables[table].ends if table in self.schema.tables else None
            return (found.a, found.b) if found and found.both_ways else None

        def turned(self, row, ends):
            return row | {ends[0]: row[ends[1]], ends[1]: row[ends[0]]}

        def follow(self, step, actual):
            """A new link can be either way round, so it tries both."""
            new = [(table, i) for table, rows in actual.items() if self.ends(table) for i, row in enumerate(rows) if row["id"] not in self.used[table]]
            before, first = {k: copy.deepcopy(v) for k, v in vars(self).items() if k != "data"}, None
            for turns in itertools.product((False, True), repeat=min(len(new), 6)):
                for (table, i), turn in zip(new, turns):
                    if turn:
                        actual[table][i] = self.turned(actual[table][i], self.ends(table))
                try:
                    return super().follow(step, actual)
                except run.Wrong as error:
                    first = first or error
                    vars(self).update(copy.deepcopy(before))
                    for (table, i), turn in zip(new, turns):
                        if turn:
                            actual[table][i] = self.turned(actual[table][i], self.ends(table))
            raise first

        def check(self, actual):
            for table, rows in actual.items():
                ends = self.ends(table)
                for i, row in enumerate(rows if ends else ()):
                    want = self.tables.get(table, {}).get(row["id"])
                    if want and (row[ends[0]], row[ends[1]]) == (want[ends[1]], want[ends[0]]):
                        rows[i] = self.turned(row, ends)
            super().check(actual)

    run.Expected = Expected
    return plain


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--conformance", metavar="FOLDER", default=os.environ.get("CONFORMANCE", str(HERE.parents[2])))
    parser.add_argument("--mistakes", action="store_true")
    options = parser.parse_args()
    folder = Path(options.conformance).resolve()
    if not (folder / "conformance" / "run.py").exists():
        raise SystemExit(f"There's no conformance/ in {folder}. Say where it is with --conformance.")
    os.environ["CONFORMANCE"] = str(folder)
    sys.path.insert(0, str(folder))
    from conformance import run
    from conformance_server import MISTAKES

    questions, problems = run.Reader(run.HERE).read_all()
    ours, wrong = run.Reader(HERE).read_all()
    questions, problems = questions + ours, problems + wrong
    if problems or not ours or len(questions) == len(ours):
        raise SystemExit(f"The questions can't be read: {problems[:3]}")

    def over_http(questions, mistake=""):
        with tempfile.TemporaryDirectory(prefix="hemolith-conformance-") as scratch:
            password = Path(scratch) / "password"
            password.touch(mode=0o600)
            password.write_text("a password: with a colon\n")
            server = subprocess.Popen([sys.executable, str(HERE / "conformance_server.py"), str(password), mistake], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                port = int(server.stdout.readline())
                command = f"{sys.executable} {HERE / 'conformance_target.py'} 127.0.0.1:{port} ann {password}"
                return run.ask_all(questions, run.Program(command, 30))
            finally:
                server.stdin.close()
                server.wait(60)

    def count(results):
        good = sum(outcome == "passed" for _, outcome, _ in results)
        return f"{good} passed, {len(results) - good} failed"

    if options.mistakes:
        compare_pairs(run)
        missed = 0
        for mistake in MISTAKES:
            # Few questions can notice some mistakes, so it goes on with others until one does.
            for start in range(12):
                results = over_http(questions[start::12], mistake)
                noticed = any(outcome != "passed" for _, outcome, _ in results)
                if noticed:
                    break
            missed += not noticed
            print(f"{'✓' if noticed else '✗'} a server that gets {mistake} wrong: {count(results)}", flush=True)
        return 1 if missed else 0

    print(f"{len(questions) - len(ours)} questions from conformance/ and {len(ours)} from here")
    started = time.monotonic()
    direct = run.ask_all(questions, run.Program(run.REFERENCE, 30))
    print(f"Straight from the reference: {count(direct)}", flush=True)
    in_order = over_http(questions)
    print(f"Over HTTP, as run.py --target compares: {count(in_order)}", flush=True)
    compare_pairs(run)
    http = over_http(questions)
    print(f"Over HTTP, with two-way links as pairs: {count(http)}")
    different = [(a, b) for a, b in itertools.zip_longest(direct, http) if a is None or b is None or a[:2] != b[:2]]
    for one, other in different[:10]:
        print(f"\n✗ The two don't match\n{(other or one)[2] or (one or other)[2]}")
    print(f"\n{len(different)} of {len(questions)} questions came out differently, in {time.monotonic() - started:.0f} s")
    return 1 if different else 0


if __name__ == "__main__":
    sys.exit(main())
