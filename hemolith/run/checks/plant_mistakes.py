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
import re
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
     "    for i in 0..columns.len() { if !safe_here(mut c, columns[i]) { return false } }\n    for i in 0..order.len() {\n        let node = order[i].value\n",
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
     "            r.states[n.to_u64()].numbers.reset(0)\n            pay_for(mut r, got)?\n", "            r.states[n.to_u64()].numbers.reset(0)\n"),
    ("the links of two rows aren't counted as memory", "between.blood",
     "        count_buffers(mut r, n)?\n        r.states[i].numbers.reset(0)\n", "        r.states[i].numbers.reset(0)\n"),
    ("a limit of 0 ends it though a later row can refuse", "keeper.blood",
     "    if k.most == 0 { return .Unwanted }", "    if k.most == 0 { return .Past }"),
    ("an order is planned though a later row can refuse", "choose.blood",
     "limited: wanted.limited && all_safe,", "limited: wanted.limited,"),
    ("a field of this row is taken for the row it points at", "choose.blood",
     "if same_field(c.plan, field, wanted) { .Row(level) } else { return .None }", ".Row(level)"),
    ("the order of ID goes before a search", "choose.blood",
     "    if link is .None && !has_key { if by_words(", "    if link is .None && !has_key && wanted.by_id is .None { if by_words("),
    ("distinct keeps the first row an index gives, and not the oldest", "choose.blood",
     ", whole: wanted.whole, by_age: wanted.by_age }", ", whole: wanted.whole }"),
    ("distinct keeps the first row that something leads to, and not the oldest", "lead.blood",
     "    if wanted.by_age || c.leads >= MOST_LEADS ||", "    if c.leads >= MOST_LEADS ||"),
    ("a filter that can be refused is skipped", "lead.blood",
     "        if !safe[i] || c.lead_effort >= MOST_LEAD_EFFORT { return .None }\n", "        if !safe[i] { continue }\n"),
    ("asking for no rows hides a total that's too big", "reads.blood",
     "&& columns_safe && !hides_total", "&& columns_safe"),
    ("a request that runs short is refused, and never starts over", "turns.blood",
     "r.took_a_chance && if r.problem", "r.took_a_chance && r.states.is_empty() && if r.problem"),
    ("only running out of work makes a request start over", "turns.blood",
     "why.kind is .WorkLimit | .MemoryLimit ||", "why.kind is .WorkLimit ||"),
    ("an insert that points at a missing row isn't noted", "change.blood",
     "    mark_changed(mut r, targets.all_there)\n    if !r.first_new", "    mark_changed(mut r, look)\n    if !r.first_new"),
    ("an update that points at a missing row isn't noted", "change.blood",
     "if !numbers.is_empty() { mark_changed(mut r, targets.all_there) }", "if !numbers.is_empty() { mark_changed(mut r, look) }"),
    ("a delete that leaves something pointing at the rows isn't noted", "change.blood",
     "mark_changed(mut r, look && !pointed_from.any({ t => !has_number(r.unseen, t) }))", "mark_changed(mut r, look)"),
    ("a delete ends the shortcuts even if nothing points at the rows", "change.blood",
     "mark_changed(mut r, look && !pointed_from.any({ t => !has_number(r.unseen, t) }))", "mark_changed(mut r, false)"),
    ("a row in a hidden table that points at a deleted one shows in the work", "change.blood",
     "mark_changed(mut r, look && !pointed_from.any({ t => !has_number(r.unseen, t) }))", "mark_changed(mut r, look && pointed_from.is_empty())"),
    ("only what points at the first deleted row is found", "memory_changes.blood",
     "        for user in mem_users(s, row, .Restrict)? {", "        if row != gone[0] { continue }\n        for user in mem_users(s, row, .Restrict)? {"),
    ("a step runs as if every row was there, though one may not be", "change.blood",
     "match step_at(ready, i, careful) {", "match step_at(ready, i, r.allowed is .Carefully | .OnlyPlainly) {"),
    ("a later step that's fine takes the note back", "change.blood",
     "        let careful = r.may_miss ||", "        if ready.steps[i] is .Insert(_) { r.may_miss = false }\n        let careful = r.may_miss ||"),
    ("only the last row that a step points at counts", "change.blood",
     "if !t.all_there || t.last == Option.Some(to) { return }", "if t.last == Option.Some(to) { return }"),
    ("whether a hidden row is there shows in the work", "change.blood",
     "    if has_number(r.unseen, to.table) {\n        t.all_there = false\n        return\n    }\n", ""),
    ("a request can be refused for the work of looking for a row", "change.blood",
     "    take_second_plan(mut r)\n    pay_for(mut r, 1)?\n    let number", "    pay_for(mut r, 1)?\n    let number"),
    ("looking for a row isn't counted as work", "change.blood",
     "    take_second_plan(mut r)\n    pay_for(mut r, 1)?\n    let number", "    take_second_plan(mut r)\n    let number"),
    ("a request that starts over looks for rows again", "change.blood",
     "let look = !careful && !ready", "let look = !r.may_miss && !ready"),
    ("a request that starts over takes the same chance again", "change.blood",
     "let careful = r.may_miss || r.allowed is .Carefully | .OnlyPlainly\n", "let careful = r.may_miss\n"),
    ("the last change before a read doesn't look for its rows", "change.blood",
     "&& i < ready.quicker[ready.quicker.len() - 1].at", "&& i + 1 < ready.quicker[ready.quicker.len() - 1].at"),
    ("a second plan that takes too much gets the request refused", "ready.blood",
     "if why.kind is .TimeLimit | .Stopped { fail e } }", "if why.kind is .TimeLimit | .Stopped | .WorkLimit { fail e } }"),
    ("a statement can still see the columns of a second plan that was given up", "ready.blood",
     "    c.headings.clear()\n    c.sees_headings = false\n    c.leads = 0\n", "    c.leads = 0\n"),
    ("a second plan comes out of what the first one can take", "ready.blood",
     "    c.second_left = std.mem.replace(mut c.effort_left, left)\n", "    c.second_left = left\n"),
    ("planning a second time isn't counted", "ready.blood",
     "    effort += MOST_EFFORT - c.effort_left + (SECOND_EFFORT - c.second_left)\n", "    effort += MOST_EFFORT - c.effort_left\n"),
    ("a reference counts as a row that was found", "checker.blood",
     "        .Small(s) => p.smalls[s.to_u64()].work is .One,\n", "        .Small(s) => p.smalls[s.to_u64()].work is .One,\n        .Own { .. } => true,\n"),
    ("a row that was found counts as one that could be missing", "checker.blood",
     "    if !is_found(c.plan, node) { c.lost_shortcut = true }\n", "    c.lost_shortcut = true\n"),
    ("the plan that's left if the other takes too much counts on a row that was found", "checker.blood",
     "if !c.may_miss || c.plan.nodes[node.to_u64()].op is .Row(_) { return false }", "if !c.may_miss || is_found(c.plan, node) { return false }"),
    ("nothing notes that an exists could have been a way in", "lead.blood",
     "if asks_exists(c.plan, filters[i]) { c.lost_shortcut = true }", "if asks_exists(c.plan, filters[i]) { c.lost_shortcut = c.lost_shortcut }"),
    ("a pair with a unique rule between them is only counted up to the first few", "between.blood",
     "        count += got\n        room = ", "        count += got\n        more = false\n        room = "),
    ("the links between two rows are read as if every link had both its ends", "loops.blood",
     "if way is .ById(value) && !r.may_miss { if start_between", "if way is .ById(value) { if start_between"),
    ("nothing is found that points at a missing row", "loops.blood",
     "if number is .None && (!r.shortcuts || r.may_miss) {", "if number is .None && !r.shortcuts {"),
    ("a request that runs short with the quick plans doesn't try without", "change.blood",
     "quicker_for(ready, i).is_some() { take_second_plan(mut r) }", "quicker_for(ready, i).is_some() { r.took_a_chance = r.took_a_chance }"),
    ("nothing notes that a loop runs slower after a change", "choose.blood",
     "if c.may_miss && runs_slower(c.plan, source, way) {", "if false && runs_slower(c.plan, source, way) {"),
    ("nothing notes what a row that was found would have allowed", "choose.blood",
     "    if c.may_miss && is_safe(c.plan, id, false) { c.lost_shortcut = true }\n", ""),
    ("a batch from a unique rule isn't counted as memory", "between.blood",
     "        count_buffers(mut r, n)?\n        r.states[n.to_u64()].numbers.reset(0)\n", "        r.states[n.to_u64()].numbers.reset(0)\n"),
    ("a step looks for rows though the shortcuts have ended", "change.blood",
     "let look = !careful && !ready", "let look = !(r.allowed is .Carefully | .OnlyPlainly) && !ready"),
    ("a change that starts over without second plans can't go the plain way after that", "turns.blood",
     "    if r.allowed is .OnlyPlainly || !ran_short(r)", "    if r.allowed is .Carefully | .OnlyPlainly || !ran_short(r)"),
    ("a second plan that falls short costs the steps before it their shortcuts", "turns.blood",
     "{ .Carefully } else { .OnlyPlainly })", "{ .OnlyPlainly } else { .OnlyPlainly })"),
    ("a change that runs short is refused", "run.blood",
     "            give_up(false)?\n            again = next\n", "            give_up(false)?\n"),
    ("a write with an ID that runs short is refused for good", "run.blood",
     "            if next.is_some() {\n", "            if next.is_some() && key.fingerprint.len() == 0 {\n"),
    ("a write with an ID keeps the changes of the run that fell short", "run.blood",
     "            if next.is_some() {\n                give_up(true)?\n", "            if next.is_some() {\n"),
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
     ".ByIndex(w) => if r.allowed is .OnlyPlainly { w.plain } else { NOTHING }", ".ByIndex(_) => NOTHING"),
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
     "        r.adders.clear()\n        r.counts.clear()\n        empty_held(mut r.keys)\n    }\n    fail", "    }\n    fail"),
    ("a list that's cut off while it's packed takes the ones before it along", "keeper.blood",
     "    put_held(mut r, place, move h)\n    let cells = result?", "    if result.is_ok() { put_held(mut r, place, move h) }\n    let cells = result?"),
    ("a plan starts from a table that the login can't read", "lead.blood",
     "!has_number(c.readable, target)", "hides(q, target)"),
    ("walking along the links that two rows share costs nothing", "between.blood",
     "            pay_for_bytes(mut r, times.saturating_mul(8))?\n", ""),
    ("a search that's planned twice keeps a text for itself", "searches.blood",
     "if c.plan.searches[i].given != given { c.plan.searches[i].shared = true }", "c.plan.searches[i].shared = true"),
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
    ("a long page without a filter is never too long for the order of ID", "loops.blood",
     "if read == kept { r.states[i].page } else", "if read == kept { 0 } else"),
    ("a page is only as long as it asks for, whatever a filter drops", "loops.blood",
     "let takes = if read == kept {", "let takes = if read >= kept {"),
    ("a row that's kept is no sign that the next ones will be", "loops.blood",
     ".saturating_mul(read) / std.num.max(kept, 1) }", ".saturating_mul(read) }"),
    ("a page of one row that isn't there reads a quarter of the table first", "loops.blood",
     "std.num.max(r.states[i].page, SHORT_PAGE)", "r.states[i].page"),
    ("the order of ID is given up without a look at how big the table is", "loops.blood",
     "    takes > share.saturating_mul(SHARES_BY_ID) && leave", "    takes > std.num.min(share, 1) && leave"),
    ("a page can take half of the table in order of ID", "loops.blood",
     "SHARES_BY_ID: u64 = 4\n", "SHARES_BY_ID: u64 = 8\n"),
    ("a page that takes a few rows of a small table goes the plain way", "loops.blood",
     "    if takes <= GIVE_UP_LEAST { return false }\n", ""),
    ("a stretch of IDs is taken for the whole table", "loops.blood",
     "in_stretch = r.states[n.to_u64()].ids != EVERY_ID", "in_stretch = false"),
    ("a stretch of IDs is never given up", "loops.blood",
     "if r.states[i].in_stretch && r.states[i].dropped <= share {", "if r.states[i].in_stretch {"),
    ("a page that goes the plain way from the start gets another try", "loops.blood",
     "    let ids = EVERY_ID\n", "    take_extra(mut r)\n    let ids = EVERY_ID\n"),
    ("a loop forgets that it gave up on the order of ID", "loops.blood",
     "    if r.states[n.to_u64()].coming is .InOrder { r.states[n.to_u64()].not_by_id = true }\n", ""),
    ("a turn that's lost forgets that the loop gave up on the order of ID", "turns.blood",
     "    r.states[n.to_u64()].not_by_id = old.not_by_id\n", ""),
    ("a read that fell short by the order of ID goes the plain way at once", "run.blood",
     "            again = next_try(r)\n            fail reason(move r)\n        },\n    }\n}\n\npriv fn run_reads(",
     "            again = match next_try(r) { .Some(.WithoutExtras) => .Some(.OnlyPlainly), other => other }\n            fail reason(move r)\n        },\n    }\n}\n\npriv fn run_reads("),
    ("a change that fell short by the order of ID goes the plain way at once", "run.blood",
     "            again = next_try(r)\n            fail reason(move r)\n        },\n    }\n}\n\npriv fn save(",
     "            again = match next_try(r) { .Some(.WithoutExtras) => .Some(.OnlyPlainly), other => other }\n            fail reason(move r)\n        },\n    }\n}\n\npriv fn save("),
    ("a shortcut brings one more try of its own", "turns.blood",
     "    if r.took_extra && may", "    if r.took_extra && r.allowed is .Both { return .Some(.OnlyByLead) }\n    if r.took_extra && may"),
    ("a change keeps what a try that fell short had changed", "run.blood",
     "            give_up(false)?\n            again = next\n", "            if next.is_none() { give_up(false)? }\n            again = next\n"),
    ("each try of a read gets a deadline of its own", "run.blood",
     "    let result = try run_reads(", "    if limits.until is .Some(end) && !(allowed is .Both) { r.cutoff.until = .Some(end.saturating_add(2)) }\n    let result = try run_reads("),
    ("each try of a change gets a deadline of its own", "run.blood",
     "    let ran = try run_steps(", "    if limits.until is .Some(end) && !(allowed is .Both) { r.cutoff.until = .Some(end.saturating_add(2)) }\n    let ran = try run_steps("),
    ("a change that fell short by the order of ID loses its second plans as well", "turns.blood",
     "{ return .Some(.WithoutExtras) }", "{ return .Some(.Carefully) }"),
    ("the order of ID gets a request refused", "loops.blood",
     "    if coming is .InOrder { take_extra(mut r) }\n", ""),
    ("working out where a page in order of ID begins gets a request refused", "loops.blood",
     "    if w.above.is_some() || w.below.is_some() { take_extra(mut r) }\n", ""),
    ("a request that starts over still goes by the order of ID", "lead.blood",
     "if may_take_extra(r) && !r.states", "if !r.states"),
    ("rows in order of ID are sorted again", "loops.blood",
     "    if way is .InOrder(_) { return (true, 0) }\n", ""),
    ("a new row isn't in the order of ID", "memory_rows.blood",
     "    if !was_here && !bytes.is_empty() { mem_add_entry", "    if false { mem_add_entry"),
    ("finding the last of the wanted rows can't be cut short", "keeper.blood",
     "    let cost = new_sort_cost(r)\n    for i in 1..k.count {", "    let cost = SortCost { most: std.u64.MAX, cutoff: Cutoff {}, ..new_sort_cost(r) }\n    for i in 1..k.count {"),
    ("a read that runs short is refused", "run.blood",
     "            again = next_try(r)\n            fail reason(move r)\n        },\n    }\n}\n\npriv fn run_reads", "            fail reason(move r)\n        },\n    }\n}\n\npriv fn run_reads"),
    ("a read that starts over has no time limit any more", "run.blood",
     "try read_once(ready, limits, stop, allowed, mut again)", "try read_once(ready, if allowed is .WithoutExtras | .OnlyPlainly { Limits { until: .None, ..limits } } else { limits }, stop, allowed, mut again)"),
    ("a read that starts over can't be stopped any more", "run.blood",
     "try read_once(ready, limits, stop, allowed, mut again)", "try read_once(ready, limits, if allowed is .WithoutExtras | .OnlyPlainly { .None } else { stop }, allowed, mut again)"),
    ("two rows whose numbers land on the same slot are counted as one", "tally.blood",
     "        if t.found[i].row == row {", "        if t.found[i].row == row || t.found.len() > 40 {"),
    ("the first row is lost when there's no more room to count", "tally.blood",
     "for i in 0..t.found.len() {\n        if (i + 1) % ROWS_PER_LOOK == 0 { cutoff", "for i in 1..t.found.len() {\n        if (i + 1) % ROWS_PER_LOOK == 0 { cutoff"),
    ("nothing can stop a tally from growing", "tally.blood",
     "        if (i + 1) % ROWS_PER_LOOK == 0 { cutoff.check()? }\n", ""),
    ("nothing can stop groups from being taken out of a tally", "tally.blood",
     "        if (i + 1) % ROWS_PER_LOOK == 0 { check_time(mut r, ROWS_PER_LOOK)? }\n", ""),
    ("a few groups at a time never bring the next look at the clock closer", "tally.blood",
     "    check_time(mut r, t.found.len() % ROWS_PER_LOOK)?\n", ""),
    ("groups are made before anyone asks if there's room", "tally.blood",
     "    hold_other(mut r, bytes)?\n", "    r.other_bytes += bytes\n"),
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
     "{ is_safe(c.plan, wish, c.may_miss) } else { false }", "{ true } else { false }"),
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
    ("only the bytes of a row that a reference leads to are counted as memory", "runner.blood",
     " + r.followed.rows.len() * FOLLOWED_EXTRA", ""),
    ("how many routes each group has isn't counted as memory", "runner.blood",
     " + r.counts.len() * std.mem.size_of<u64>()", ""),
    ("a request that counts routes doesn't start over when that ran out of something", "walks.blood",
     "    if !r.routes.whole { take_extra(mut r) }\n", ""),
    ("starting over takes the extra shortcuts again", "turns.blood",
     "{ !(r.allowed is .WithoutExtras | .Carefully | .OnlyPlainly) }", "{ true }"),
    ("a request that changes something never goes in order of ID", "turns.blood",
     "{ !(r.allowed is .WithoutExtras | .Carefully | .OnlyPlainly) }", "{ r.only_reads && !(r.allowed is .WithoutExtras | .Carefully | .OnlyPlainly) }"),
    ("a request that changes something takes the extras that are only for reading", "turns.blood",
     "{ r.only_reads && may_take_extra(r) }", "{ may_take_extra(r) }"),
    ("routes are counted though they come one by one", "tally.blood",
     "    if r.routes.whole ||", "    if !r.shortcuts ||"),
    ("a request that changes something takes routes in batches too", "runner.blood",
     "only_reads: r.shortcuts && !r.changes,", "only_reads: r.shortcuts,"),
    ("any number of rows is looked up before a walk", "walks.blood",
     " || l.rest.len() > MOST_END_TESTS", ""),
    ("nothing can stop the looking up before a walk", "walks.blood",
     "        check_time(mut r, ROWS_PER_LOOKUP)?\n        // No row", "        // No row"),
    ("looking up a row before a walk counts as one row for the time limit", "walks.blood",
     "ROWS_PER_LOOKUP: u64 = 16", "ROWS_PER_LOOKUP: u64 = 1"),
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
    ("a search that leads to few rows loses its quick look", "turns.blood",
     "    if more == 0 || found > share_of(mut r, table, FEW, 0)? { return }\n", "    if more >= 0 { return }\n"),
    ("a search that leads to most of a table goes on without letting the plain way look", "turns.blood",
     "    if more == 0 || found > share_of(mut r, table, FEW, 0)? { return }\n", "    if more == 0 { return }\n"),
    ("a look that became a turn costs the request nothing extra", "turns.blood",
     "        t.given += r.look.got\n", ""),
    ("a look inside another one ends the outer one", "turns.blood",
     "    r.look = t.outer\n", ""),
    ("a look that goes on isn't given up when the request runs short", "turns.blood",
     "    take_extra(mut r)\n    r.look", "    r.look"),
    ("dropping rows sooner isn't given up when the request runs short", "keeper.blood",
     "    if is_soon { take_extra(mut r) }\n", ""),
    ("rows that are out of the running stay as long as they did", "keeper.blood",
     "let is_soon = may_take_read_extra(r) && ", "let is_soon = false && "),
    # Grouping and adding up. A row that's sent the wrong way: picked when it shouldn't be, and then never picked though it could be.
    ("a damaged field is picked as if nothing were in it", "picks.blood",
     "            .Damaged => return false,\n", "            .Damaged => .Missing,\n"),
    ("a row that wasn't picked is added up with what the last one had", "select.blood",
     "        if picked {\n            add_picked(", "        if picked || !picks.fields.is_empty() {\n            add_picked("),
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
    ("a vector is never picked", "picks.blood",
     "            .Here(found) => found,\n", "            .Here(found) => if found is .Vector(_) { return false } else { found },\n"),
    ("a reference to one of several tables is never picked", "picks.blood",
     "        let looked_at: u64 = 0\n", "        if f.kind is .Reference(targets) && targets.len() > 1 { return false }\n        let looked_at: u64 = 0\n"),
    ("a row with a value missing is never picked", "picks.blood",
     "            .Missing => .Missing,\n", "            .Missing => return false,\n"),
    ("a row that's older than a field is never picked", "picks.blood",
     "            .NotYet => p.constants.items[f.before.to_u64()],\n", "            .NotYet => return false,\n"),
    ("a row found through an index is never picked", "picks.blood",
     "    if x.fields.is_empty() { return false }\n", "    if x.fields.is_empty() || r.states[0].coming is .Range { return false }\n"),
    ("a row that a search found is never picked", "picks.blood",
     "    if x.fields.is_empty() { return false }\n", "    if x.fields.is_empty() || !p.searches.is_empty() { return false }\n"),
    ("nothing is picked beside a total that has to be worked out", "picks.blood",
     "    if x.fields.is_empty() { return false }\n", "    if x.fields.is_empty() || x.totals.contains(NOTHING) { return false }\n"),
    ("a plain key is picked beside one that has to be worked out", "picks.blood",
     "    if x.keys.contains(NOTHING) {\n        x.fields.clear()\n        x.keys.clear()\n    }\n",
     "    if x.keys.contains(NOTHING) { x.keys.clear() }\n"),
    ("a row with long text in a total is never picked", "picks.blood",
     "        x.fields[i].looked_at = looked_at\n", "        x.fields[i].looked_at = looked_at\n        if looked_at > 1_000 && !x.has_group { return false }\n"),
    ("a group that came up lately is never found", "picks.blood",
     "    if number > 0 && seen_bytes(", "    if number > 0xffff_fff0 && seen_bytes("),
    ("no value is added the short way", "adder.blood",
     "    if a.distinct { return false }\n", "    if a.distinct || a.rows < std.u64.MAX { return false }\n"),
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
    ("what was worked out for a row is let go before its keys are kept", "select.blood",
     "            if found.1 {\n                for i in 0..row.len() {\n", "            release(mut r, before)\n            if found.1 {\n                for i in 0..row.len() {\n"),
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
    ("a long key is copied before it's paid for", "picks.blood",
     "    if long > BYTES_PER_UNIT { return false }\n", ""),
    ("a great many keys are picked", "picks.blood",
     "    if s.group.len() <= MOST_PICKED { for", "    if s.group.len() < 1_000_000 { for"),
    ("there's no end to the fields that are picked", "picks.blood",
     "    if fields.len() == MOST_PICKED { return NOTHING }\n", ""),
    ("a total takes more memory than it did", "adder.blood",
     "    priv exact_bytes: u64,\n}\n", "    priv exact_bytes: u64,\n    priv spare: Option<u64> = .None,\n}\n"),
    # Rights.
    ("the row that a picked reference points at is read, which a login might not be allowed to", "select.blood",
     "        let picked = pick_out(p, r, mut picks)\n",
     "        let picked = pick_out(p, r, mut picks)\n        if picked { for i in 0..picks.fields.len() { if picks.fields[i].cell is .Ref(to) { let _ = follow_row(mut r, to, NOWHERE)? } } }\n"),
]


