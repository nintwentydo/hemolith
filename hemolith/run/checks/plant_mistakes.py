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
     "    if r.allowed is .OnlyPlainly { if way", "    if false { if way"),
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
    ("finding the last of the wanted rows can't be cut short", "keeper.blood",
     "    let cost = new_sort_cost(r)\n    for i in 1..k.count {", "    let cost = SortCost { most: std.u64.MAX, cutoff: Cutoff {}, ..new_sort_cost(r) }\n    for i in 1..k.count {"),
    # Grouping and adding up. A row that's sent the wrong way: picked when it shouldn't be, and then never picked though it could be.
    ("a damaged field is picked as if nothing were in it", "picks.blood",
     "            .Damaged => return false,\n", "            .Damaged => .Missing,\n"),
    ("a row that wasn't picked is added up with what the last one had", "select.blood",
     "if picked && picks.totals[i] != NOTHING {", "if i < picks.totals.len() && picks.totals[i] != NOTHING {"),
    ("a row whose bytes haven't been read is picked", "picks.blood",
     "    if spot.buffer == NOTHING { return false }\n", ""),
    ("a key is picked though there's no room to copy it", "picks.blood",
     "    if bytes_held(r) + 2 * long > r.memory { return false }\n", ""),
    ("a field of the row that a reference points at is taken for the row's own", "picks.blood",
     "    let .Own { level: 0, field } = p.nodes[value.to_u64()].op else { return NOTHING }\n",
     "    let field = match p.nodes[value.to_u64()].op { .Own { level: 0, field } => field, .Through { field, .. } => field, _ => return NOTHING }\n"),
    ("a request without shortcuts has its rows picked", "picks.blood",
     "    if !r.picking.on { return x }\n", ""),
    ("a time is never picked", "picks.blood",
     "            .Here(found) => found,\n", "            .Here(found) => if found is .Time(_) { return false } else { found },\n"),
    ("JSON is never picked", "picks.blood",
     "            .Here(found) => found,\n", "            .Here(found) => if found is .Json(_) { return false } else { found },\n"),
    ("a reference to one of several tables is never picked", "picks.blood",
     "        let looked_at: u64 = 0\n", "        if f.kind is .Reference(targets) && targets.len() > 1 { return false }\n        let looked_at: u64 = 0\n"),
    ("a row with a value missing is never picked", "picks.blood",
     "            .Missing => .Missing,\n", "            .Missing => return false,\n"),
    ("a row that's older than a field is never picked", "picks.blood",
     "            .NotYet => p.constants.items[f.before.to_u64()],\n", "            .NotYet => return false,\n"),
    ("a row found through an index is never picked", "picks.blood",
     "    if x.fields.is_empty() { return false }\n", "    if x.fields.is_empty() || r.states[0].coming is .Range { return false }\n"),
    ("nothing is picked beside a total that has to be worked out", "picks.blood",
     "    if x.fields.is_empty() { return false }\n", "    if x.fields.is_empty() || x.totals.contains(NOTHING) { return false }\n"),
    # Groups.
    ("a group that came up lately isn't compared", "picks.blood",
     "if number > 0 && seen_bytes(seen, number - 1) == identity {", "if number > 0 {"),
    ("only the first picked key says which group it is", "picks.blood",
     "    for i in 0..x.keys.len() {\n        let cell = x.fields", "    for i in 0..1 {\n        let cell = x.fields"),
    ("two texts side by side can be taken for another two", "cell.blood",
     "            out.push_u32_le(bytes.len().to_u32())\n", ""),
    ("a missing key is taken for an empty text", "cell.blood",
     "        .Missing => out.push(0u8),\n", "        .Missing => {\n            out.push(1u8)\n            out.push_u32_le(0)\n        },\n"),
    ("0 and -0 are two groups", "cell.blood",
     "std.f64.to_bits(if x == 0.0f64 { 0.0f64 } else { x })", "std.f64.to_bits(x)"),
    ("the last group comes first", "select.blood",
     "            r.group = turn\n", "            r.group = groups - 1 - turn\n"),
    # Totals.
    ("a row that's older than a field has nothing in it", "picks.blood",
     "            .NotYet => p.constants.items[f.before.to_u64()],\n", "            .NotYet => .Missing,\n"),
    ("the last value is taken for the lowest and the highest", "adder.blood",
     "if a.known == 0 || is_better(", "if a.known >= 0 || is_better("),
    ("the lowest and the highest are the wrong way round", "adder.blood",
     "if a.what is .Min { o is .Less } else { o is .Greater }", "if a.what is .Min { o is .Greater } else { o is .Less }"),
    ("the best bytes so far aren't copied", "adder.blood",
     "            if cell is .Text(_) | .Bytes(_) { return false }\n", "            if cell is .Text(_) { return false }\n"),
    ("a missing value is counted", "adder.blood",
     ".Count => if !(cell is .Missing) { a.known += 1 },", ".Count => a.known += 1,"),
    ("a value that has come before is counted again", "adder.blood",
     "    if a.distinct { return false }\n", ""),
    ("a sum of nothing but missing values is 0", "adder.blood",
     ".Missing => .Missing, _ => return false }", ".Missing => return true, _ => return false }"),
    ("text from an older row's field is looked for in the row", "picks.blood",
     "    if at.buffer >= CONSTANTS { return stretch(p, r, at) }\n", ""),
    ("two totals share a field that only one of them wants", "picks.blood",
     "if fields[i].field == field { return", "if fields[i].field != field { return"),
    # Which refusal comes first.
    ("a key that's refused ends the read before the filters are done", "select.blood",
     "        if why.is_some() { continue }\n        let picked", "        if why.is_some() { break }\n        let picked"),
    # Limits.
    ("a picked field costs nothing", "picks.blood",
     "    pay_for_bytes(mut r, BYTES_PER_PART)?\n    if found.looked_at", "    if found.looked_at"),
    ("reading a picked text costs nothing", "picks.blood",
     "    if found.looked_at > 0 { pay_for_bytes(mut r, found.looked_at)? }\n", ""),
    ("copying a picked key costs nothing", "picks.blood",
     "    pay_for_bytes(mut r, x.long)?\n", ""),
    ("looking for a group costs nothing", "seen.blood",
     "    pay_for_bytes(mut r, size - long)?\n", ""),
    ("a new group takes no memory", "seen.blood",
     "    if is_new { hold_other(mut r, size + SEEN_EXTRA)? }\n", ""),
    ("a row's totals cost nothing", "select.blood",
     "    pay_for_bytes(mut r, r.total_width * BYTES_PER_PART)?\n", ""),
    ("a long key leaves its room behind", "picks.blood",
     "    if size > MOST_UNCOUNTED { x.identity = [] }\n", ""),
    ("a total takes more memory than it did", "adder.blood",
     "    priv exact_bytes: u64,\n}\n", "    priv exact_bytes: u64,\n    priv spare: Option<u64> = .None,\n}\n"),
    # Rights.
    ("the row that a picked reference points at is read, which a login might not be allowed to", "select.blood",
     "        let picked = pick_out(p, r, mut picks)\n",
     "        let picked = pick_out(p, r, mut picks)\n        if picked { for i in 0..picks.fields.len() { if picks.fields[i].cell is .Ref(to) { let _ = follow_row(mut r, to, NOWHERE)? } } }\n"),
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
