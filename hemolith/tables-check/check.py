#!/usr/bin/env python3
"""Checks the tables layer from outside, against SQLite and the Python reference.

    python3 hemolith/tables-check/check.py --program PATH              random histories and every hard case, in about a minute
    python3 hemolith/tables-check/check.py --program PATH --seeds 500  more of them
    python3 hemolith/tables-check/check.py --program PATH --replay F   one history again, such as a fault that was saved

Build the program first:

    blood build hemolith.tables_check.main --release -o PATH

`test_runner.py` checks the part that says what's right about writes that come again. It needs no program.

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
import time
import traceback
import zlib
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from histories import Histories
from language import Language
from overlaps import SCRIPTS, Script
from runner import INSIDE, WENT_BACK, Runner, Wrong
from stories import STORIES
from talk import Crashed, Program

# What each layer promises beyond the services.
LAYERS = {
    "memory": {"tags": False, "expiry": "saved", "key_limit": False, "reads_after_undo": True, "files": False, "slow_changes": True, "gives_up": False,
               "knows_highest": False, "reads_after_failure": True},
    "stored": {"tags": True, "expiry": "made", "key_limit": True, "reads_after_undo": True, "files": True, "slow_changes": False, "gives_up": True,
               "knows_highest": True, "reads_after_failure": False},
}


# What has to come up at least once in every run, on top of what each story raises by itself.
REQUIRED = {"answered by the reference too", "looks in the middle of a request", "a delete that cleared something", "opened again", "tidied",
            "the clock went back", "requests left open", *(f"refused: {code}" for code in (
                "delete_blocked", "id_taken", "missing_row", "not_empty", "too_many_rows", "unique_clash")),
            *(f"mixed: {what}" for what in (
                "rows, then structure", "structure, then rows", "rows on both sides of a structure change", "two structure changes or more",
                "ended with everything saved", "ended with unique_clash", "ended with delete_blocked", "ended with missing_row")),
            *(f"structure changed {what}" for problem in ("unique_clash", "delete_blocked", "missing_row")
              for what in (f"with {problem} waiting", f"so that {problem} went away")),
            *(f"random histories: {what}" for what in WENT_BACK)}
# What has to come up as well, if a layer can change the structure of a table with rows in it, or if it can't.
SLOW = {True: {"refused: does_not_fit"}, False: {"refused: change_needs_every_row"}}
# And what has to come up if a layer gives up when it's told to.
GIVES_UP = {*(f"cut short: {what}, by the {how}" for what in ("begin", "delete", "restructure", "finish") for how in ("flag", "time")),
            "cut short: a write with an ID", "cut short: after a structure change", "cut short: a finish that was going to refuse",
            "told to give up, but only after the last look"}


def attempt(options, seed, events=None, requests=0, shrinking=False, blind=False):
    """Runs one history. Gives the counts, the events, and what went wrong if anything did."""
    also = STORIES[seed][3] if seed in STORIES else ()
    folder = tempfile.mkdtemp(prefix=f"history-{seed}-", dir=options.folder)
    # A story's name has to be a number for the program.
    program = Program(options.program, options.layer, zlib.crc32(str(seed).encode()), patience=options.patience)
    runner = None
    try:
        if seed in SCRIPTS:
            script = Script(program, folder + "/db", seed)
            SCRIPTS[seed](script)
            script.start()
            if problems := script.ask("Check")["all"]:
                raise Wrong(f"the full check found {problems}")
            return Counter({"scripts about requests that overlap": 1}), [], None
        runner = Runner(program, folder + "/db", LAYERS[options.layer] | dict.fromkeys(also, True) | {"shrinking": shrinking, "blind": blind}, seed,
                        Language())
        if events is None:
            Histories(random.Random(seed), runner, mixed=seed % 2 == 0 or options.mixed).run(requests)
            runner.check_files()
            # A story raises these too, and that would hide it if no random history ever did.
            runner.counts.update({f"random histories: {what}": runner.counts[what] for what in WENT_BACK})
        else:
            for event in events:
                could = not runner.counts["refused: change_needs_every_row"]
                if not runner.do(event) and not shrinking and could and (runner.request or event[0] not in INSIDE | {"kill"}):
                    raise Wrong(f"this can't happen here, so the history is wrong: {event}")
        return runner.counts, runner.events, None
    except (Wrong, Crashed) as error:
        return runner.counts if runner else Counter(), runner.events if runner else [], str(error)
    except Exception as error:      # a mistake in the driver, which still has to fail the check
        where = " < ".join(f"{f.name}:{f.lineno}" for f in reversed(traceback.extract_tb(error.__traceback__)[-4:]))
        return runner.counts if runner else Counter(), runner.events if runner else [], f"the driver itself broke with {error!r} at {where}"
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


def shrink(options, seed, events, problem, run=map):
    """Leaves out events for as long as the same difference is still there, or until time's up. With the `map` of a pool as `run`, it
    tries several cuts at once."""
    want, size, stop = kind(problem), max(len(events) // 2, 1), time.monotonic() + options.shrink_seconds
    # What a finish says doesn't hang on reading everything back in between, and leaving that out is much faster.
    blind = "Finish" in problem or "the request finished" in problem
    while time.monotonic() < stop:
        cuts = [events[:at] + events[at + size:] for at in range(0, len(events), size)]
        found = next((x for x in run(still_wrong, [(options, seed, cut, want, blind) for cut in cuts]) if x), None)
        if found:
            events, problem = found
            size = min(size, max(len(events) // 2, 1))
        elif size == 1:
            break
        else:
            size //= 2
    return events, problem


def still_wrong(job):
    options, seed, events, want, blind = job
    _, done, found = attempt(options, seed, events, shrinking=True, blind=blind)
    return (done, found) if found and kind(found) == want else None


def one(job):
    """A random history if the job is a number, or a story or a script if it's a name."""
    options, seed = job
    events = STORIES[seed][2]() if seed in STORIES else None
    counts, events, problem = attempt(options, seed, events, options.requests)
    if not problem and seed in STORIES:
        never = [name for name in STORIES[seed][0] if not counts[name]]
        if never:
            return seed, counts, events, f"the story was fine, and {' and '.join(never)} never came up in it"
    if problem and events and not options.first:
        save(options, seed, events, problem)
        events, problem = shrink(options, seed, events, problem)
        save(options, seed, events, problem)
    return seed, counts, events, problem