# The tests that have to notice. Most mistakes show in what a request says.
# A mistake can make a test go on for ever. Stopping at the first one that fails keeps that to one time limit.
TESTS = ("blood", "test", "hemolith.run", "hemolith.graph", "-x", "-k", "shortcuts:", "-k", "a walk that stops part way", "-k", "held for a row that a reference leads to")


def run(folder, seconds, *command):
    """Gives the exit code and what it said. The code is None if it ran out of time."""
    env = dict(os.environ, BLOOD_JOBS=os.environ.get("BLOOD_JOBS", "4"), BLOOD_TEST_TIMEOUT_MS="60000")
    with subprocess.Popen(command, cwd=folder, env=env, text=True, errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as started:
        try:
            said, _ = started.communicate(timeout=seconds)
            return started.returncode, said
        except subprocess.TimeoutExpired:
            # `blood` stops its test program only if it's asked to end. If it's killed, a mistake that never ends would run for ever.
            started.terminate()
        try:
            said, _ = started.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            started.kill()
            said, _ = started.communicate()
        return None, said


def fresh_copy(folder):
    shutil.rmtree(folder / "hemolith", ignore_errors=True)
    shutil.copytree(WORKSPACE, folder, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", ".blood", "__pycache__", ".planning"))


def ask_at_random(folder, *until):
    """How many random requests it asked, whether one differed from the reference, and what went wrong if they couldn't be asked. They're the same
    ones each time."""
    code, said = run(folder, 240, "blood", "build", "hemolith.conform.main", "--release", "-o", "./planted")
    if code != 0:
        return 0, False, "it doesn't build"
    code, said = run(folder, 200, sys.executable, str(folder / PACKAGE / "checks/shortcuts.py"), "./planted", "--count", "1000000", *until, "--quick", "--stop-after", "1", "--seed", "7")
    asked = re.search(r"^(\d+) requests in ", said, re.M)
    if code is None or not asked:
        return 0, False, "the random requests " + ("never ended" if code is None else f"broke: {said[-300:]}")
    # Only a difference counts. If the check itself broke, that proves nothing.
    differs = "\nFirst: " in "\n" + said
    return int(asked[1]), differs, "" if differs or code == 0 else f"the random requests broke: {said[-300:]}"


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
        code, said = run(folder, 900, *TESTS)
        if code is None:
            return False, "the tests took too long"
        if "executed=" not in said or "executed=0" in said:
            return False, "it doesn't compile: " + "\n".join(said.splitlines()[:6])
        if code != 0:
            failed = [line.split(" (depth")[0].split("shortcuts: ")[-1] for line, after in zip(said.splitlines(), said.splitlines()[1:]) if after.startswith("  fail")]
            by.append("the test “" + "” and “".join(failed) + "”" if failed else "a test")
        if not by or always_random:
            asked, differs, why = ask_at_random(folder, "--seconds", "50")
            if why:
                return False, why
            if differs:
                # If the same requests differ without the mistake, they didn't notice it.
                path.write_text(text)
                _, differs, why = ask_at_random(folder, "--count", str(asked))
                if differs or why:
                    return False, why or "the random requests differ without the mistake too"
                by.append("the random requests")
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
    code, said = run(top / "copy0", 900, *TESTS)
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
