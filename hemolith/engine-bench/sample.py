#!/usr/bin/env python3
"""Shows which functions a program spends its time in, on a computer without `perf`.

    python3 hemolith/engine-bench/sample.py [--limit 25] [--under WORDS] PROGRAM ARGUMENTS…

`self` is the share of the time in the function itself, and `with` includes everything it called. A function that was built into its
caller counts as the caller. `--under` only counts the times when a function with these words in its name was running or waiting.
"""

import argparse
import bisect
import collections
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def plain(name):
    """`blood$hemolith.pages_hemolith.pages.seek_5cb6…$476d…` is `hemolith.pages.seek`."""
    m = re.fullmatch(r"blood\$(.+)\$[0-9a-f]{32}", name)
    if not m:
        return name
    name = re.sub(r"_[0-9a-f]{8,}$", "", m[1])
    package = re.match(r"([a-z_.]+)_\1\.", name)
    return name[len(package[1]) + 1:] if package else name


def symbols(program):
    """Where each function starts, where it ends, and its name."""
    found = []
    for line in subprocess.run(["nm", "-C", "-S", program], capture_output=True, text=True, check=True).stdout.splitlines():
        m = re.match(r"([0-9a-f]+) ([0-9a-f]+) [tTwW] (.*)", line)
        if m:
            found.append((int(m[1], 16), int(m[1], 16) + int(m[2], 16), plain(m[3])))
    if not found:
        sys.exit("This program has no names of functions in it. Build it with --symbols.")
    return sorted(found)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--limit", type=int, default=25)
    options.add_argument("--under", default="")
    options.add_argument("program")
    options.add_argument("arguments", nargs=argparse.REMAINDER)
    given = options.parse_args()
    program = str(Path(given.program).resolve())
    with tempfile.TemporaryDirectory() as folder:
        library, out = f"{folder}/sample.so", f"{folder}/seen"
        subprocess.run(["cc", "-O2", "-shared", "-fPIC", "-o", library, HERE / "sample.c"], check=True)
        ran = subprocess.run([program, *given.arguments], env={**os.environ, "LD_PRELOAD": library, "SAMPLE_OUT": out})
        if ran.returncode:
            sys.exit(ran.returncode)
        lines = Path(out).read_text().splitlines()
    base, places = None, []
    for line in lines:
        if line.startswith("map "):
            where, _, offset, _, _, *path = line[4:].split()
            low, high = (int(x, 16) for x in where.split("-"))
            name = path[0] if path else "?"
            if name == program and base is None:
                base = low - int(offset, 16)
            places.append((low, high, name))
    table = symbols(program)
    starts = [a for a, _, _ in table]
    is_moved = starts and starts[0] < base  # a program that can be loaded anywhere has addresses that count from 0

    def name_of(address):
        for low, high, path in places:
            if low <= address < high and path != program:
                return f"({os.path.basename(path)})"
        address -= base if is_moved else 0
        at = bisect.bisect_right(starts, address) - 1
        return "?" if at < 0 else table[at][2] if address < table[at][1] else f"(something after {table[at][2]})"

    alone, within, total = collections.Counter(), collections.Counter(), 0
    for line in lines:
        if line.startswith("map ") or not line:
            continue
        first, *rest = (int(x, 16) for x in line.split())
        names = [name_of(first)] + [name_of(a - 1) for a in rest]
        if given.under and not any(given.under in n for n in names):
            continue
        total += 1
        alone[names[0]] += 1
        within.update(set(names))
    print(f"{total} samples")
    print("  self   with")
    for name, _ in sorted(within.items(), key=lambda x: (-alone[x[0]], -x[1]))[:given.limit]:
        print(f"{100 * alone[name] / total:5.1f}% {100 * within[name] / total:5.1f}%  {name[:150]}")


if __name__ == "__main__":
    main()
