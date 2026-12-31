#!/usr/bin/env python3
"""Plants one mistake at a time in hemolith.tables and checks that something notices.

    python3 hemolith/tables-check/plant_mistakes.py [--only PATTERN] [--jobs N] [--folder PATH] [--through COMMAND]

The mistakes are in `mistakes.py`. Each one goes into a copy of the code, so nothing here changes your files. Three things look for it,
until one notices: `check.py`, then `power_tests.blood`, then the rest of the tests in hemolith.tables. A mistake about saving starts
with `power_tests.blood`. Tests that fail before anything is planted are named, and don't count. If something runs out of time, it only
counts if it does that again with nothing else running here. It fails if:

  - `check.py` sees something wrong before anything is planted
  - a mistake's code isn't there any more, or is there more than once
  - the broken code doesn't compile
  - nothing notices
"""
import argparse
import contextlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[1]

# What runs each `blood` command, if there is anything.
THROUGH = []


class Turns:
    """Many can run with others, or one by itself."""

    def __init__(self):
        self.changed, self.running, self.waiting = threading.Condition(), 0, 0

    @contextlib.contextmanager
    def with_others(self):
        if getattr(MINE, "has_it_all", False):
            yield
            return
        with self.changed:
            self.changed.wait_for(lambda: self.running >= 0 and not self.waiting)
            self.running += 1
        try:
            yield
        finally:
            with self.changed:
                self.running -= 1
                self.changed.notify_all()

    @contextlib.contextmanager
    def by_itself(self):
        with self.changed:
            self.waiting += 1
            self.changed.wait_for(lambda: self.running == 0)
            self.waiting -= 1
            self.running = -1
        MINE.has_it_all = True
        try:
            yield
        finally:
            MINE.has_it_all = False
            with self.changed:
                self.running = 0
                self.changed.notify_all()


ALONE, MINE = Turns(), threading.local()


class Workshop:
    """One copy of the code, with its own cache for Blood, so a second build only has to do what changed."""

    def __init__(self, base, name, layer, like=None):
        self.folder, self.layer = Path(base) / name, layer
        shutil.copytree(like.folder if like else WORKSPACE, self.folder,
                        ignore=None if like else lambda at, names: [n for n in names if n == "__pycache__" or Path(at) == WORKSPACE
                                                                    and n not in ("hemolith", "workspace.blood", "package.lock")])

    def blood(self, *words):
        command = [*THROUGH, "blood", "--db", str(self.folder / "cache"), "--json", *words]
        env = os.environ | {"BLOOD_JOBS": os.environ.get("BLOOD_JOBS", "4"), "BLOOD_NO_VERDICT_CACHE": "1"}
        return subprocess.run(command, cwd=self.folder, env=env, capture_output=True, text=True)

    def build(self):
        """Gives what the compiler said if it didn't work."""
        done = self.blood("build", "hemolith.tables_check.main", "--release", "-o", str(self.folder / "program"))
        return "" if done.returncode == 0 else (done.stdout + done.stderr)[:800]

    def check(self, seeds):
        """What the driver noticed, or nothing."""
        said = self.drive("--seeds", str(seeds), "--jobs", "4", "--patience", "60")
        if "got no answer in" not in said:
            return said
        # A busy machine can do that, so it has to happen again with nothing else from here running.
        name = said.partition(": ")[0]
        only = ["--seeds", "1", "--first-seed", name, "--stories"] if name.isdigit() else ["--seeds", "0", "--stories", name]
        with ALONE.by_itself():
            again = self.drive(*only, "--jobs", "1", "--patience", "300")
        return again or self.drive("--seeds", str(seeds), "--jobs", "2", "--patience", "600")

    def drive(self, *words):
        command = [sys.executable, str(HERE / "check.py"), "--program", str(self.folder / "program"), "--layer", self.layer, "--folder",
                   str(self.folder), "--first", *words]
        with ALONE.with_others():
            done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode == 0:
            return ""
        return next((line for line in done.stdout.splitlines() if ": " in line and not line[0].isspace()), done.stderr[-600:])

    def test(self, target):
        """Which tests failed and how, then what went wrong if they didn't run."""
        with ALONE.with_others():
            failed, wrong = self.test_now(target)
        for name in [name for name, end in failed.items() if end == "Timeout"]:
            # The same goes for a test that ran out of time.
            with ALONE.by_itself():
                again, wrong = self.test_now(target, "--exact", "-k", f"hemolith.tables.{name}", "--timeout", "300")
            del failed[name]
            failed |= again
        return failed, wrong

    def test_now(self, target, *words):
        done = self.blood("test", target, "--release", *words)
        try:
            report = json.loads(done.stdout)
        except ValueError:
            return {}, f"the tests didn't run: {(done.stdout + done.stderr)[:600]}"
        if report["refused"]:
            return {}, "the tests don't compile: " + json.dumps(report["refusals"])[:600]
        seen = {c["name"].removeprefix("hemolith.tables."): c["observation"] for c in report["choices"]}
        # A test can fail for a reason that has nothing to do with the mistake, so this keeps what it said.
        return {name: x["stop"] if x["stop"] == "Timeout" else " ".join(f"{x['stop']}: {x['stderr']} {x['detail']}".split())[:300]
                for name, x in seen.items() if x["stop"] not in ("Complete", "Skipped")}, ""


