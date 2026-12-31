#!/usr/bin/env python3
"""Plants one mistake at a time in how the server saves, and checks that both.py notices, and for the right reason.

    python3 hemolith/program/checks/plant_both.py [--only WORDS] [--at-once 2] [--program HEMOLITH] [--tables-check TABLES_CHECK]

There's at least one for each of the seven cases, and only that case looks for it. They go into copies of the workspace, one at a time in each,
and are taken out again. Before a mistake counts, the server without it has to pass the same run. Then both.py has to find a problem of the kind
that this mistake brings. It fails if a mistake's code isn't there any more, if the broken code doesn't compile, or if both.py doesn't notice.
"""

import argparse
import contextlib
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plant_mistakes import copy_workspace
from real import WORKSPACE, build

HERE = Path(__file__).resolve().parent
S, L, T, E = "hemolith/store/", "hemolith/log/", "hemolith/tables/", "hemolith/engine/"


def look(kind, split, *more):
    return ("--only", kind, "--split", split, "--at-once", "3", *more)


# How a database says that its files are wrong, whoever finds out: the server when it opens one, a reader, or the check of the files.
BROKEN = r"Damaged|damaged|BadRoot|are wrong: |the full check of"
# How both.py says that a save is gone, or that something is there that shouldn't be.
GONE = r"saved or shown, and they're gone|were lost while it was running|and somebody can't see it|and that can't be"
BACK = r"was refused or deleted, and it's there|refused or deleted, and somebody still saw it"

# What goes wrong, then each file with the code as it is and the broken version, how both.py is run, and the problem that it has to find.
MISTAKES = [
    ("a new root isn't flushed before the old pages and the old log are used again",
     [(S + "roots.blood", "slot, root) catch { e => fail page_error(e) }\n    std.sys.Fs.sync(s.data, .Stable) catch { e => fail Error.Disk { kind: e.kind } }\n", "slot, root) catch { e => fail page_error(e) }\n")],
     look("power", "log", "--every", "1"), BROKEN),
    ("the pages aren't flushed before the root that points to them",
     [(S + "tidy.blood", "    store.flush()?\n    // A write may have saved the last root again", "    // A write may have saved the last root again")],
     look("power", "log", "--every", "1", "--endings", "4"), BROKEN),
    ("a failed flush of the data file counts as a good one",
     [(S + "tidy.blood", "std.sys.Fs.sync(s.data, .Stable) catch { e => { s.stop(); fail Error.Disk { kind: e.kind } } }", "std.sys.Fs.sync(s.data, .Stable) ?? ()")],
     look("flush", "log", "--every", "1"), f"{BROKEN}|{GONE}"),
    ("a write that's lost with a failed flush says that it surely didn't happen",
     [(T + "tables.blood", ".MaybeSaved(hemolith.run.ReadError { code: \"maybe_saved\", at: 0, detail: \"$e\" })", ".Failed(hemolith.run.ReadError { code: \"maybe_saved\", at: 0, detail: \"$e\" })")],
     look("flush", "log", "--every", "1"), BACK),
    ("opening doesn't notice that the log ends before a save that the root knows of",
     [(S + "open.blood", "        if opening.last() < saved { fail Error.LogEndsEarly { last: opening.last(), saved } }\n", "        let _ = opening.last() < saved\n")], look("lied", "log", "--every", "1", "--endings", "4"), f"{GONE}|ends at"),
    # A lie can leave a folder like that too, but only one that lost something. This leaves every one.
    ("the logs of a database that was never finished stay",
     [(E + "folders.blood", "if name.starts_with(\"log\") && !is_surely_own(folder, main, d.id)? { continue }", "if name.starts_with(\"log\") && (d.stage == .BeingMade || !is_surely_own(folder, main, d.id)?) { continue }")],
     look("lied", "users", "--every", "30"), r"databases/\d+ stays with \['log0'(, 'log1')?\], and only"),
    ("a full disk is only found out after the write is in the log",
     [(S + "write.blood", "    s.room_for(pages + FEW, room)?\n", "    let _ = pages\n    let _ = room\n"),
      (S + "write.blood", "        store.make_room(highest(sealed), store.spare_after(room))?\n        put_pages(s, sealed, bytes)?\n        append(", "        put_pages(s, sealed, bytes)?\n        append(")],
     look("full", "log", "--every", "2"), f"{BACK}|was only full|can't be opened just now: the disk is full"),
    ("a write that waits for its turn behind a hanging disk forgets its time limit",
     [(T + "layer.blood", "        cutoff.check()?\n        match move (try m.s.inner.begin_within(", "        match move (try m.s.inner.begin_within(")], look("hangs", "log", "--every", "2"), r"with a limit of \d+ ms took"),
    # Either of these by itself does no harm here. It takes two disk errors, and there's only one in these runs.
    ("opening goes by what Linux shows, and uses the pages of older roots straight away",
     [("hemolith/direct/direct.blood", "default Disk.Linux {", "default Disk.Plain {"),
      (S + "open.blood", "        core.save_for_opening()?\n", "")], look("again", "log", "--every", "1", "--endings", "4"), f"{BROKEN}|{GONE}"),
    ("opening goes on with a part of the log that may have been used already",
     [(L + "open.blood", "let generation = old.generation + 2", "let generation = old.generation + 1")], look("again", "log", "--every", "1", "--endings", "4"), f"{BROKEN}|{GONE}"),
    ("a failed flush of the log counts as a good one",
     [(L + "log.blood", "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ std.sys.Fs.sync(fd, save_mode(std.os.linux())) ?? () }")], look("together", "log", "--every", "2"), f"{BROKEN}|{GONE}"),
]


