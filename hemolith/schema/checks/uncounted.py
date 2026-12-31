#!/usr/bin/env python3
"""Takes out every place where a list of changes pays for its work, one at a time. A test has to notice each one.

    python3 hemolith/schema/checks/uncounted.py [--only WORDS] [--at-once 3]

See `budget.blood`. If one goes unnoticed, a request could get past the work limit there and nobody would know. Give it a list in
`budget_tests.blood` that goes through a lot at that place.
"""
import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
FILES = "apply.blood", "steps.blood"


def payments(text):
    """Where each payment starts and ends, and the function it's in."""
    owner = ""
    for found in re.finditer(r"^priv fn (\w+)|^pub fn (\w+)|\bspend\w*\(", text, re.M):
        if found[1] or found[2]:
            owner = found[1] or found[2]
            continue
        end, depth = found.end(), 1
        while depth:
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            end += 1
        assert text[end] == "?", f"{owner} doesn't pass on that there's nothing left"
        yield owner, found.start(), end + 1


def main():
    options = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    options.add_argument("--only", default="", help="only the ones with this in their name")
    options.add_argument("--at-once", type=int, default=3)
    given = options.parse_args()
    jobs = []
    for file in FILES:
        text = (WORKSPACE / "hemolith/schema" / file).read_text()
        for owner, start, end in payments(text):
            name = f"{file}:{text.count(chr(10), 0, start) + 1} {owner}: {text[start:end]}"
            if given.only in name:
                jobs.append((name, file, text[:start] + text[end:]))
    if not jobs:
        print("Nothing to take out, so this proves nothing.")
        return 1
    with tempfile.TemporaryDirectory(prefix="hemolith-uncounted-", dir=os.environ.get("CHECK_FOLDER")) as folder, ThreadPoolExecutor(given.at_once) as pool:
        copies = queue.Queue()
        for i in range(given.at_once):
            copy = Path(folder) / str(i)
            copy.mkdir()
            for one in ("workspace.blood", "package.lock"):
                shutil.copy(WORKSPACE / one, copy)
            shutil.copytree(WORKSPACE / "hemolith", copy / "hemolith", ignore=shutil.ignore_patterns("*.py", "__pycache__"))
            copies.put(copy)

        def ask(file, text):
            copy = copies.get()
            path = copy / "hemolith/schema" / file
            right = path.read_text()
            try:
                if text:
                    path.write_text(text)
                # If Python kills `blood`, its test program runs on. `timeout` asks `blood` to end, and then both do.
                ran = subprocess.run(["timeout", "--foreground", "-k", "30", "300", "blood", "--db", str(copy / "cache"), "--json", "test", "hemolith/schema", "-k", "count"], cwd=copy, capture_output=True, text=True)
                if ran.returncode == 124:
                    return "no result: it took more than 300 s"
                said = json.loads(ran.stdout)
                if said["refused"] or not said["choices"]:
                    return "didn't build"
                stops = [choice["observation"]["stop"] for choice in said["choices"]]
                return "noticed" if "Failed" in stops else "NOT NOTICED" if all(stop == "Complete" for stop in stops) else f"no result: {stops}"
            except (ValueError, KeyError) as error:
                return f"no result: {error!r}"[:300]
            finally:
                path.write_text(right)
                copies.put(copy)

        if ask(FILES[0], "") != "NOT NOTICED":
            print("The tests have to pass before anything is taken out.")
            return 1
        found = list(pool.map(lambda job: (job[0], ask(*job[1:])), jobs))
    for name, how in found:
        if how != "noticed":
            print(f"{how}: {name}")
    noticed = sum(how == "noticed" for _, how in found)
    print(f"{noticed} of {len(found)} noticed")
    return 0 if noticed == len(found) else 1


if __name__ == "__main__":
    sys.exit(main())
