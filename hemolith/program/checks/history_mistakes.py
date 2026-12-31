#!/usr/bin/env python3
"""Plants one mistake at a time in Hemolith, and checks that histories.py notices it, and for the right reason.

    python3 hemolith/program/checks/history_mistakes.py [--only WORDS] [--at-once 4] [--programs FOLDER]

Each mistake goes in a copy of the workspace of its own, so nothing here changes your files. It fails if a mistake's code isn't there
exactly once, if the broken code doesn't compile, or if the check doesn't say what it has to. With --programs, the broken servers are kept
in that folder and used again, because building takes far longer than checking. Empty it after any change to Hemolith.
"""

import argparse
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plant_mistakes import copy_workspace
from real import build

HERE = Path(__file__).resolve().parent
S, T, R, E = "hemolith/store/", "hemolith/tables/", "hemolith/run/", "hemolith/engine/"
LISTS, LEDGER = ("--only", "lists"), ("--only", "ledger")
CUTS = ("--plug", "--kills", "40")  # power cuts, more than one each second

# What goes wrong, the file, the code as it is, the broken version, how to run the check, and words that one of its complaints must have.
MISTAKES = [
    ("readers get a write before it's flushed", S + "write.blood",
     "    if looked.is_err() { store.stop(); fail Error.Stopped }\n    logged\n", "    if looked.is_err() { store.stop(); fail Error.Stopped }\n    if logged >= 40 { store.publish(logged) }\n    logged\n",
     (*LISTS, *CUTS), "a saved write is missing|no order fits"),
    ("a write is answered before the flush", S + "write.blood",
     "    if (try log.wait(logged)).is_err() {", "    if (logged < 40 || logged % 2 == 0) && (try log.wait(logged)).is_err() {", (*LISTS, *CUTS), "a saved write is missing|no order fits"),
    ("a refusal doesn't wait until what it's based on is safe", S + "write.blood",
     "    s.wait_for(logged)?\n    answer\n", "    let _ = logged\n    answer\n", (*LEDGER, *CUTS), "an answer fits"),
    ("a write's ID is forgotten", E + "answer.blood",
     "hemolith.run.WriteKey { id: once.id,", "hemolith.run.WriteKey { id: std.Uuid.v7() ?? once.id,", LISTS, "a repeat got a different answer"),
    ("a write is answered before readers can see it", S + "write.blood",
     "    s.store.publish(logged)\n", "    if logged % 3 != 0 { s.store.publish(logged) }\n", (*LISTS, "--kills", "0"), "an order fits, but not in real time: a saved write is missing"),
    ("a write starts from what readers see, and not from the newest state", S + "write.blood",
     "    let base = s.store.with_desk { mut d => d.newest }\n", "    let base = s.store.shown.with { mut v => v.state }\n", (*LISTS, "--kills", "0"), "a lost update"),
    ("a link goes in at one end only", T + "entries.blood",
     "    let near = pointer_of(p.pointers, slot)\n", "    let near = if number % 7 == 0 && slot % 2 == 0 { 0 } else { pointer_of(p.pointers, slot) }\n", LISTS, "the table and its links don't agree|one transaction was seen in part"),
    ("a unique rule isn't looked at, now and then", T + "finish.blood",
     "        if rows_with_key(m, plan, mut d, i)?.1 != 0 {", "        if std.sys.Clock.wall().ns / 1_000 % 4 != 0 && rows_with_key(m, plan, mut d, i)?.1 != 0 {", LISTS, "two writes got the same name|a name is there twice"),
    ("a unique rule isn't looked at, now and then, with the ledger", T + "finish.blood",
     "        if rows_with_key(m, plan, mut d, i)?.1 != 0 {", "        if std.sys.Clock.wall().ns / 1_000 % 4 != 0 && rows_with_key(m, plan, mut d, i)?.1 != 0 {", LEDGER, "a write went ahead that had to be refused"),
    ("a cascade leaves a child behind", T + "writes.blood",
     "                    doomed.insert(x, ())\n                }\n                true\n", "                    if x.number % 3 != 0 { doomed.insert(x, ()) }\n                }\n                true\n", LEDGER, "no order fits"),
    ("a deleted parent's loose rows still point at it", T + "writes.blood",
     "            if !has_rule(plan, i, .SetNull) { continue }\n", "            if !has_rule(plan, i, .SetNull) || row.number % 3 == 0 { continue }\n", LEDGER, "no order fits"),
    ("a request checks one version of the structure and reads another", R + "run.blood",
     "    Rows.structure(mut known) catch { e => fail storage_error(e) }\n    let ready = check(q.request, q.text, known, q.params, q.now, may)?\n    read_until(",
     "    if known.schema.tables().len() == 0 { Rows.structure(mut known) catch { e => fail storage_error(e) } }\n    let ready = check(q.request, q.text, known, q.params, q.now, may)?\n    read_until(",
     LEDGER, "an answer doesn't match the state it's about"),
]


BUILDING = [threading.Lock() for _ in MISTAKES]


def plant(base, programs, number, mistake):
    """What went wrong with trying it, and what the check said."""
    name, file, old, new, words, wanted = mistake
    # Two mistakes with the same code share a program.
    first = next(i for i, m in enumerate(MISTAKES) if m[1:4] == mistake[1:4])
    program = programs / f"mistake-{first}" / "server"
    folder = base / f"mistake-{number}"
    folder.mkdir()
    with BUILDING[first]:
        if not program.exists():
            copy = copy_workspace(folder / "workspace")
            code = (copy / file).read_text()
            if code.count(old) != 1:
                return f"this code is there {code.count(old)} times: {old.strip()}", ""
            (copy / file).write_text(code.replace(old, new))
            try:
                made = build(copy, folder)
            except SystemExit as e:
                return str(e)[-1500:], ""
            program.parent.mkdir(parents=True, exist_ok=True)
            made.rename(program)
    runs = folder / "runs"
    runs.mkdir()
    ran = subprocess.run([sys.executable, HERE / "histories.py", "--program", program, "--seconds", "20", "--seed", "7", *words], capture_output=True, text=True, timeout=400,
                         env={**os.environ, "CHECK_FOLDER": str(runs)})
    said = [line for line in ran.stdout.splitlines() if line.startswith("PROBLEM")]
    right = [line for line in said if any(w in line for w in wanted.split("|"))]
    if ran.returncode == 0 or not right:
        return f"histories.py {' '.join(words)} didn't say '{wanted}': {said[:4] or ran.stdout[-900:] + ran.stderr[-300:]}", ""
    return "", "\n         ".join(line[:260] for line in dict.fromkeys([right[0], *said[:3]]))


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description")
    options.add_argument("--at-once", type=int, default=4)
    options.add_argument("--programs", help="where the broken servers are kept, to use them again")
    given = options.parse_args()
    chosen = [(i, m) for i, m in enumerate(MISTAKES) if given.only in m[0]]
    problems = 0
    with tempfile.TemporaryDirectory(prefix="history-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        base = Path(base)
        programs = Path(given.programs or base / "programs").resolve()

        def job(one):
            try:
                return plant(base, programs, *one)
            except Exception as e:
                return f"trying it broke: {e!r}"[:900], ""

        for (_, mistake), (trouble, noticed) in zip(chosen, pool.map(job, chosen)):
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
    if problems or not chosen:
        sys.exit(f"{problems} of {len(chosen)} mistakes weren't noticed")
    print(f"All {len(chosen)} mistakes were noticed.")


if __name__ == "__main__":
    main()
