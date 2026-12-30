#!/usr/bin/env python3
"""Plants one mistake at a time in hemolith.tables and checks that something notices.

    python3 hemolith/tables-check/plant_mistakes.py [--only WORDS] [--jobs N] [--folder PATH]

Each mistake goes into a copy of the code, so nothing here changes your files. First `check.py` runs over the broken layer. If it sees
nothing wrong, the tests in hemolith.tables run, which is where the power cuts are. It fails if:

  - something is wrong before anything is planted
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

    def test(self, package):
        """The tests that failed, or nothing. One that ran out of time doesn't count, because a busy machine could do that."""
        done = self.blood("test", package, "--release")
        try:
            report = json.loads(done.stdout)
        except ValueError:
            return "", f"the tests didn't run: {(done.stdout + done.stderr)[:600]}"
        if report["refused"]:
            return "", "the tests don't compile: " + json.dumps(report["refusals"])[:600]
        return ", ".join(c["name"] for c in report["choices"] if c["observation"]["stop"] == "Failed"), ""


def plant(base, clean, job, options):
    """Gives what went wrong, or "", and what noticed the mistake."""
    number, (_, file, old, new) = job
    shop = Workshop(base, f"mistake-{number}", options.layer, like=clean)
    try:
        path = shop.folder / "hemolith" / file
        code = path.read_text()
        if code.count(old) != 1:
            return f"this code is there {code.count(old)} times", ""
        path.write_text(code.replace(old, new))
        if said := shop.build():
            return f"the broken code doesn't compile: {said}", ""
        noticed, problem = shop.check(options.seeds), ""
        if not noticed and options.layer == "stored":
            noticed, problem = shop.test("hemolith.tables")
        return ("" if noticed else problem or "nothing noticed"), noticed
    finally:
        shutil.rmtree(shop.folder)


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
        wrong = clean.build() or clean.check(options.seeds)
        if wrong:
            sys.exit(f"this has to be right before anything is planted: {wrong}")
        with ThreadPoolExecutor(options.jobs) as pool:
            for mistake, (problem, noticed) in zip(chosen, pool.map(lambda job: plant(base, clean, job, options), enumerate(chosen))):
                problems += bool(problem)
                print(f"{'PROBLEM' if problem else 'noticed'} {mistake[0]}\n        {(problem or noticed)[:300]}", flush=True)
    print(f"\n{len(chosen) - problems} of {len(chosen)} mistakes noticed, in {time.monotonic() - started:.0f} seconds.")
    return bool(problems or not chosen)


if __name__ == "__main__":
    sys.exit(main())
