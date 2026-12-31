#!/usr/bin/env python3
"""Plants one mistake at a time in Hemolith, and checks that histories.py notices it, and for the right reason.

    python3 hemolith/program/checks/history_mistakes.py [--only WORDS] [--at-once 4] [--programs FOLDER]

Each mistake goes in a copy of the workspace of its own, so nothing here changes your files. It fails if a mistake's code isn't there
exactly once, if the broken code doesn't compile, or if the check doesn't say exactly what it has to. Hemolith as it is also gets a run
with each set of settings that the mistakes use, and has to pass. Without that, a failed run would prove nothing.

With --programs, the servers are kept in that folder and used again, because building takes far longer than checking. Each is under a
hash of everything it was built from, so one that doesn't match the source any more is never used.
"""

import argparse
import collections
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plant_mistakes import copy_workspace
from real import WORKSPACE, build
from ending import run_with_limit  # After real.py, which says where that is.

HERE = Path(__file__).resolve().parent
S, T, R, E = "hemolith/store/", "hemolith/tables/", "hemolith/run/", "hemolith/engine/"
LISTS, LEDGER = ("--only", "lists"), ("--only", "ledger")
CUTS = ("--plug", "--kills", "20")  # power cuts, one each second
# A refusal that came too early only shows if the power goes before the flush does, and on a fast disk that is too rare. Slow flushes mean
# fewer transactions, so this takes longer than the rest.
SLOW = ("--slow-ms", "40", "--seconds", "38")

LATE, NONE, WRONG = "an order fits, but not in real time: ", "no order fits: ", "wrong: "
SAVED = (LATE + "a saved write is missing from what was read later", NONE + "a saved write is gone, and another took its place")
SEEN = (LATE + "something that was seen is missing from what was read later", NONE + "something that was seen is gone, and another took its place")
STATE = NONE + "an answer doesn't match the state it's about, in "
REFUSED = 'it got {"code":'  # in the evidence, so the complaint is about a refusal
FLUSH = "    if (try log.wait(logged)).is_err() {"
SETTLE = "    Changes.settle() catch { e => fail nobody_knows(change_error(e, hemolith.schema.Schema.new(), [], NOWHERE), has_id) }\n"
CLASH = "        if rows_with_key(m, plan, mut d, i)?.1 != 0 {"
NOW_AND_THEN = "        if std.sys.Clock.wall().ns / 1_000 % 4 != 0 && rows_with_key(m, plan, mut d, i)?.1 != 0 {"

