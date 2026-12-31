#!/usr/bin/env python3
"""Plants one mistake at a time in the shortcuts of hemolith.run, and checks that something notices.

Nearly every mistake makes a shortcut lose a row that it should keep, or answer a request that should be refused. Each goes into a copy
of the workspace, so nothing here changes your files. The tests named "shortcuts:" go first. The random requests of `shortcuts.py` only
run for a mistake that those miss, or for all of them with --random.

It fails if a mistake's code isn't there any more, or the broken code doesn't compile, or nothing notices.

    python3 hemolith/run/checks/plant_mistakes.py [--only WORDS]... [--at-once N] [--random] [--in FOLDER]
"""

import argparse
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
PACKAGE = Path("hemolith/run")

# What goes wrong, the file, the code as it is, and the broken version.
MISTAKES = [
    ("a row that has been deleted is still found where it was", "runner.blood",
     "    for i in 0..r.spots.len() { r.spots[i] = EMPTY_SPOT }\n", ""),
    ("a walk stops one step early", "walks.blood",
     "let last = if found.hops[i].included { n } else { n.saturating_sub(1) }", "let last = n.saturating_sub(1)"),
    ("a row that isn't there is taken for the first one", "evaluate.blood",
     "let number = row_number(mut r, to)? ?? 0", "let number = row_number(mut r, to)? ?? 1"),
    ("a walk forgets a condition on the end it doesn't pin", "choose.blood",
     "            if few_ends || !few_starts {\n                r.ends = ends\n                for f in about_end { settled.push(f) }\n            }\n",
     "            if few_ends || !few_starts { r.ends = ends }\n            for f in about_end { settled.push(f) }\n"),
    ("only the first few of two rows' links are looked at", "between.blood",
     "        if !more { return .Some(count) }", "        return .Some(count)"),
    ("the links that are kept aren't put in order", "between.blood",
     "    if !more { s.near.others.sort_unstable() }\n", ""),
    ("links are kept for the wrong row", "between.blood",
     "    if near.row == here || near.row == there { return near.row }", "    if near.row != 0 { return if near.row == here { here } else { there } }"),
    ("a pair is only looked for one way round", "between.blood",
     "    if std.bytes.cmp(one, two) is .Greater { std.mem.swap(mut one, mut two) }\n", ""),
    ("a missing ID stops the filters after it from being asked", "between.blood",
     "    if other is .Missing { return l.all_safe }", "    if other is .Missing { return true }"),
    ("the one row of a small table isn't checked", "between.blood",
     "    r.states[n.to_u64()].coming = .ScanFor(field)\n", ""),
    ("a row that ties on the first key is dropped", "keeper.blood",
     "if o is .Greater { return if i < leading { .Past } else { .Unwanted } }", "if !(o is .Less) { return if i < leading { .Past } else { .Unwanted } }"),
    ("the best row so far is taken for the worst", "keeper.blood",
     "if o is .Greater { worst", "if o is .Less { worst"),
    ("a column that can be refused is left for later", "choose.blood",
     "    for i in 0..columns.len() { if !is_safe(p, columns[i], changed) { return false } }\n    for i in 0..order.len() {\n        let node = order[i].value\n",
     "    for i in 0..order.len() {\n        let node = order[i].value\n"),
    ("an index is trusted for one key more than it gives", "choose.blood",
     "            way.leading = leading\n            way.backwards = backwards\n            score += ONE_FIELD / 8", "            way.leading = leading + 1\n            way.backwards = backwards\n            score += ONE_FIELD / 8"),
    ("an index that's no help ends the request", "loops.blood",
     "priv fn gave_up(r: Runner, n: u32) -> bool { r.states[n.to_u64()].gave_up }", "priv fn gave_up(r: Runner, n: u32) -> bool { r.states[n.to_u64()].gave_up && r.states.is_empty() }"),
    ("the last row that something leads to is lost", "lead.blood",
     "    for i in 0..sorted.len() { if i == 0", "    for i in 0..sorted.len().saturating_sub(1) { if i == 0"),
    ("a row that two things lead to comes twice", "lead.blood",
     "{ if i == 0 || sorted[i] != sorted[i - 1] { s.numbers.add(sorted[i]) } }", "{ s.numbers.add(sorted[i]) }"),
    ("too many rows to start from, and the rest are lost", "lead.blood",
     "            r.other_bytes = held\n            return false\n", "            r.other_bytes = held\n            break\n"),
    ("too many lists to go through, and the rest are lost", "lead.blood",
     "        if r.states[i].members.len() > most { return false }", "        if r.states[i].members.len() > most { break }"),
    ("only the first list is read", "lead.blood",
     "    if !(r.states[n.to_u64()].led is .ByEach) { return false }", "    if true { return false }"),
    ("a list that's in order is taken for all of them", "loops.blood",
     "    if r.states[n.to_u64()].led is .ByEach { return (false, w.leading) }\n", ""),
    ("links between two rows cost nothing", "between.blood",
     "        r.states[i].numbers.reset(0)\n        pay_for(mut r, got)?\n", "        r.states[i].numbers.reset(0)\n"),
    ("the links that are kept cost nothing", "between.blood",
     "            count_buffers(mut r, n)?\n            pay_for(mut r, got)?\n", "            count_buffers(mut r, n)?\n"),
    ("a limit of 0 ends it though a later row can refuse", "keeper.blood",
     "    if k.most == 0 { return .Unwanted }", "    if k.most == 0 { return .Past }"),
    ("an order is planned though a later row can refuse", "choose.blood",
     "limited: wanted.limited && all_safe,", "limited: wanted.limited,"),
    ("a field of this row is taken for the row it points at", "choose.blood",
     "if same_field(c.plan, field, wanted) { .Row(level) } else { return .None }", ".Row(level)"),
    ("a filter that can be refused is skipped", "lead.blood",
     "        if !safe[i] || c.lead_effort >= MOST_LEAD_EFFORT { return .None }\n", "        if !safe[i] { continue }\n"),
    ("asking for no rows hides a total that's too big", "reads.blood",
     "&& columns_safe && !hides_total", "&& columns_safe"),
    ("a request that runs short is refused, and never starts over", "turns.blood",
     "r.took_a_chance && if r.problem", "r.took_a_chance && r.states.is_empty() && if r.problem"),
    ("only running out of work makes a request start over", "turns.blood",
     "why.kind is .WorkLimit | .MemoryLimit ||", "why.kind is .WorkLimit ||"),
    ("a read that starts over tries both ways again", "run.blood",
     "    read_once(ready, limits, stop, .OnlyPlainly, mut is_short)?", "    read_once(ready, limits, stop, ready.allowed, mut is_short)?"),
    ("a change that starts over tries both ways again", "run.blood",
     "    change_as(ready, limits, stop, encode, .OnlyPlainly, mut is_short)?", "    change_as(ready, limits, stop, encode, ready.allowed, mut is_short)?"),
    ("a change that runs short is refused", "run.blood",
     "            is_short = ran_out\n", ""),
    ("a write with an ID that runs short is refused for good", "run.blood",
     "            if ran_out {\n", "            if ran_out && key.fingerprint.len() == 0 {\n"),
    ("a write with an ID keeps the changes of the run that fell short", "run.blood",
     "            if ran_out {\n                give_up(true)?\n", "            if ran_out {\n"),
    ("a turn that's lost isn't paid for", "turns.blood",
     "    r.work_left = t.left - (t.given - std.num.min(t.given, r.work_left))\n", "    r.work_left = t.left\n"),
    ("a turn that runs out ends the request", "turns.blood",
     "no_work && t.given < t.left || no_memory && led\n", "no_memory && led\n"),
    ("a turn that had everything that was left is taken for a lost one", "turns.blood",
     "no_work && t.given < t.left || no_memory", "no_work && t.given <= t.left || no_memory"),
    ("what a lost turn was working on stays", "turns.blood",
     "    release(mut r, t.from)\n", ""),
    ("a lost turn's memory stays counted", "turns.blood",
     "    r.other_bytes = t.from.other\n", ""),
    ("the loops that led to a lost one stay as they were", "turns.blood",
     "            .Lead(x) => n = x.from,\n            .Each(x) => n = x.from,\n            _ => break,\n        }\n    }\n    while", "            _ => break,\n        }\n    }\n    while"),
    ("the start of an order gets a request refused", "loops.blood",
     "    if w.plain != NOTHING { r.took_a_chance = true }\n", ""),
    ("a request that starts over still goes by the start of an order", "lead.blood",
     "    if !(r.allowed is .OnlyPlainly) { return way }\n", "    if true { return way }\n"),
    ("the start of an order beats a better index, even the second time", "choose.blood",
     "let plain = along_index(c.plan, t, known, on, link, any_order())", "let plain = Way.All"),
    ("a write that starts over ignores a copy that got there first", "run.blood",
     "        .Ok(other) => {\n            give_up(true)?", "        .Ok(other) if !(allowed is .OnlyPlainly) => {\n            give_up(true)?"),
    ("a reference to another table is taken for damage", "lead.blood",
     ".Ref(to) if to.table == table => row_number", ".Ref(to) => row_number"),
    ("the first list that's kept loses its place when the rest are packed", "keeper.blood",
     "if at.first < from.items || at.count == 0", "if at.first <= from.items || at.count == 0"),
    ("rows that a sort has dropped stay counted", "keeper.blood",
     "    let_go(mut r, (k.count - rows.len()) * k.stride * std.mem.size_of<Cell>())\n", ""),
    ("only the shortcut gets a longer turn", "turns.blood",
     "begin_turn(mut r, mut t, if led { .Plainly } else { .ByLead })", "begin_turn(mut r, mut t, .ByLead)"),
    ("only the plain way gets a longer turn", "turns.blood",
     "begin_turn(mut r, mut t, if led { .Plainly } else { .ByLead })", "begin_turn(mut r, mut t, .Plainly)"),
    ("the groups of a lost turn stay", "select.blood",
     "        r.adders.clear()\n        empty_held(mut r.keys)\n    }\n    fail", "    }\n    fail"),
    ("a list that's cut off while it's packed takes the ones before it along", "keeper.blood",
     "    put_held(mut r, place, move h)\n    let cells = result?", "    if result.is_ok() { put_held(mut r, place, move h) }\n    let cells = result?"),
    ("a plan starts from a table that the login can't read", "lead.blood",
     "!has_number(c.readable, target)", "hides(q, target)"),
    ("walking along the links that two rows share costs nothing", "between.blood",
     "            pay_for_bytes(mut r, times.saturating_mul(8))?\n", ""),
    ("planning a shortcut counts toward what checking can take", "choose.blood",
     "    if c.leads > 0 {\n        take_lead(mut c, units)?\n        return\n    }\n", ""),
    ("planning a shortcut goes through any number of indexes", "choose.blood",
     "        take_lead(mut c, units)?\n        return\n", "        return\n"),
    ("planning a shortcut goes through any number of filters", "lead.blood",
     "c.lead_effort = c.lead_effort.saturating_add(units)", "c.lead_effort = std.num.min(c.lead_effort + units, MOST_LEAD_EFFORT - 1)"),
    # In order of ID
    ("the next batch starts with the last row of the one before", "loops.blood",
     "{ s.ids.from = next }", "{ s.ids.from = if next == last { next } else { last } }"),
    ("the next batch leaves out a row", "loops.blood",
     "{ s.ids.from = next }", "{ s.ids.from = next_id(next) ?? next }"),
    ("going down, the next batch starts with the last row of the one before", "loops.blood",
     "s.ids.to = .Some(last)", "s.ids.to = next_id(last)"),
    ("a page can start at the row that it should start after", "loops.blood",
     "if first is .Some(id) { ids.from = id }", "if first.is_some() { ids.from = to.id }"),
    ("a page starts after the row that it should start at", "loops.blood",
     "let first: Option<std.Uuid> = if edge.included { .Some(to.id) } else { next_id(to.id) }", "let first = next_id(to.id)"),
    ("a page leaves out the row that it should end with", "loops.blood",
     "ids.to = if edge.included { next_id(to.id) } else { .Some(to.id) }", "ids.to = .Some(to.id)"),
    ("order by id desc goes up", "choose.blood",
     "by_id: .Some(order[i].descending) }", "by_id: .Some(false) }"),
    ("something to sort by after the ID can't refuse the request any more", "choose.blood",
     "keys.is_empty() && can_stop && lazy =>", "keys.is_empty() && can_stop =>"),
    ("an ID that comes after another key is taken for the first", "choose.blood",
     "l == level && keys.is_empty() && can_stop && lazy =>", "l == level && can_stop && lazy =>"),
    ("the order of ID beats an index on what a filter asks for", "choose.blood",
     "    if way is .All && wanted.limited && wanted.by_id", "    if wanted.limited && wanted.by_id"),
    ("it never gives up on the order of ID", "loops.blood",
     "        .InOrder(_) => if !(coming is .InOrder) { return },\n", "        .InOrder(_) => return,\n"),
    ("the order of ID gets a request refused", "loops.blood",
     "    r.took_a_chance = true\n    let ids = EVERY_ID\n", "    let ids = EVERY_ID\n"),
    ("a request that starts over still goes by the order of ID", "lead.blood",
     ".InOrder(w) => w.plain, _", ".InOrder(_) => NOTHING, _"),
    ("rows in order of ID are sorted again", "loops.blood",
     "    if way is .InOrder(_) { return (true, 0) }\n", ""),
    ("a new row isn't in the order of ID", "memory_rows.blood",
     "    if !was_here && !bytes.is_empty() { mem_add_entry", "    if false { mem_add_entry"),
    ("finding the last of the wanted rows can't be cut short", "keeper.blood",
     "    let cost = new_sort_cost(r)\n    for i in 1..k.count {", "    let cost = SortCost { most: std.u64.MAX, cutoff: Cutoff {}, ..new_sort_cost(r) }\n    for i in 1..k.count {"),
]


