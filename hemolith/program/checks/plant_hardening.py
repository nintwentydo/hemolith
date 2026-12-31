#!/usr/bin/env python3
"""Plants one mistake at a time in the server, and checks that long.py or hanging.py notices it.

    python3 hemolith/program/checks/plant_hardening.py [--only WORDS] [--at-once 2] [--preload LIBRARY]

long.py has to notice whatever grows, and hanging.py whatever a disk that hangs can hold up. Each mistake goes into a copy of the
workspace of its own, as in plant_mistakes.py. It fails if a mistake's code isn't there any more, if the broken code doesn't compile, or
if the check doesn't say what it should. Another problem doesn't count.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plant_mistakes import copy_workspace
from real import build

HERE = Path(__file__).resolve().parent
LONG = ("long.py", "--seconds", "40", "--rounds", "12", "--kills", "0", "--clients", "8", "--seed", "1")


def hanging(only):
    return ("hanging.py", "--only", only)


# What goes wrong, then each file with the code as it is and the broken version, the check, and the words that it has to say about it.
MISTAKES = [
    ("each write of the log to a pipe leaves a file open",
     [("hemolith/server/log.blood",
       "    let .Some(poll) = std.mem.take(mut out.poll) else { return true }\n    let has_room = wait_on(mut poll, mut out, log)\n    out.poll = .Some(poll)\n    has_room\n",
       "    let .Some(poll) = out.poll else { return true }\n    wait_on(mut poll, mut out, log)\n")], LONG, "still growing: files"),
    ("pages that only an old read still needed are never used again",
     [("hemolith/store/session.blood", "if state.number != v.state.number { v.gone.push(state.number) }", "if false { v.gone.push(state.number) }")], LONG, "still growing: data files"),
    ("nobody tidies up the log",
     [("hemolith/store/tidy.blood", "    if log.used() >= s.store.options.log_limit { s.tidy()?; return }\n", ""),
      ("hemolith/store/tidy.blood", "{ limit.saturating_mul(2) } else { limit }) { s.tidy()? }", "{ limit.saturating_mul(2) } else { limit }) && false { s.tidy()? }")],
     LONG, "still growing: log files"),
    ("a removed database's files stay",
     [("hemolith/engine/keep.blood", ".Some(d) => delete_folder(e.database_folder(number), d)?, .None => .None }", ".Some(_) => .None, .None => .None }")], LONG, "still growing: databases"),
    ("each request keeps what it knew about the structure",
     [("hemolith/engine/answer.blood", "spare.pop() ?? hemolith.run.Structure.unknown()", "hemolith.run.Structure.unknown()"),
      ("hemolith/engine/answer.blood", "if spare.len() < MOST_SPARE { spare.push(known) }", "spare.push(known)")], LONG, "still growing: memory"),
    ("deleting a customer leaves some of their lines",
     [("hemolith/tables/writes.blood", "            if !has_rule(plan, i, .Cascade) { continue }\n            // Counting", "            if !has_rule(plan, i, .Cascade) || next > 2 { continue }\n            // Counting")], LONG, ""),
    ("one database can have every turn",
     [("hemolith/server/turns.blood", "    if line.free > all / 4 { return line.free - all / 4 }\n", "    if line.free > 0 { return line.free }\n")], hanging("crowds"), "to 'three'"),
    ("nothing ends the server while a request waits for a disk",
     [("hemolith/server/ending.blood", "    end_anyway(\"Ended without waiting", "    if false { end_anyway(\"Ended without waiting"),
      ("hemolith/server/ending.blood", "with the same write_id is safe.\")\n", "with the same write_id is safe.\") }\n")], hanging("reads"), "still hadn't ended"),
    ("the log doesn't say what the server waits for",
     [("hemolith/server/ending.blood", "    say(shared.log, \"Still waiting for ", "    if false { say(shared.log, \"Still waiting for "),
      ("hemolith/server/ending.blood", "the server ends without that.\")\n", "the server ends without that.\") }\n")], hanging("reads"), "doesn't say 'Still waiting for '"),
    ("the server ends as if all was well",
     [("hemolith/server/ending.blood", "    end_log(move log)\n    std.sys.Process.exit(1)", "    end_log(move log)\n    std.sys.Process.exit(0)")], hanging("reads"), "it ended with 0"),
    ("nothing ends the server while it closes its databases",
     [("hemolith/program/program.blood", "    hemolith.server.end_anyway(\"Ended without closing", "    if false { hemolith.server.end_anyway(\"Ended without closing"),
      ("hemolith/program/program.blood", "answered as saved is saved.\")\n", "answered as saved is saved.\") }\n")], hanging("closing"), "still hadn't ended"),
]


def plant(base, number, mistake, given):
    """What went wrong with trying it, and what the check said."""
    _, changes, (script, *words), want = mistake
    folder = copy_workspace(base / f"mistake-{number}")
    try:
        for name, before, after in changes:
            code = (folder / name).read_text()
            if code.count(before) != 1:
                return f"this code is there {code.count(before)} times: {before.strip()}", ""
            (folder / name).write_text(code.replace(before, after))
        try:
            program = build(folder, folder)
        except SystemExit as e:
            return str(e)[-1500:], ""
        more = ("--preload", given.preload) if given.preload and script == "long.py" else ()
        ran = subprocess.run([sys.executable, HERE / script, "--program", program, *words, *more],
                             capture_output=True, text=True, timeout=600, env={**os.environ, "CHECK_FOLDER": str(folder)})
        found = [line for line in ran.stdout.splitlines() if line.startswith("PROBLEM") and want in line]
        if ran.returncode == 0 or not found:
            return f"{script} didn't say '{want or 'PROBLEM'}': {(ran.stdout + ran.stderr)[-1200:]}", ""
        return "", found[0][9:260]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description")
    options.add_argument("--at-once", type=int, default=2)
    options.add_argument("--preload", help="passed on to long.py")
    given = options.parse_args()
    chosen = [m for m in MISTAKES if given.only in m[0]]
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        for mistake, (trouble, noticed) in zip(chosen, pool.map(lambda job: plant(Path(base).resolve(), *job, given), enumerate(chosen))):
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
    if problems or not chosen:
        sys.exit(f"{problems} of {len(chosen)} mistakes weren't noticed")
    print(f"All {len(chosen)} mistakes were noticed.")


if __name__ == "__main__":
    main()