# `edits` are (the file, the code as it is, the broken version). `words` are how to run the check. One of its complaints has to be one of
# `wanted`, in full. A pair there is a complaint and something that its evidence must have. None may start with anything in `never`.
Mistake = collections.namedtuple("Mistake", "name edits words wanted never", defaults=((),))
MISTAKES = [
    # The writer still waits for the flush. So all that can go is something that somebody else saw.
    Mistake("readers get a write before it's flushed",
            [(S + "write.blood", "    if looked.is_err() { store.stop(); fail Error.Stopped }\n    logged\n",
              "    if looked.is_err() { store.stop(); fail Error.Stopped }\n    if logged >= 40 { store.publish(logged) }\n    logged\n"),
             (S + "write.blood", "    if seen { return }\n", "    if seen && logged < 40 { return }\n")],
            (*LISTS, *CUTS), SEEN, SAVED),
    # After a clean stop the root can say that such a write is safe. Then Hemolith itself sees that its log is too short, and won't open.
    # That's a complaint too, but it isn't the one that's wanted here.
    Mistake("a write is answered before the flush", [(S + "write.blood", FLUSH, "    if logged >= 40 && logged % 2 == 1 { s.store.publish(logged); return }\n" + FLUSH)], (*LISTS, *CUTS), SAVED),
    # Only refusals without an ID. The first answer to a repeat waits in the same place, and if that didn't, a ticket would be gone first.
    # Hemolith waits in three places, at the end of the request, of its layer and of its session, and any one of them is enough.
    # The write that a refusal was based on goes. Either nothing in the ledger explains the refusal, or only what came later does.
    Mistake("a refusal doesn't wait until what it's based on is safe", [(R + "run.blood", SETTLE, "    if has_id {\n" + SETTLE + "    }\n"),
             (T + "layer.blood", "    if (try settle_all(m, mut d[0])) is .Err(_) { d[0].is_unsettled = true }\n", "    if !d[0].unsure.is_empty_linear() { d[0].is_unsettled = true }\n"),
             (T + "layer.blood", "    for w in move write { wait_quietly(s, w.give_up(s, ())) }\n    for u in move unsure { wait_quietly(s, move u) }\n", "    for w in move write { wait_quietly(s, w.give_up(s, ())) }\n    for u in move unsure { u.forget() }\n"),
             (S + "write.blood", "    s.wait_for(logged)?\n    answer\n}\n", "    s.wait_for(logged)?\n    answer\n}\n\npub fn Unsure.forget<T>(move u: Unsure<T>) { let Unsure { .. } = move u }\n")],
            (*LEDGER, *CUTS, *SLOW), tuple((kind, REFUSED) for kind in (LATE + "an answer fits only another time", NONE + "an answer fits no state at all", SAVED[0]))),
    Mistake("a write's ID is forgotten", [(E + "answer.blood", "hemolith.run.WriteKey { id: once.id,", "hemolith.run.WriteKey { id: std.Uuid.v7() ?? once.id,")],
            LISTS, (WRONG + "a repeat got a different answer",)),
    Mistake("a write's ID is forgotten when a database is opened",
            [(T + "record.blood", "                w.put(s, REPLIES, key, a.old) catch { e => fail store_error(e) }\n",
              "                if a.old.is_empty() { w.put(s, REPLIES, key, a.old) catch { e => fail store_error(e) } }\n")],
            LISTS, (WRONG + "a repeat got a different answer", WRONG + "a write happened twice")),
    Mistake("a write is answered before readers can see it", [(S + "write.blood", "    s.store.publish(logged)\n", "    if logged % 3 != 0 { s.store.publish(logged) }\n")],
            (*LISTS, "--kills", "0"), SAVED[:1]),
    # The write that's still being flushed isn't in what the next one starts from. So it's gone, or both are at the same place.
    Mistake("a write starts from what readers see, and not from the newest state",
            [(S + "write.blood", "    let base = s.store.with_desk { mut d => d.newest }\n", "    let base = s.store.shown.with { mut v => v.state }\n")],
            (*LISTS, "--kills", "0"), (NONE + "a lost update, where two writes took the same place", SAVED[1])),
    # The rows come from the writer's newest state, and everything that finds them from the moment that the request began with. While a
    # flush is going on, the first is ahead of the second. It can't be the other way round: then a link points at a row that isn't there
    # yet, and Hemolith itself says "damaged" instead of answering.
    Mistake("a read sees half of a transaction",
            [(S + "session.blood", "    let root = hemolith.pages.find_tree(n.reader, n.state.names, name)?\n",
              "    let names = if name >> 32 == 3 { n.store.with_desk { mut d => d.newest.names } } else { n.state.names }\n    let root = hemolith.pages.find_tree(n.reader, names, name)?\n")],
            (*LISTS, "--kills", "0"), (NONE + "one transaction was seen in part", WRONG + "the table and its links don't agree in one answer", WRONG + "a counter doesn't match its list")),
    Mistake("a link goes in at one end only",
            [(T + "entries.blood", "    let near = pointer_of(p.pointers, slot)\n", "    let near = if number % 7 == 0 && slot % 2 == 0 { 0 } else { pointer_of(p.pointers, slot) }\n")],
            LISTS, (WRONG + "the table and its links don't agree in one answer", NONE + "one transaction was seen in part")),
    Mistake("a unique rule isn't looked at, now and then", [(T + "finish.blood", CLASH, NOW_AND_THEN)], LISTS, (NONE + "two writes got the same name", WRONG + "a name is there twice")),
    Mistake("a unique rule isn't looked at, now and then, with the ledger", [(T + "finish.blood", CLASH, NOW_AND_THEN)], LEDGER, (NONE + "a write went ahead that had to be refused",)),
    # A cascade takes a parent's children and its ties. Whichever is left first is what gets noticed.
    Mistake("a cascade leaves a row behind",
            [(T + "writes.blood", "                    doomed.insert(x, ())\n                }\n                true\n", "                    if x.number % 3 != 0 { doomed.insert(x, ()) }\n                }\n                true\n")],
            LEDGER, (STATE + "the children", STATE + "the ties")),
    Mistake("a deleted parent's loose rows still point at it",
            [(T + "writes.blood", "            if !has_rule(plan, i, .SetNull) { continue }\n", "            if !has_rule(plan, i, .SetNull) || row.number % 3 == 0 { continue }\n")],
            LEDGER, (STATE + "the loose rows",)),
    Mistake("a request checks one version of the structure and reads another",
            [(R + "run.blood", "    look_up(mut known)?\n    let ready = check(q.request, q.text, known, q.params, q.now, may, cutoff_of(q))?\n    read_until(",
              "    if known.schema.tables().len() == 0 { look_up(mut known)? }\n    let ready = check(q.request, q.text, known, q.params, q.now, may, cutoff_of(q))?\n    read_until(")],
            LEDGER, (STATE + "the parents",)),
]