def run(folder, seconds, *command):
    env = dict(os.environ, BLOOD_JOBS=os.environ.get("BLOOD_JOBS", "4"), BLOOD_TEST_TIMEOUT_MS="60000")
    try:
        done = subprocess.run(command, cwd=folder, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=seconds)
        return done.returncode, done.stdout
    except subprocess.TimeoutExpired as e:
        return None, (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else e.stdout or ""


def fresh_copy(folder):
    shutil.rmtree(folder / "hemolith", ignore_errors=True)
    shutil.copytree(WORKSPACE, folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", ".blood", "__pycache__", ".planning"))


def try_one(folder, mistake, always_random):
    what, name, now, broken = mistake
    path = folder / PACKAGE / name
    text = path.read_text()
    if text.count(now) != 1:
        return False, f"its code is in {name} {text.count(now)} times"
    path.write_text(text.replace(now, broken))
    try:
        by = []
        code, said = run(folder, 400, "blood", "test", "hemolith.run", "-k", "shortcuts:")
        if code is None:
            return False, "the tests took too long"
        if "executed=" not in said or "executed=0" in said:
            return False, "it doesn't compile: " + "\n".join(said.splitlines()[:6])
        if code != 0:
            failed = [line.split(" (depth")[0].split("shortcuts: ")[-1] for line, after in zip(said.splitlines(), said.splitlines()[1:]) if after.startswith("  fail")]
            by.append("the test “" + "” and “".join(failed) + "”" if failed else "a test")
        if not by or always_random:
            code, said = run(folder, 240, "blood", "build", "hemolith.conform.main", "--release", "-o", "./planted")
            if code != 0:
                return False, "it doesn't build"
            code, said = run(folder, 100, sys.executable, str(folder / PACKAGE / "checks/shortcuts.py"), "./planted", "--count", "1000000", "--seconds", "50",
                             "--quick", "--stop-after", "1", "--seed", "7")
            # Only a difference counts. If the check itself broke or never ended, that proves nothing.
            if code == 1 and "\nFirst: " in "\n" + said:
                by.append("the random requests")
            elif code != 0:
                return False, "the random requests " + ("never ended" if code is None else f"broke: {said[-300:]}")
        return bool(by), " and ".join(by) or "nothing noticed"
    finally:
        path.write_text(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--at-once", type=int, default=3)
    parser.add_argument("--random", action="store_true")
    parser.add_argument("--in", dest="where", help="keep the copies here, so the next run builds faster")
    options = parser.parse_args()
    chosen = [m for m in MISTAKES if not options.only or any(w in m[0] for w in options.only)]
    top = Path(options.where) if options.where else Path(tempfile.mkdtemp(prefix="hemolith-planted-"))
    free, began, missed = queue.Queue(), time.time(), []
    for n in range(min(options.at_once, len(chosen))):
        folder = top / f"copy{n}"
        folder.mkdir(parents=True, exist_ok=True)
        fresh_copy(folder)
        free.put(folder)

    # If the tests fail anyway, a mistake that they notice proves nothing.
    code, said = run(top / "copy0", 400, "blood", "test", "hemolith.run", "-k", "shortcuts:")
    if code != 0:
        print("The tests fail, or took too long, before anything is broken:\n" + said[-3000:])
        return 1

    def one(mistake):
        folder = free.get()
        try:
            return try_one(folder, mistake, options.random)
        finally:
            free.put(folder)
    try:
        with ThreadPoolExecutor(options.at_once) as pool:
            for mistake, (noticed, how) in zip(chosen, pool.map(one, chosen)):
                print(f"{'ok    ' if noticed else 'MISSED'} {mistake[0]}: {how}", flush=True)
                if not noticed:
                    missed.append(mistake[0])
    finally:
        if not options.where:
            shutil.rmtree(top, ignore_errors=True)
    print(f"{len(chosen) - len(missed)} of {len(chosen)} noticed, in {time.time() - began:.0f} s")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
