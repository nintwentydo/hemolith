#!/usr/bin/env python3
"""Plants one mistake at a time in hemolith.tables and checks that something notices.

    python3 hemolith/tables-check/plant_mistakes.py [--only WORDS] [--jobs N] [--folder PATH]

The mistakes are in `mistakes.py`. Each one goes into a copy of the code, so nothing here changes your files. Three things look for it,
until one notices: `check.py`, then `power_tests.blood`, then the rest of the tests in hemolith.tables. A mistake about saving starts
with `power_tests.blood`. Tests that fail before anything is planted are named, and don't count. It fails if:

  - `check.py` sees something wrong before anything is planted
  - a mistake's code isn't there any more, or is there more than once
  - the broken code doesn't compile
  - nothing notices
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[1]


class Workshop:
    """One copy of the code, with its own cache for Blood, so a second build only has to do what changed."""

    def __init__(self, base, name, layer, like=None):
        self.folder, self.layer = Path(base) / name, layer
        shutil.copytree(like.folder if like else WORKSPACE, self.folder,
                        ignore=None if like else lambda at, names: [n for n in names if n == "__pycache__" or Path(at) == WORKSPACE
                                                                    and n not in ("hemolith", "workspace.blood", "package.lock")])

    def blood(self, *words):
        command = ["blood", "--db", str(self.folder / "cache"), "--json", *words]
        env = os.environ | {"BLOOD_JOBS": os.environ.get("BLOOD_JOBS", "4"), "BLOOD_NO_VERDICT_CACHE": "1"}
        return subprocess.run(command, cwd=self.folder, env=env, capture_output=True, text=True)

    def build(self):
        """Gives what the compiler said if it didn't work."""
        done = self.blood("build", "hemolith.tables_check.main", "--release", "-o", str(self.folder / "program"))
        return "" if done.returncode == 0 else (done.stdout + done.stderr)[:800]

    def check(self, seeds):
        """What the driver noticed, or nothing."""
        command = [sys.executable, str(HERE / "check.py"), "--program", str(self.folder / "program"), "--layer", self.layer, "--folder",
                   str(self.folder), "--first", "--patience", "20", "--jobs", "4", "--seeds", str(seeds)]
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode == 0:
            return ""
        return next((line for line in done.stdout.splitlines() if ": " in line and not line[0].isspace()), done.stderr[-600:])

    def test(self, target):
        """Which tests failed and how, then what went wrong if they didn't run."""
        done = self.blood("test", target, "--release", "--skip-tag", "slow")
        try:
            report = json.loads(done.stdout)
        except ValueError:
            return {}, f"the tests didn't run: {(done.stdout + done.stderr)[:600]}"
        if report["refused"]:
            return {}, "the tests don't compile: " + json.dumps(report["refusals"])[:600]
        ends = {c["name"].removeprefix("hemolith.tables."): c["observation"]["stop"] for c in report["choices"]}
        return {name: end for name, end in ends.items() if end not in ("Complete", "Skipped")}, ""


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
                return ", ".join(failed), ""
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
    parser.add_argument("--only", default="", help="only the mistakes with these words in their description")
    parser.add_argument("--jobs", type=int, default=4, help="how many mistakes to try at the same time")
    parser.add_argument("--seeds", type=int, default=60, help="how many random histories to try each one with")
    parser.add_argument("--folder", default=tempfile.gettempdir(), help="where to put the copies")
    parser.add_argument("--layer", default="stored")
    parser.add_argument("--list", default=str(HERE / "mistakes.py"), help="the file that has the mistakes")
    options = parser.parse_args()
    spec = importlib.util.spec_from_file_location("mistakes", options.list)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    chosen = [m for m in module.MISTAKES if options.only in m[0]]
    started, problems = time.monotonic(), 0
    with tempfile.TemporaryDirectory(prefix="mistakes-", dir=options.folder) as base:
        clean = Workshop(base, "untouched", options.layer)
        if wrong := clean.build() or clean.check(options.seeds):
            sys.exit(f"this has to be right before anything is planted: {wrong}")
        # Copied before the tests start, because the copies need a cache that nothing is changing.
        for_tests = Workshop(base, "tests", options.layer, like=clean)
        with ThreadPoolExecutor(options.jobs) as pool, ThreadPoolExecutor(1) as aside:
            known = aside.submit(already_failing, for_tests)
            for mistake, (noticed, problem) in zip(chosen, pool.map(lambda job: plant(base, clean, job, known, options), enumerate(chosen))):
                problems += bool(problem)
                print(f"{'PROBLEM' if problem else 'noticed'} {mistake[0]}\n        {(problem or noticed)[:400]}", flush=True)
    print(f"\n{len(chosen) - problems} of {len(chosen)} mistakes noticed, in {time.monotonic() - started:.0f} seconds.")
    return bool(problems or not chosen)


if __name__ == "__main__":
    sys.exit(main())
