#!/usr/bin/env python3
"""Plants one mistake at a time in the server and checks that something here notices.

Each goes into a copy of the workspace of its own, so nothing here changes your files. It fails if a mistake's code isn't there
any more, if the broken code doesn't compile, or if the check doesn't notice.

Usage: plant_mistakes.py [--only WORDS] [--at-once 2]
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from real import WORKSPACE, build

HERE = Path(__file__).resolve().parent
E, P, S, L = "hemolith/engine/", "hemolith/program/", "hemolith/store/", "hemolith/log/"
KILL = ("kill.py", "--seconds", "20", "--seed", "7")
PLUG, FAIL = (*KILL, "--plug"), (*KILL, "--fail")

# What goes wrong, the file, the code as it is, the broken version, and the check that has to notice.
MISTAKES = [
    ("a write is answered before it's in the log", S + "write.blood",
     "    if (try log.wait(logged)).is_err() {", "    if logged % 2 == 0 && (try log.wait(logged)).is_err() {", KILL),
    ("the log is written and not flushed", L + "log.blood",
     "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ let _ = fd; let _ = save_mode(std.os.linux()); if false { std.sys.Fs.sync(fd, .Stable)? } }", PLUG),
    ("a failed flush counts as a good one", L + "log.blood",
     "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ std.sys.Fs.sync(fd, save_mode(std.os.linux())) ?? () }", FAIL),
    ("a database that stopped is never opened again", E + "keep.blood",
     "if is_removed { e.delete_files(number) } else { e.open_place(number) }", "if is_removed { e.delete_files(number) }", FAIL),
    ("a write's ID is forgotten", E + "answer.blood",
     "hemolith.run.WriteKey { id: once.id,", "hemolith.run.WriteKey { id: std.Uuid.v7() ?? once.id,", KILL),
    ("a write without an ID happens twice", E + "answer.blood",
     "    let done = match move (try hemolith.run.change_request(q,",
     "    if !asked.restructures { let _ = try hemolith.run.change_request(q, mut known, { need => may(asked, need) }) }\n    let done = match move (try hemolith.run.change_request(q,", KILL),
    ("SIGTERM can reach a thread that isn't waiting for it", P + "program.blood",
     ("    let ready = try hemolith.server.get_ready(settings)\n    let signals = match move ready {\n        .Ok(signals) => signals,\n        .Err(why) => {\n            std.sync.Shared.release_with(move shared) { move e => e.close() }\n            fail Failed { text: why.message.clone() }\n        },\n    }\n",
      "    std.sys.Signals.close(move signals) ?? ()\n"), ("", ""), KILL),
]


def copy_workspace(folder):
    folder.mkdir()
    for f in ("workspace.blood", "package.lock"):
        shutil.copy(WORKSPACE / f, folder)
    shutil.copytree(WORKSPACE / "hemolith", folder / "hemolith", ignore=shutil.ignore_patterns("__pycache__"))
    return folder


def plant(base, number, mistake):
    """What went wrong with trying it, and what the check said."""
    _, file, old, new, (script, *words) = mistake
    folder = copy_workspace(base / f"mistake-{number}")
    try:
        code = (folder / file).read_text()
        for before, after in [(old, new)] if isinstance(old, str) else zip(old, new, strict=True):
            if code.count(before) != 1:
                return f"this code is there {code.count(before)} times: {before.strip()}", ""
            code = code.replace(before, after)
        (folder / file).write_text(code)
        try:
            program = build(folder, folder)
        except SystemExit as e:
            return str(e)[-1500:], ""
        ran = subprocess.run([sys.executable, HERE / script, "--program", program, *words], capture_output=True, text=True, timeout=300,
                             env={**os.environ, "CHECK_FOLDER": str(folder)})
        found = [line for line in ran.stdout.splitlines() if line.startswith("PROBLEM")]
        if ran.returncode == 0 or not found:
            return f"{script} didn't notice: {(ran.stdout + ran.stderr)[-600:]}", ""
        return "", found[0][:220]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description")
    options.add_argument("--at-once", type=int, default=2)
    given = options.parse_args()
    chosen = [m for m in MISTAKES if given.only in m[0]]
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        for mistake, (trouble, noticed) in zip(chosen, pool.map(lambda job: plant(Path(base), *job), enumerate(chosen))):
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
    if problems or not chosen:
        sys.exit(f"{problems} of {len(chosen)} mistakes weren't noticed")
    print(f"All {len(chosen)} mistakes were noticed.")


if __name__ == "__main__":
    main()
