#!/usr/bin/env python3
"""Checks the tables layer from outside, against SQLite and the Python reference.

    python3 hemolith/tables-check/check.py --program PATH              random histories and every hard case, in about a minute
    python3 hemolith/tables-check/check.py --program PATH --seeds 500  more of them
    python3 hemolith/tables-check/check.py --program PATH --replay F   one history again, such as a fault that was saved

Build the program first:

    blood build hemolith.tables_check.main --release -o PATH

It fails at the first difference, cuts that history down to the shortest one that still shows it, and saves it. It also fails if one of
the hard cases never came up, because then nothing was learned about it.
"""
import argparse
import json
import os
import random
import re
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from histories import Histories
from runner import Runner, Wrong
from talk import Crashed, Program

# What each layer promises beyond the services.
LAYERS = {
    "memory": {"tags": False, "expiry": False, "key_limit": False, "reads_after_undo": True},
    "stored": {"tags": True, "expiry": True, "key_limit": True, "reads_after_undo": True},
}


def attempt(options, seed, events=None, requests=0, shrinking=False):
    """Runs one history. Gives the counts, the events, and what went wrong if anything did."""
    folder = tempfile.mkdtemp(prefix=f"history-{seed}-", dir=options.folder)
    program = Program(options.program, options.layer, seed)
    runner = None
    try:
        runner = Runner(program, folder + "/db", LAYERS[options.layer] | {"shrinking": shrinking}, seed)
        if events is None:
            Histories(random.Random(seed), runner).run(requests)
        else:
            for event in events:
                runner.do(event)
        return runner.counts, runner.events, None
    except (Wrong, Crashed) as error:
        return runner.counts if runner else Counter(), runner.events if runner else [], str(error)
    finally:
        program.close()
        for path in Path(folder).rglob("*"):
            if path.is_file():
                path.unlink()
        for path in sorted(Path(folder).rglob("*"), reverse=True):
            path.rmdir()
        os.rmdir(folder)


def kind(problem):
    """What sort of difference it is, so that cutting down a history can't wander off to another one."""
    return re.sub(r"[^a-z]+", " ", problem.lower())[:45]


def shrink(options, seed, events, problem):
    """Leaves out events for as long as the same difference is still there."""
    want, size = kind(problem), max(len(events) // 2, 1)
    while True:
        at, shorter = 0, False
        while at < len(events):
            trial = events[:at] + events[at + size:]
            _, done, found = attempt(options, seed, trial, shrinking=True)
            if found and kind(found) == want:
                events, problem, shorter = done, found, True
            else:
                at += size
        if size == 1 and not shorter:
            return events, problem
        size = max(size // 2, 1)


def one(job):
    options, seed = job
    counts, events, problem = attempt(options, seed, requests=options.requests)
    if problem:
        first = problem
        try:
            events, problem = shrink(options, seed, events, problem)
        except Exception as error:      # the long history is still worth having
            problem = f"{first} (it couldn't be cut down: {error!r})"
    return seed, counts, events, problem


def replay(options):
    saved = json.loads(Path(options.replay).read_text())
    _, events, problem = attempt(options, saved["seed"], saved["events"])
    for event in events:
        print(json.dumps(event))
    print(f"\n{problem or 'Nothing is wrong with this history now.'}")
    return bool(problem)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--program", required=True)
    parser.add_argument("--layer", choices=LAYERS, default="stored")
    parser.add_argument("--folder", default=tempfile.gettempdir(), help="where to make the databases")
    parser.add_argument("--seeds", type=int, default=60)
    parser.add_argument("--first-seed", type=int, default=1)
    parser.add_argument("--requests", type=int, default=60, help="how many in each history")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--replay")
    options = parser.parse_args()
    if options.replay:
        return replay(options)
    counts, faults = Counter(), 0
    seeds = range(options.first_seed, options.first_seed + options.seeds)
    with ProcessPoolExecutor(options.jobs) as pool:
        for seed, found, events, problem in pool.map(one, [(options, s) for s in seeds]):
            counts += found
            if problem:
                faults += 1
                path = Path(options.folder) / f"fault-{seed}.json"
                path.write_text(json.dumps({"seed": seed, "problem": problem, "events": events}, indent=1))
                print(f"seed {seed}: {problem}\n  {len(events)} events, saved in {path}")
    for name, n in sorted(counts.items()):
        print(f"{n:8} {name}")
    print(f"{options.seeds} histories, {faults} with a difference")
    return bool(faults)


if __name__ == "__main__":
    sys.exit(main())