POWER, ALL = "hemolith/tables/power_tests.blood", "hemolith.tables"


def look(shop, kind, known, options):
    """What noticed the mistake, then what went wrong if nothing could tell."""
    problem = ""
    for step in {"rows": ("check", POWER, ALL), "saving": (POWER, "check", ALL)}[kind]:
        if step == "check":
            if problem := shop.build():
                return "", f"the broken code doesn't compile: {problem}"
            if noticed := shop.check(options.seeds):
                return f"check.py: {noticed}", ""
        elif options.layer == "stored":
            failed, problem = shop.test(step)
            if problem:
                return "", problem
            if failed := [f"{name} ({end})" for name, end in failed.items() if name not in known.result()]:
                return f"{'power_tests.blood' if step == POWER else 'other tests'}: {', '.join(failed)}", ""
    return "", "nothing noticed"


def already_failing(shop):
    if shop.layer != "stored":
        return {}
    failed, wrong = shop.test(ALL)
    if wrong:
        raise SystemExit(wrong)
    for name in failed:
        print(f"This fails before anything is planted, so it doesn't count: {name}", flush=True)
    return failed


def plant(base, clean, job, known, options):
    """What noticed the mistake, then what went wrong if nothing did."""
    number, (_, kind, *changes) = job
    shop = Workshop(base, f"mistake-{number}", options.layer, like=clean)
    try:
        for file, old, new in changes:
            path = shop.folder / "hemolith" / module_folder(options.layer) / file
            code = path.read_text()
            if code.count(old) != 1:
                return "", f"this code is there {code.count(old)} times: {old}"
            path.write_text(code.replace(old, new))
        return look(shop, kind, known, options)
    finally:
        shutil.rmtree(shop.folder)


def module_folder(layer):
    return "tables" if layer == "stored" else "run"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", default="", help="only the mistakes whose description matches this")
    parser.add_argument("--jobs", type=int, default=2, help="how many copies to run at the same time")
    parser.add_argument("--seeds", type=int, default=60, help="how many random histories to try each one with")
    parser.add_argument("--folder", default=tempfile.gettempdir(), help="where to put the copies")
    parser.add_argument("--layer", default="stored")
    parser.add_argument("--through", default="", help="a command that runs each `blood` command, such as one that waits for free memory")
    parser.add_argument("--list", default=str(HERE / "mistakes.py"), help="the file that has the mistakes")
    options = parser.parse_args()
    THROUGH[:] = shlex.split(options.through)
    spec = importlib.util.spec_from_file_location("mistakes", options.list)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    chosen = [m for m in module.MISTAKES if re.search(options.only, m[0])]
    started, by = time.monotonic(), Counter()
    with tempfile.TemporaryDirectory(prefix="mistakes-", dir=options.folder) as base:
        clean = Workshop(base, "untouched", options.layer)
        if wrong := clean.build() or clean.check(options.seeds):
            sys.exit(f"this has to be right before anything is planted: {wrong}")
        # Copied before the tests start, because the copies need a cache that nothing is changing.
        for_tests = Workshop(base, "tests", options.layer, like=clean)
        with ThreadPoolExecutor(options.jobs) as pool:
            # This is first in the queue, so nobody who waits for it can keep it from starting.
            known = pool.submit(already_failing, for_tests)
            jobs = {pool.submit(plant, base, clean, job, known, options): job[1][0] for job in enumerate(chosen)}
            for done in as_completed(jobs):
                noticed, problem = done.result()
                by[noticed.partition(":")[0] if noticed else "nobody"] += 1
                print(f"{'PROBLEM' if problem else 'noticed'} {jobs[done]}\n        {(problem or noticed)[:1500]}", flush=True)
    who = ", ".join(f"{n} by {name}" for name, n in sorted(by.items()))
    print(f"\n{len(chosen)} mistakes in {time.monotonic() - started:.0f} seconds, first noticed: {who}.")
    return bool(by["nobody"] or not chosen)


if __name__ == "__main__":
    sys.exit(main())
