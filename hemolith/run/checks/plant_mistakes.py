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
     "    if r.took_a_chance { .Some(Manner", "    if r.took_a_chance && r.states.is_empty() { .Some(Manner"),
    ("only running out of work makes a request start over", "turns.blood",
     "why.kind is .WorkLimit | .MemoryLimit ||", "why.kind is .WorkLimit ||"),
    ("a request that starts over gives up everything at once", "turns.blood",
     "    if r.took_batches { return .Some(Manner { allowed: r.allowed, batches: false }) }", "    if r.took_batches { return .Some(Manner { allowed: .OnlyPlainly, batches: false }) }"),
    ("a request only starts over once", "turns.blood",
     "    if r.took_a_chance { .Some(Manner", "    if r.took_a_chance && r.batches { .Some(Manner"),
    ("a read that runs short is refused", "run.blood",
     "            .Some(other) => try_read(ready, limits, stop, other)?,\n            .None => fail e,", "            _ => fail e,"),
    ("a read that starts over has no time limit any more", "run.blood",
     "try_read(ready, limits, stop, other)?", "try_read(ready, Limits { until: .None, ..limits }, stop, other)?"),
    ("a read that starts over can't be stopped any more", "run.blood",
     "try_read(ready, limits, stop, other)?", "try_read(ready, limits, .None, other)?"),
    ("a change that runs short is refused", "run.blood",
     "            next = other\n            fail e\n", "            fail e\n"),
    ("a write with an ID that runs short is refused for good", "run.blood",
     "            if other.is_some() {\n", "            if other.is_some() && key.fingerprint.len() == 0 {\n"),
    ("a write with an ID keeps the changes of the run that fell short", "run.blood",
     "            if other.is_some() {\n                give_up(true)?\n", "            if other.is_some() {\n"),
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
     "    if r.allowed is .OnlyPlainly { if way", "    if false { if way"),
    ("the start of an order beats a better index, even the second time", "choose.blood",
     "let plain = along_index(c.plan, t, known, on, link, any_order())", "let plain = Way.All"),
    ("a write that starts over ignores a copy that got there first", "run.blood",
     "        .Ok(other) => {\n            give_up(true)?", "        .Ok(other) if !(manner.allowed is .OnlyPlainly) => {\n            give_up(true)?"),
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
     "        r.adders.clear()\n        r.counts.clear()\n        empty_held(mut r.keys)\n    }\n    fail", "    }\n    fail"),
    ("a list that's cut off while it's packed takes the ones before it along", "keeper.blood",
     "    put_held(mut r, place, move h)\n    let cells = result?", "    if result.is_ok() { put_held(mut r, place, move h) }\n    let cells = result?"),
    ("a plan starts from a table that the login can't read", "lead.blood",
     "!has_number(c.readable, target)", "hides(q, target)"),
    ("walking along the links that two rows share costs nothing", "between.blood",
     "            pay_for_bytes(mut r, times.saturating_mul(8))?\n", ""),
    ("two rows whose numbers land on the same slot are counted as one", "tally.blood",
     "        if t.found[i].row == row {", "        if t.found[i].row == row || t.found.len() > 40 {"),
    ("the first row is lost when there's no more room to count", "tally.blood",
     "for i in 0..t.found.len() {\n        let at = tally_slot", "for i in 1..t.found.len() {\n        let at = tally_slot"),
    ("any total is taken for a number of rows", "tally.blood",
     "if !(p.totals[t.to_u64()].what is .CountRows) || p.totals[t.to_u64()].distinct { return .None }", "if p.totals[t.to_u64()].distinct { return .None }"),
    ("routes are counted before a filter has seen them", "tally.blood",
     "    if r.routes.tests.len() != l.rest.len() { return .None }\n", ""),
    ("routes are counted by the wrong end", "tally.blood",
     "let by_start = part is .Start", "let by_start = part is .End"),
    ("a group is dropped when its count only ties with the last one wanted", "tally.blood",
     "if descending { count < least }", "if descending { count <= least }"),
    ("a group that comes too late can't refuse the request in having", "select.blood",
     "s.gathers && (s.having is .None || s.safe_having)", "s.gathers"),
    ("having is asked late even if it can refuse", "reads.blood",
     "{ is_safe(c.plan, wish, c.changed) } else { false }", "{ true } else { false }"),
    ("a filter that can't be checked by number is passed over, and the ones after it go first", "walks.blood",
     "let .Compare { op, left, right } = p.nodes[l.rest[i].to_u64()].op else { return }", "let .Compare { op, left, right } = p.nodes[l.rest[i].to_u64()].op else { continue }"),
    ("a route that's kept gets another one's number of steps", "walks.blood",
     "                b.at.hops[kept] = b.at.hops[j]\n", ""),
    ("a batch of routes with none to keep ends the walk", "walks.blood",
     "        if r.routes.count > 0 { return true }", "        return r.routes.count > 0"),
    ("nobody notices that a request asks for the last link of a route", "ready.blood",
     "if part is .First | .Last { return true }", "if part is .First { return true }"),
    ("a filter on the start of a route is held against its end", "walks.blood",
     "let number = if rule.of_start { b.at.starts[j] } else { b.at.ends[j] }", "let number = b.at.ends[j]"),
    ("a link is used twice by one route when only the ends are wanted", "../graph/paths.blood",
     "if place < count && links[place] == used { count = place }", ""),
    ("only the links before one that's used already are tried", "../graph/paths.blood",
     "        at += count + 1\n", "        at = to\n"),
    ("a row that isn't wanted at the end of a route is counted", "tally.blood",
     "        if is_out { continue }\n", ""),
    ("having is only asked once a group has been put in order", "select.blood",
     ("            if !is_group_wanted(p, mut r, s)? { continue }\n", "                .Wanted => {},\n"),
     ("", "                .Wanted => if !is_group_wanted(p, mut r, s)? { continue },\n")),
    ("leaving out routes by their numbers costs nothing", "walks.blood",
     "            pay_for_bytes(mut r, compared * BYTES_PER_PART)?\n", "            let _ = compared\n"),
    ("only the first test of a route is paid for", "walks.blood",
     "        compared += b.count\n", "        compared = b.count\n"),
    ("leaving out groups by their numbers costs nothing", "tally.blood",
     "            pay_for_bytes(mut r, BYTES_PER_PART)?\n            is_out", "            is_out"),
    ("what counting took stays counted as memory", "tally.blood",
     "    let_go(mut r, t.found.len() * TALLIED_BYTES + left_out.len() * std.mem.size_of<EndTest>())\n", ""),
    ("how many routes each group has isn't counted as memory", "runner.blood",
     " + r.counts.len() * std.mem.size_of<u64>()", ""),
    ("a request that counts routes doesn't start over when that ran out of something", "walks.blood",
     "    if !r.routes.whole { r.took_batches = true }\n", ""),
    ("starting over doesn't go through routes one by one", "walks.blood",
     "!r.batches || r.reads_steps", "!r.shortcuts || r.reads_steps"),
    ("routes are counted though they come one by one", "tally.blood",
     "    if r.routes.whole || r.changed", "    if !r.shortcuts || r.changed"),
    ("any number of rows is looked up before a walk", "walks.blood",
     " || l.rest.len() > MOST_END_TESTS", ""),
    ("nothing can stop the looking up before a walk", "walks.blood",
     "        check_time(mut r, 1)?\n        // No row", "        // No row"),
    ("a route that leads to a row again counts twice", "tally.blood",
     "            t.found[i].count += 1", "            t.found[i].count += 2"),
    ("the rows that a walk leaves out are free", "walks.blood",
     " + b.tests.len() * std.mem.size_of<EndTest>() }", " }"),
    ("the rows that a count leaves out are free", "tally.blood",
     "        hold_other(mut r, left_out.len() * std.mem.size_of<EndTest>())?\n", ""),
    ("a walk that stops part way leaves ends without starts", "../graph/graph.blood",
     "            into.starts.truncate(into.hops.len())\n            into.ends.truncate(into.hops.len())\n", ""),
    ("a filter on the other end of a route is tried on the groups", "tally.blood",
     "x => x.of_start == by_start", "_ => true"),
    ("when only the ends are wanted, the walk ends after the first link that's used already", "../graph/paths.blood",
     "        if far.len() > before { return far.len() - before }", "        return far.len() - before"),
    ("a plan starts from the first table of a reference to several", "lead.blood",
     "        if !points_one_way(c.plan, field) || !has_number(c.readable, target) { continue }", "        if !has_number(c.readable, target) { continue }"),
    ("the tables that a login can't read aren't put in order", "ready.blood",
     "    r.unseen.sort()\n", ""),
    ("planning a shortcut counts toward what checking can take", "choose.blood",
     "    if c.leads > 0 {\n        take_lead(mut c, units)?\n        return\n    }\n", ""),
    ("planning a shortcut goes through any number of indexes", "choose.blood",
     "        take_lead(mut c, units)?\n        return\n", "        return\n"),
    ("planning a shortcut goes through any number of filters", "lead.blood",
     "c.lead_effort = c.lead_effort.saturating_add(units)", "c.lead_effort = std.num.min(c.lead_effort + units, MOST_LEAD_EFFORT - 1)"),
    ("finding the last of the wanted rows can't be cut short", "keeper.blood",
     "    let cost = new_sort_cost(r)\n    for i in 1..k.count {", "    let cost = SortCost { most: std.u64.MAX, cutoff: Cutoff {}, ..new_sort_cost(r) }\n    for i in 1..k.count {"),
]

# The tests that have to notice. Most mistakes show in what a request says.
# A mistake can make a test go on for ever. Stopping at the first one that fails keeps that to one time limit.
TESTS = ("blood", "test", "hemolith.run", "hemolith.graph", "-x", "-k", "shortcuts:", "-k", "a walk that stops part way")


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
    changed = text
    for right, wrong in [(now, broken)] if isinstance(now, str) else zip(now, broken, strict=True):
        if text.count(right) != 1:
            return False, f"its code is in {name} {text.count(right)} times"
        changed = changed.replace(right, wrong)
    path.write_text(changed)
    try:
        by = []
        code, said = run(folder, 400, *TESTS)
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
    code, said = run(top / "copy0", 400, *TESTS)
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