class Children:
    """The programs that run, each with a group of its own, so that all of what one starts can be ended with it."""

    def __init__(self):
        self.running, self.lock, self.is_over = set(), threading.Lock(), False

    def run(self, command, timeout, **more):
        with self.lock:
            if self.is_over:
                raise InterruptedError("stopped")
            p = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, **more)
            self.running.add(p)
        try:
            out, err = p.communicate(timeout=timeout)
            return p.returncode, out, err
        except subprocess.TimeoutExpired:
            self.end(p)
            return None, p.communicate()[0], f"it took more than {timeout} s"
        finally:
            with self.lock:
                self.running.discard(p)

    def end(self, p):
        """both.py says what it did when it's asked to end. Whatever is left after that is killed."""
        with contextlib.suppress(ProcessLookupError):
            p.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(20)
            os.killpg(p.pid, signal.SIGKILL)

    def stop(self, *_):
        self.is_over = True
        for p in list(self.running):
            threading.Thread(target=self.end, args=(p,)).start()


def look_at(children, folder, program, tables_check, words):
    """The problems that both.py finds, and everything it said. None if it didn't get to the end."""
    code, out, err = children.run([sys.executable, HERE / "both.py", "--program", program, "--tables-check", tables_check, *words], 900,
                                  env={**os.environ, "CHECK_FOLDER": str(folder)})
    found = [part.split("\n")[0] for part in re.split(r"^PROBLEM  ", out, flags=re.M)[1:]]
    is_done = code == 0 and "Every promise was kept." in out or code == 1 and found
    return found if is_done else None, (out + err)[-900:]


def plant(folders, children, right_ones, mistake, tables_check):
    """What went wrong with trying it, and what both.py said."""
    _, changes, words, brings = mistake
    trouble = right_ones[words].result()
    if trouble:
        return f"the server without any mistake doesn't pass this, so it shows nothing: {trouble}", ""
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
        found, said = look_at(children, folder, program, tables_check, words)
        if found is None:
            return f"both.py didn't get to the end: {said}", ""
        fitting = [line for line in found if re.search(brings, line)]
        if not fitting:
            return f"both.py didn't notice: {said}" if not found else f"both.py found something else, and not {brings}: {found[0][:600]}", ""
        return "", f"{len(fitting)} of {len(found)} problems fit, and the first is {fitting[0][:330]}"
    except InterruptedError:
        return "it was stopped", ""
    finally:
        for name, code in before.items():
            (folder / name).write_text(code)
        folders.put(folder)


def passes(children, folder, program, tables_check, words):
    """What's wrong with the server that has no mistake in it, if anything."""
    try:
        found, said = look_at(children, folder, program, tables_check, words)
    except InterruptedError:
        return "it was stopped"
    return None if found == [] else said


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description")
    options.add_argument("--at-once", type=int, default=2)
    options.add_argument("--program", help="the server without a mistake, or it's built first")
    options.add_argument("--tables-check", help="hemolith/tables-check, or it's built first")
    given = options.parse_args()
    chosen = [m for m in MISTAKES if given.only in m[0]]
    if not chosen:
        options.error("no mistake has these words")
    problems, children = 0, Children()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, children.stop)
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        base = Path(base).resolve()
        for name in ("checker", "right"):
            (base / name).mkdir()
        tables_check = Path(given.tables_check or build(into=base / "checker", entry="hemolith.tables_check.main")).resolve()
        program = Path(given.program or build(into=base / "right")).resolve()
        # The next build in the same folder takes a third of the time, because Blood keeps what hasn't changed.
        folders = queue.Queue()
        for i in range(given.at_once):
            folders.put(copy_workspace(WORKSPACE, base / f"workspace-{i}"))
        # These are handed in first, so whoever waits for one never keeps it from starting.
        right_ones = {words: pool.submit(passes, children, base / "right", program, tables_check, words) for words in {m[2]: 0 for m in chosen}}
        for mistake, (trouble, noticed) in zip(chosen, pool.map(lambda m: plant(folders, children, right_ones, m, tables_check), chosen)):
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
    if children.is_over:
        sys.exit("It was stopped.")
    if problems:
        sys.exit(f"{problems} of {len(chosen)} mistakes weren't noticed")
    print(f"All {len(chosen)} mistakes were noticed, and the server without them passes.")


if __name__ == "__main__":
    main()
