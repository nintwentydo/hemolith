#!/usr/bin/env python3
"""Plants one mistake at a time in how the server saves, and checks that both.py notices.

    python3 hemolith/program/checks/plant_both.py [--only WORDS] [--at-once 2] [--tables-check TABLES_CHECK]

There's at least one for each of the seven cases, and only that case looks for it. They go into copies of the workspace, one at a time in each,
and are taken out again. It fails if a mistake's code isn't there any more, if the broken code doesn't compile, or if both.py doesn't notice.
"""

import argparse
import os
import queue
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plant_mistakes import copy_workspace
from real import build

HERE = Path(__file__).resolve().parent
S, L, T = "hemolith/store/", "hemolith/log/", "hemolith/tables/"


def look(kind, split, *more):
    return ("--only", kind, "--split", split, "--at-once", "3", *more)


# What goes wrong, then each file with the code as it is and the broken version, and how both.py is run.
MISTAKES = [
    ("a new root isn't flushed before the old pages and the old log are used again",
     [(S + "tidy.blood", "    store.flush()?\n    // Only now can the old root's pages be used again.", "    // Only now can the old root's pages be used again.")],
     look("power", "log", "--every", "1")),
    ("the pages aren't flushed before the root that points to them",
     [(S + "tidy.blood", "    store.flush()?\n    let (slots, _) = slots_now(store)?", "    let (slots, _) = slots_now(store)?")],
     look("power", "log", "--every", "1", "--endings", "4")),
    ("a failed flush of the data file counts as a good one",
     [(S + "tidy.blood", "std.sys.Fs.sync(s.data, .Stable) catch { e => { s.stop(); fail Error.Disk { kind: e.kind } } }", "std.sys.Fs.sync(s.data, .Stable) ?? ()")],
     look("flush", "log", "--every", "1")),
    ("a write that's lost with a failed flush says that it surely didn't happen",
     [(T + "tables.blood", ".MaybeSaved(hemolith.run.ReadError { code: \"maybe_saved\", at: 0, detail: \"$e\" })", ".Failed(hemolith.run.ReadError { code: \"maybe_saved\", at: 0, detail: \"$e\" })")],
     look("flush", "log", "--every", "1")),
    ("opening doesn't look at how long the root says the log's files are",
     [(S + "open.blood", "        check_sizes(folder, found.known.sizes)?\n", "")], look("lied", "users", "--every", "6", "--endings", "4")),
    ("opening doesn't notice that the log ends before a save that the root knows of",
     [(S + "open.blood", "        if last < saved { fail Error.LogEndsEarly { last, saved } }\n", "        let _ = last < saved\n")], look("lied", "log", "--every", "1", "--endings", "4")),
    ("a full disk is only found out after the write is in the log",
     [(S + "write.blood", "    s.room_for(pages + FEW, room)?\n", "    let _ = pages\n    let _ = room\n"),
      (S + "write.blood", "        store.make_room(highest(sealed), store.spare_after(room))?\n        put_pages(s, sealed)?\n        append(", "        put_pages(s, sealed)?\n        append(")],
     look("full", "log", "--every", "2")),
    ("a write that waits for its turn behind a hanging disk forgets its time limit",
     [(T + "layer.blood", "        cutoff.check()?\n        match move (try m.s.inner.begin_within(", "        match move (try m.s.inner.begin_within(")], look("hangs", "log", "--every", "2")),
    ("opening lets go of the older roots, though the newest may only be in memory",
     [(S + "open.blood", "if proven { release_all(core, mut older) }", "release_all(core, mut older)")], look("again", "log", "--every", "1")),
    ("opening goes on with a part of the log that may have been used already",
     [(L + "open.blood", "let generation = old.generation + 2", "let generation = old.generation + 1")], look("again", "log", "--every", "2")),
    ("a failed flush of the log counts as a good one",
     [(L + "log.blood", "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ std.sys.Fs.sync(fd, save_mode(std.os.linux())) ?? () }")], look("together", "log", "--every", "2")),
]


def plant(folders, mistake, tables_check):
    """What went wrong with trying it, and what both.py said."""
    _, changes, words = mistake
    folder, before = folders.get(), {}
    try:
        for name, right, wrong in changes:
            code = (folder / name).read_text()
            before.setdefault(name, code)
            if code.count(right) != 1:
                return f"this code is there {code.count(right)} times: {right.strip()}", ""
            (folder / name).write_text(code.replace(right, wrong))
        try:
            program = build(folder, folder)
        except SystemExit as e:
            return str(e)[-1500:], ""
        ran = subprocess.run([sys.executable, HERE / "both.py", "--program", program, "--tables-check", tables_check, *words], capture_output=True, text=True, timeout=600,
                             env={**os.environ, "CHECK_FOLDER": str(folder)})
        found = [line for line in ran.stdout.splitlines() if line.startswith("PROBLEM")]
        if ran.returncode == 0 or not found:
            return f"both.py didn't notice: {(ran.stdout + ran.stderr)[-900:]}", ""
        return "", f"{len(found)} problems, and the first is {found[0][9:330]}"
    finally:
        for name, code in before.items():
            (folder / name).write_text(code)
        folders.put(folder)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description")
    options.add_argument("--at-once", type=int, default=2)
    options.add_argument("--tables-check", help="hemolith/tables-check, or it's built first")
    given = options.parse_args()
    chosen = [m for m in MISTAKES if given.only in m[0]]
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        base = Path(base).resolve()
        (base / "checker").mkdir()
        tables_check = Path(given.tables_check or build(into=base / "checker", entry="hemolith.tables_check.main")).resolve()
        # The next build in the same folder takes a third of the time, because Blood keeps what hasn't changed.
        folders = queue.Queue()
        for i in range(given.at_once):
            folders.put(copy_workspace(base / f"workspace-{i}"))
        for mistake, (trouble, noticed) in zip(chosen, pool.map(lambda m: plant(folders, m, tables_check), chosen)):
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
    if problems or not chosen:
        sys.exit(f"{problems} of {len(chosen)} mistakes weren't noticed")
    print(f"All {len(chosen)} mistakes were noticed.")


if __name__ == "__main__":
    main()
