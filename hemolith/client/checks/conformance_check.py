#!/usr/bin/env python3
"""Asks every question in conformance/ twice, straight from the reference and over HTTP, and compares the results.

    conformance_check.py [--conformance FOLDER]       with conformance_server.py, which has the reference behind it
    conformance_check.py --mistakes                   checks that a server with a mistake doesn't pass

The two have to match question by question. FOLDER holds conformance/, and it's the top of this repo unless you say.

Over HTTP, nobody can ask which end of a two-way link was saved as `a`. So each new link can be either way round here.
`conformance/run.py --target` compares them in order, and fails a question where a new link has the bigger ID first.
"""

import argparse
import itertools
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def compare_pairs(run):
    """Makes run.py take the ends of a two-way link in either order, one link at a time."""
    plain = run.Expected

    class Expected(plain):
        def ends(self, table):
            found = self.schema.tables[table].ends if table in self.schema.tables else None
            return (found.a, found.b) if found and found.both_ways else None

        def turned(self, row, ends):
            return row | {ends[0]: row[ends[1]], ends[1]: row[ends[0]]}

        def add_rows(self, new, before, actual):
            """A new link can be either way round. Each one is there both ways, with one ID, so only one of them is taken."""
            super().add_rows(new, before, {table: rows if not self.ends(table) else
                                           [way for row in rows for way in (row, self.turned(row, self.ends(table)))]
                                           for table, rows in actual.items()})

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


def watched(run, command):
    """Counts how often the target was killed before it could remove its database. It can do that before a failed dump."""
    class Watched(run.Program):
        killed, dumping = 0, False

        def dump(self):
            self.dumping = True
            try:
                return super().dump()
            finally:
                self.dumping = False

        def fail(self, why):
            self.killed += not self.dumping
            super().fail(why)

    return Watched(command, 30)


def only_its_own():
    """Whether conformance_target.py only removes a database that it made, or may have made."""
    import typed
    from conformance_target import make_empty_database

    class Client:
        database = ""

        def __init__(self, ends):
            self.ends = ends

        def manage(self, action, database):
            raise self.ends

    for ends, may_be_there in ((typed.Refused(409, {"code": "name_taken", "message": "", "settled": False, "maybe_done": False}), False),
                               (typed.NotRun("no_connection", ""), False), (typed.Unsure("lost_connection", ""), True)):
        made = []
        try:
            make_empty_database(Client(ends), made)
        except type(ends):
            if bool(made) == may_be_there:
                continue
        return False
    return True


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

    theirs, problems = run.Reader(run.HERE).read_all()
    ours, wrong = run.Reader(HERE).read_all()
    questions, problems = theirs + ours, problems + wrong
    if problems or not ours or not theirs:
        raise SystemExit(f"The questions can't be read: {problems[:3]}")

    if not only_its_own():
        print("conformance_target.py would remove a database that it never made, or leave one that it may have made.")
        return 1

    def over_http(questions, mistake=""):
        with tempfile.TemporaryDirectory(prefix="hemolith-conformance-") as scratch:
            password = Path(scratch) / "password"
            password.touch(mode=0o600)
            password.write_text("a password: with a colon\n")
            server = subprocess.Popen([sys.executable, str(HERE / "conformance_server.py"), str(password), mistake], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                port = int(server.stdout.readline())
                command = f"{sys.executable} {HERE / 'conformance_target.py'} 127.0.0.1:{port} ann {password}"
                target = watched(run, command)
                results = run.ask_all(questions, target)
            finally:
                server.stdin.close()
                made, left = map(int, server.stdout.read().split())
                server.wait(60)
            if left > target.killed:
                raise SystemExit(f"conformance_target.py left {left} databases behind, and it was only killed {target.killed} times.")
            return results, made

    def count(results):
        good = sum(outcome == "passed" for _, outcome, _ in results)
        return f"{good} passed, {len(results) - good} failed"

    def show(results):
        for _, outcome, what in [r for r in results if r[1] != "passed"][:10]:
            print(f"\n{what or outcome}")

    if options.mistakes:
        compare_pairs(run)
        # A question that always fails would look as if it noticed every mistake.
        results, made = over_http(questions)
        print(f"With nothing wrong: {count(results)}", flush=True)
        if made or any(outcome != "passed" for _, outcome, _ in results):
            show(results)
            print("\nSome questions fail without a mistake, so they can't say anything about one.")
            return 1
        missed = 0
        for mistake, what in MISTAKES.items():
            # Few questions can notice some mistakes, so it goes on with others until one does.
            times = 0
            for start in range(12):
                results, made = over_http(questions[start::12], mistake)
                times += made
                noticed = made and any(outcome != "passed" for _, outcome, _ in results)
                if noticed:
                    break
            missed += not noticed
            print(f"{'✓' if noticed else '✗'} {mistake} ({what}): made {times} times, then {count(results)}", flush=True)
        print(f"\n{missed} of {len(MISTAKES)} mistakes weren't noticed")
        return 1 if missed else 0

    print(f"{len(theirs)} questions from conformance/ and {len(ours)} from here")
    started = time.monotonic()
    direct = run.ask_all(questions, run.Program(run.REFERENCE, 30))
    print(f"Straight from the reference: {count(direct)}", flush=True)
    in_order, _ = over_http(theirs)
    print(f"Over HTTP, as run.py --target compares: {count(in_order)}", flush=True)
    for q, outcome, _ in in_order:
        if outcome != "passed":
            print(f"    {q.file}:{q.line} {q.title}" if q else "    after the last question")
    compare_pairs(run)
    http, _ = over_http(questions)
    print(f"Over HTTP, with two-way links as pairs: {count(http)}")
    different = [(a, b) for a, b in itertools.zip_longest(direct, http) if a is None or b is None or a[:2] != b[:2]]
    for one, other in different[:10]:
        print(f"\n✗ The two don't match\n{(other or one)[2] or (one or other)[2]}")
    failed = [r for r in direct if r[1] != "passed"]
    if failed:
        print("\nThese fail without HTTP too:")
        show(failed)
    print(f"\n{len(different)} of {len(questions)} questions came out differently, in {time.monotonic() - started:.0f} s")
    return 1 if different or failed else 0


if __name__ == "__main__":
    sys.exit(main())