def save(options, seed, events, problem):
    path = fault_path(options, seed)
    path.write_text(json.dumps({"seed": seed, "problem": problem, "events": events}, indent=1))


def fault_path(options, seed):
    return Path(options.folder) / f"fault-{seed}.json"


def replay(options):
    saved = json.loads(Path(options.replay).read_text())
    _, events, problem = attempt(options, saved["seed"], saved["events"], shrinking=True)
    if problem and options.shorten:
        with ProcessPoolExecutor(options.jobs) as pool:
            events, problem = shrink(options, saved["seed"], events, problem, pool.map)
        save(options, saved["seed"], events, problem)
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
    parser.add_argument("--mixed", action="store_true", help="make every random history change rows and the structure together, not just half")
    parser.add_argument("--first", action="store_true", help="stop at the first difference, and don't cut it down")
    parser.add_argument("--shrink-seconds", type=int, default=30, help="how long to spend on cutting down each fault")
    parser.add_argument("--patience", type=int, default=120, help="how many seconds to wait for one answer")
    parser.add_argument("--stories", nargs="*", help="only these, or none if there's nothing after it")
    parser.add_argument("--replay")
    parser.add_argument("--shorten", action="store_true", help="cut the replayed history down first, with every job helping")
    options = parser.parse_args()
    if options.replay:
        return replay(options)
    counts, faults = Counter(), 0
    layer = LAYERS[options.layer]
    stories = [name for name, (_, needs, _, _) in STORIES.items() if needs is None or (not layer[needs[4:]] if needs.startswith("not ") else layer[needs])]
    if layer["files"]:
        stories += SCRIPTS
    if options.stories is not None:
        stories = options.stories
        if unknown := [name for name in stories if name not in STORIES and name not in SCRIPTS]:
            parser.error("no such story: " + ", ".join(unknown))
    seeds = [*stories, *range(options.first_seed, options.first_seed + options.seeds)]
    with ProcessPoolExecutor(options.jobs) as pool:
        for seed, found, events, problem in pool.map(one, [(options, s) for s in seeds]):
            counts += found
            if problem and options.first:
                print(f"{seed}: {problem}")
                pool.shutdown(cancel_futures=True)
                return True
            if problem:
                faults += 1
                print(f"{seed}: {problem}", flush=True)
                if events:
                    print(f"    {len(events)} events, saved in {fault_path(options, seed)}", flush=True)
    for name, n in sorted(counts.items()):
        print(f"{n:8} {name}")
    print(f"{len(seeds)} histories, {faults} with a difference")
    required = REQUIRED | SLOW[layer["slow_changes"]] | (GIVES_UP if layer["gives_up"] else set())
    if not layer["reads_after_failure"]:
        required |= {"nothing could be read between a failure and the undo"}
    never = sorted(required - {name for name, n in counts.items() if n}) if options.stories is None else []
    if never:
        print("These never came up, so nothing was learned about them: " + ", ".join(never))
    return bool(faults or never)


if __name__ == "__main__":
    sys.exit(main())