class Programs:
    """Servers that were built here, each under a hash of what it was built from."""

    def __init__(self, base, folder):
        self.base, self.folder, self.lock, self.building = base, folder, threading.Lock(), {}
        self.blood = subprocess.run(["blood", "--version"], capture_output=True, text=True, check=True).stdout

    def hash_of(self, copy):
        said = hashlib.sha256(self.blood.encode())
        for path in sorted(p for p in copy.rglob("*") if p.is_file() and p.suffix in (".blood", ".lock")):
            code = path.read_bytes()
            said.update(f"{path.relative_to(copy)} {len(code)}\n".encode() + code)
        return said.hexdigest()

    def get(self, name, edits):
        """The program with these edits, built if it isn't there. Raises ValueError if an edit doesn't fit the code."""
        copy = copy_workspace(WORKSPACE, self.base / f"{name}-workspace")
        for file, old, new in edits:
            code = (copy / file).read_text()
            if code.count(old) != 1:
                raise ValueError(f"this code is there {code.count(old)} times in {file}: {old.strip()}")
            (copy / file).write_text(code.replace(old, new))
        made_from = self.hash_of(copy)
        with self.lock:
            mine = self.building.setdefault(made_from, threading.Lock())
        program = self.folder / made_from / "server"
        with mine:
            if not program.exists():
                made = build(copy, copy)
                program.parent.mkdir(parents=True, exist_ok=True)
                made.rename(program)
        return program


def complaints(said):
    """Everything that histories.py called a problem, as (its verdict and kind and the start of its evidence, all of it)."""
    found = []
    for line in said.splitlines():
        if line.startswith("PROBLEM  "):
            found.append([line.removeprefix("PROBLEM  "), line])
        elif line.startswith("         ") and found:
            found[-1][1] += "\n" + line
    return found


def is_noticed(mistake, code, said):
    """Whether the check failed because of this mistake: the complaint that says so, or none. The words after a kind start a new sentence."""
    found = complaints(said)
    if not code or any(head.startswith(tuple(kind + "." for kind in mistake.never)) for head, _ in found):
        return None
    wanted = [w if isinstance(w, tuple) else (w, "") for w in mistake.wanted]
    return next((text for head, text in found for kind, words in wanted if head.startswith(kind + ".") and words in text), None)


def run(base, name, program, words):
    folder = base / f"{name}-runs"
    folder.mkdir()
    ran = run_with_limit([sys.executable, HERE / "histories.py", "--program", program, "--seconds", "20", "--seed", "7", *words], 500,
                         env={**os.environ, "CHECK_FOLDER": str(folder)})
    return ran.returncode, ran.stdout + ran.stderr[-600:]


def plant(base, programs, number, mistake):
    """What went wrong with trying it, and what the check said."""
    code, said = run(base, f"mistake-{number}", programs.get(f"mistake-{number}", mistake.edits), mistake.words)
    noticed = is_noticed(mistake, code, said)
    heads = [head[:220] for head, _ in complaints(said)]
    if noticed is None:
        return f"histories.py {' '.join(mistake.words)} didn't say {mistake.wanted}, or said something that this can't do. It said: {heads or said[-1200:]}", ""
    return "", "\n         ".join(dict.fromkeys([noticed.splitlines()[0][9:269], *heads[:3]]))


def leave_alone(base, programs, number, words):
    """The same for Hemolith as it is, which has to pass."""
    code, said = run(base, f"sound-{number}", programs.get(f"sound-{number}", ()), words)
    return (f"nothing was planted, and yet: {said[-2500:]}", "") if code else ("", "\n         ".join(line.strip() for line in said.splitlines() if " transactions from " in line or "went on for" in line))


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description")
    options.add_argument("--at-once", type=int, default=4)
    options.add_argument("--programs", help="where the servers are kept, to use them again")
    given = options.parse_args()
    chosen = [(m.name, plant, i, m) for i, m in enumerate(MISTAKES) if given.only in m.name]
    if not chosen:
        sys.exit("No mistake has those words.")
    settings = dict.fromkeys(m.words for _, _, _, m in chosen)
    jobs = [(f"Hemolith as it is, with {' '.join(words)}", leave_alone, i, words) for i, words in enumerate(settings)] + chosen
    problems = 0
    with tempfile.TemporaryDirectory(prefix="history-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        base = Path(base)
        programs = Programs(base, Path(given.programs or base / "programs").resolve())

        def job(one):
            _, do, number, what = one
            try:
                return do(base, programs, number, what)
            except (Exception, SystemExit) as e:
                return f"trying it broke: {e!r}"[:1500], ""

        for (name, do, _, _), (trouble, said) in zip(jobs, pool.map(job, jobs)):
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  " if do is plant else "passed   ") + name + "\n         " + (trouble or said), flush=True)
    if problems:
        sys.exit(f"{problems} of {len(jobs)} runs didn't come out as they have to")
    print(f"All {len(chosen)} mistakes were noticed, and Hemolith as it is passed with the same {len(settings)} sets of settings.")


if __name__ == "__main__":
    main()
