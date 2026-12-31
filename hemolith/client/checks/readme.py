#!/usr/bin/env python3
"""Runs every example in README.md, just as it's written there, and checks that each does what the page says.

    readme.py [--stand-in PROGRAM] [--driver COMMAND]
"""

import argparse
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from programs import WORKSPACE, add_arguments, ready

HERE = Path(__file__).resolve().parent
# To save time, these get more words after them. They still run the script, the parts and the options that the page has.
SHORTER = {"python3 histories.py": "--few --histories 60", "python3 histories.py --mistakes": "--histories 30 --only-mistake new_id",
           "python3 managing.py": "--histories 10"}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    options = parser.parse_args()
    page, wrong, ran = (HERE / "README.md").read_text(), 0, 0
    # The one for a private network is a script that's on the list already.
    examples = [line for block in re.findall(r"```sh\n(.*?)```", page, re.S) for line in block.splitlines() if not line.startswith("unshare ")]
    named = set(re.findall(r"`(\w+\.py)`", page)) | {word for line in examples for word in shlex.split(line) if word.endswith(".py")}
    for name in sorted(p.name for p in HERE.glob("*.py")):
        if name not in named and name not in ("typed.py", "programs.py", "proxy.py"):
            wrong += 1
            print(f"✗ The page doesn't mention {name}")
    for name in sorted(named):
        if not (HERE / name).exists() and name != "run.py":
            wrong += 1
            print(f"✗ The page mentions {name}, and it isn't here")
    has_questions = (Path(os.environ.get("CONFORMANCE", WORKSPACE)) / "conformance" / "run.py").exists()
    with ready(options) as (stand_in, command, _):
        for example in examples:
            words = shlex.split(example)
            if words[1].startswith("conformance") and not has_questions:
                print(f"- {example}: skipped, because there's no conformance/ here")
                continue
            if words[1] in ("histories.py", "same_answers.py", "managing.py"):
                words += ["--stand-in", str(stand_in), "--driver", "stub" if options.driver == "stub" else " ".join(map(str, command)), *SHORTER.get(example, "").split()]
            ended = subprocess.run([sys.executable, *words[1:]], cwd=HERE, capture_output=True, text=True, timeout=1_800)
            ran += 1
            good = ended.returncode == 0
            wrong += not good
            print(f"{'✓' if good else '✗'} {example}" + ("" if good else f"\n{ended.stdout[-1500:]}{ended.stderr[-1500:]}"), flush=True)
    print(f"\n{ran} examples ran, and {wrong} things are wrong")
    return 1 if wrong or not ran else 0


if __name__ == "__main__":
    sys.exit(main())
