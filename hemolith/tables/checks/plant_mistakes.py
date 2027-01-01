#!/usr/bin/env python3
"""Plants one mistake at a time in hemolith.tables and checks that a test notices.

Each mistake goes into a copy of the workspace, so nothing here changes your files. It fails if:

  - the tests don't pass before anything is planted
  - a mistake's code isn't there any more, or is there more than once
  - the broken code doesn't compile
  - no test notices, or one only ran out of time

The tests written by hand go first. The random ones only run for a mistake that those miss, unless you ask for --everything, which
lists every test that notices each mistake.

Usage: plant_mistakes.py [--only WORDS]... [--at-once N] [--everything] [--through COMMAND]
"""

import argparse
import json
import os
import queue
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
PACKAGE = Path("hemolith/tables")
BY_HAND = ("ordinary", "reads:", "scans:", "rules:", "ids:", "layer:", "replies:", "clock:", "structure:", "check:", "log:", "stopping:", "whole:", "large:",
           "rebuild:", "rebuild request:", "blame:", "full:", "versions:")
THE_REST = ("random:", "compare:", "saving:", "power:", "rebuild power:", "rebuild replay:")

# What runs each `blood` command, if there is anything.
THROUGH = []

# The end of the store's `Write.finish`, and a start for it that also finds out if this save had the root written again.
LAST_OF_A_SAVE = """    s.wait_for(done?)?
    // The write is safe, whatever happens now. If a tidy-up goes wrong, the next caller hears about it.
    s.tidy_if_due() ?? {}
"""
LOOKS_AT_THE_ROOT = """    let before = s.store.with_desk { mut d => d.saved.generation }
    s.wait_for(done?)?
    let again = s.store.with_desk({ mut d => d.saved.generation }) != before
"""
TOO_FAR_AHEAD = "    if time_of(write.id) > ms + MOST_AHEAD { fail .BadWriteId }\n"

# What goes wrong, the file, the code as it is, and the broken version.
MISTAKES = [
    # The highest row number, and how many rows a delete removed
    ("an error while finding the highest row counts as no answer", "layer.blood",
     "read_highest(here, plan, mut d[0], table)? } }\n        d[0].plan = own\n        here.give_desk(move d)\n        done?",
     "read_highest(here, plan, mut d[0], table)? } }\n        d[0].plan = own\n        here.give_desk(move d)\n"
     "        match done { .Ok(last) => last, .Err(_) => .None }"),
    ("only a disk that fails counts as no answer", "layer.blood",
     "read_highest(here, plan, mut d[0], table)? } }\n        d[0].plan = own\n        here.give_desk(move d)\n        done?",
     "read_highest(here, plan, mut d[0], table)? } }\n        d[0].plan = own\n        here.give_desk(move d)\n"
     "        if done is .Err(e) && e.code == \"disk_error\" { return .None }\n        done?"),
    ("a damaged highest row counts as no answer", "reads.blood", "    if is_bad { fail damaged_row(0) }\n    last\n", "    last\n"),
    ("the highest row number isn't given once the request has changed the table", "reads.blood",
     "    let last: Option<u64> = .None\n    let is_bad",
     "    if d.work.changed.keys_view().any({ r => r.table == table }) { return .None }\n    let last: Option<u64> = .None\n    let is_bad"),
    ("a damaged entry of a unique rule counts as no row", "finish.blood",
     "    if is_bad { fail .Failed(fault(\"damaged_entry\", plan.indexes[i].tree)) }\n", ""),
    ("a delete leaves the rows it cascades to out of its count", "writes.blood",
     "    doomed.len()\n}", "    std.num.min(doomed.len(), numbers.len)\n}"),
    ("a delete counts the rows it cleared", "writes.blood", "    doomed.len()\n}", "    doomed.len() + cleared.len()\n}"),

    # What belongs in a tree
    ("a link that goes both ways is only found from one end", "entries.blood",
     "    if far != 0 { push_link(mut p, at, far, number, Across { other: near, side: BOTH_SIDES - points.side }) }\n", ""),
    ("a link from a row to itself only counts at one end", "entries.blood",
     "Across { other: near, side: BOTH_SIDES }", "Across { other: near, side: points.side }"),
    ("a pair is unique one way round only", "entries.blood",
     "    if !(std.bytes.cmp(bytes[a..a_end], bytes[b..b_end]) is .Greater) { return }", "    if true { return }"),
    ("a reference to several tables forgets which one", "entries.blood",
     "            p.bytes.push_u32_be(to.table)", "            p.bytes.push_u32_be(0)"),
    ("an update leaves the old entry", "entries.blood",
     "if !has_key(kit.now, j, j_end, kit.was.key(x)) { let _", "if !has_key(kit.now, j, j_end, kit.was.key(x)) && j == j_end { let _"),
    ("an update doesn't change the other end of a link", "entries.blood",
     "if has_entry(kit.was, i, i_end, kit.now.key(y), kit.now.value(y)) { continue }", "if has_key(kit.was, i, i_end, kit.now.key(y)) { continue }"),
    ("a key that's too long gets as far as the store", "entries.blood",
     "    if key > hemolith.pages.MAX_KEY {", "    if key > hemolith.pages.MAX_KEY * 2 {"),
    ("a deleted row's ID stays in the tree of IDs", "entries.blood",
     "        let _ = w.delete(s, ids_tree(table), old[old.len() - 16..])?\n", ""),
    # Unique rules
    ("a row for an older version of its table gets in", "writes.blood",
     "    if row.version != t.version { fail refused(\"old_row_version\", row.version.to_u64()) }\n", ""),
    ("a row that's too long gets as far as the store", "writes.blood",
     "    if bytes.len() > hemolith.value.MAX_ROW_BYTES { fail refused(\"row_too_long\", bytes.len()) }\n", ""),
    ("the longest rows don't fit in a tree with what's put behind them", "../pages/pages.blood",
     "pub const MAX_VALUE: u64 = 1024 * 1024 + 128 * 1024", "pub const MAX_VALUE: u64 = 1024 * 1024 + 64 * 1024"),
    ("a row that a default makes too long is called damaged", "writes.blood",
     "fail if e.kind is .TooLong { hemolith.run.ChangeError.RowTooLong { table: t.number, id: saved.id } } else { hemolith.run.ChangeError.Failed(damaged_row(number)) }",
     "fail .Failed(damaged_row(number))"),
    ("a row that gets too long is named by the row it pointed at", "writes.blood",
     "    let out: Vec<u8> = []\n    hemolith.value.push_row(mut out, table.version, t.slots, values) catch {\n        e => fail if e.kind is .TooLong { hemolith.run.ChangeError.RowTooLong { table: t.number, id: saved.id } }",
     "    let named = saved.id\n    for f in table.fields {\n        if f.slot != slots[0] { continue }\n        let v = value_of(row, part_of(f, false), number) catch { e => fail .Failed(e) }\n        if v is .Reference(to) { named = to.id }\n    }\n"
     "    let out: Vec<u8> = []\n    hemolith.value.push_row(mut out, table.version, t.slots, values) catch {\n        e => fail if e.kind is .TooLong { hemolith.run.ChangeError.RowTooLong { table: t.number, id: named } }"),
    ("a row found by its ID isn't checked for that ID", "reads.blood",
     "        if batch.id(batch.len() - 1) != ids[i] { fail damaged_row(number) }\n", ""),
    ("a clash isn't looked for", "entries.blood",
     "            if kit.is_noting && plan.indexes[index].job is .Unique", "            if false && plan.indexes[index].job is .Unique"),
    ("rows with a missing field clash", "entries.blood",
     "        if v.is_missing() { is_whole = false }\n", ""),
    ("a clash names the wrong two rows", "finish.blood",
     "        if first == 0 { first = number; return true }\n        second = number\n", "        if first == 0 { first = number; return true }\n        second = first\n"),
    ("a clash is only looked for among rows changed since the structure did", "finish.blood",
     "    let rows = d.work.earlier.clone()\n", "    let rows: Vec<RowKey> = []\n"),
    # Row IDs
    ("an app can use the ID of a deleted row", "writes.blood",
     "    if was_here { fail .IdTaken { table, id } }\n", "    let _ = was_here\n"),
    ("an app can use an ID that Hemolith made and that's gone", "writes.blood",
     "    if is_ours(m.s.db.keys, table, id) { fail .IdTaken { table, id } }\n", ""),
    ("an app can use the ID of another row", "writes.blood",
     "    if is_here { fail .IdTaken { table, id } }\n", "    let _ = is_here\n"),
    ("a deleted row's ID isn't remembered", "writes.blood",
     "    let is_used = !is_ours(m.s.db.keys, row.table, id)\n", "    let is_used = false\n"),
    ("the limit on IDs never moves", "ids.blood",
     "    if time < limit { .None } else {", "    if time < limit || limit > 0 { .None } else {"),
    ("a kept refusal leaves the limit alone", "replies.blood",
     "if d.common[0].maker.newest() is .Some(id) { cover_id(m, mut d, id)? }", "let _ = d.common[0].maker.newest()"),
    ("IDs start from the clock when the database is opened", "tables.blood",
     "Maker.starting_after(known.ids)", "Maker.starting_after(known.ids * 0)"),
    ("two IDs can differ only under the tag", "ids.blood",
     "    while !is_after(id, m.last) {", "    while id.hi < m.last.hi {"),
    ("an old key counts for ever", "ids.blood",
     "(k.stopped == 0 || time_of(id) <= k.stopped) && ", ""),
    ("the tag is the same in every table", "ids.blood",
     "[(table >> 24).to_u8(), (table >> 16 & 255).to_u8(), (table >> 8 & 255).to_u8(), (table & 255).to_u8(),", "[(table >> 24).to_u8(), 0, 0, 0,"),
    # Row numbers
    ("the next row gets the same number", "writes.blood",
     "    d.common[0].next.insert(table, number + 1)\n", "    d.common[0].next.insert(table, number)\n"),
    ("numbers aren't set aside in the data file", "writes.blood",
     "        put_number(mut d.trees.write[0], m.s.inner, next_key(table), first_free) catch { e => fail store_refusal(e) }\n", ""),
    # Deletes
    ("a cascade only goes one step", "writes.blood",
     "    let next: u64 = 0\n    while next < doomed.len() {", "    let next: u64 = 0\n    let reach = doomed.len()\n    while next < reach {"),
    ("a cascade can take one row more than it may", "writes.blood",
     "                    if doomed.len() >= most { return false }", "                    if doomed.len() > most { return false }"),
    ("cleared rows don't count towards the most", "writes.blood",
     "doomed.len() + slots.len() >= most", "slots.len() >= most"),
    ("cleared rows aren't given back", "writes.blood",
     "        cleared.push(hemolith.run.RowAt { table: row.table, number: row.number })\n", ""),
    ("only one reference in a row is cleared", "writes.blood",
     "                own.push(slot)\n                slots.insert(x, own)", "                if own.is_empty() { own.push(slot) }\n                slots.insert(x, own)"),
    ("a delete follows the rule of a link's other end", "writes.blood",
     "                if across.side & points.side == 0 { continue }", "                if across.side == 0 { continue }"),
    ("a row that's in the way isn't noticed", "finish.blood",
     "        if points.on_delete != .Restrict && !d.work.is_restructured { continue }", "        if true { continue }"),
    ("a changed delete rule hides a row that's in the way", "finish.blood",
     "        if points.on_delete != .Restrict && !d.work.is_restructured { continue }", "        if points.on_delete != .Restrict { continue }"),
    ("a refused delete names the wrong rows", "finish.blood",
     "    w.lowest.truncate(hemolith.run.MOST_BLOCKERS_SHOWN)", "    w.lowest.truncate(hemolith.run.MOST_BLOCKERS_SHOWN - 1)"),
    ("a deleted row's links still show", "reads.blood",
     "    if d.work.is_gone(target.table, target.number) { return false }\n", ""),
    ("a deleted row still shows at the other end of a link", "reads.blood",
     "if work.is_gone(far_table, across.other) { 0 } else { across.other }", "across.other"),
    ("a deleted row is still a target", "reads.blood",
     "            if work.is_gone(table, number) { last = number; repeats = 0; return true }\n", ""),
    ("a row goes into a table that isn't made yet", "writes.blood", "    if t.version == 0 { fail refused(\"table_not_made\", t.number.to_u64()) }\n", ""),
    ("a table that's pointed at and never made is saved", "finish.blood", "if t.version == 0 { fail refused(\"table_not_made\", t.number.to_u64()) }", "let _ = t"),
    # References
    ("a reference to nothing is saved", "finish.blood",
     "            if is_first { missing = .Some((each, to)) }", "            let _ = is_first"),
    ("a reference to a deleted row is called missing", "finish.blood",
     "        let was_deleted = d.work.gone_ids.contains(target)", "        let was_deleted = false && d.work.gone_ids.contains(target)"),
    ("the first missing reference isn't the one that's named", "finish.blood",
     "is_before(each, other) } else { true }", "is_before(other, each) } else { true }"),
    ("a reference that waited isn't settled", "writes.blood",
     "    if !d.work.pending.is_empty() { settle_pending(m, plan, mut d, table, own, number)? }\n", ""),
    ("a row that has moved on is still waiting", "writes.blood",
     "    if !is_here || !is_same_target(d.old, plan.indexes[i].parts[0], target) { return .None }", "    if !is_here { return .None }"),
    ("a row that waited twice is in the way twice", "finish.blood",
     "        late[i].dedup()\n", ""),
    ("rows that wait for something that was deleted aren't in the way", "finish.blood",
     "        for row in late[i] { in_the_way[i].add(row.number) }\n", ""),
    # Writes that carry an ID
    ("another write with the same ID gets the first one's reply", "replies.blood",
     "return if saved.view_of()[..FINGERPRINT] == write.fingerprint {", "return if saved.view_of()[..FINGERPRINT] == write.fingerprint || true {"),
    ("an old write ID with no record can run", "replies.blood",
     "    if time_of(write.id) + m.s.db.keep_ms < ms { return .Expired }\n", ""),
    ("a write ID below the floor can run", "replies.blood",
     "        if !(std.bytes.cmp(key, floor) is .Greater) { return .Expired }\n", ""),
    ("a damaged floor is used as it is", "replies.blood",
     "        if floor.len() != 16 || !hemolith.value.is_v7(id_at(floor, 0)) { fail read_refusal(bad_meta(7)) }\n", ""),
    ("a reply is saved by a later time than it was checked by", "finish.blood",
     "    save_request(m, plan, mut d, reply, now, cutoff)?\n", "    save_request(m, plan, mut d, reply, std.sys.Clock.wall().ns, cutoff)?\n"),
    ("a refusal is saved by a later time than it was checked by", "replies.blood",
     "save_one_reply(m, mut d, r, now)? }", "save_one_reply(m, mut d, r, std.sys.Clock.wall().ns)? }"),
    ("a write ID can be from next week", "replies.blood",
     TOO_FAR_AHEAD, ""),
    ("a saved write is refused if the clock has gone back past its ID", "replies.blood",
     "    let saved: Vec<u8> = []\n    let key = id_key(write.id)\n", TOO_FAR_AHEAD + "    let saved: Vec<u8> = []\n    let key = id_key(write.id)\n"),
    ("a write whose reply has gone is refused if the clock has gone back past its ID", "replies.blood",
     "    let floor: Vec<u8> = []\n", TOO_FAR_AHEAD + "    let floor: Vec<u8> = []\n"),
    ("a reply is cleared too soon", "replies.blood",
     "        if time_of(id) + keep >= ms || old.len() == CLEARED {", "        if time_of(id) + keep / 2 >= ms || old.len() == CLEARED {"),
    ("saving a reply doesn't look for one that's there", "replies.blood",
     "    match look_earlier(m, mut w, r.write, now)? {\n", "    if true { return }\n    match look_earlier(m, mut w, r.write, now)? {\n"),
    ("finish replaces a reply that's there", "replies.blood",
     "        .Same(_) | .Different => fail refused(\"write_id_used\", 0),\n", "        .Same(_) | .Different => {},\n"),
    ("finish keeps a reply for a write that's too old", "replies.blood",
     "        .Expired => fail .WriteExpired,\n", "        .Expired => {},\n"),
    ("a write whose ID got too old while it ran failed because of the storage", "replies.blood",
     "        .Expired => fail .WriteExpired,\n", "        .Expired => fail refused(\"write_expired\", 0),\n"),
    ("a write that's told its ID is no good as it finishes hears that for good", "../run/run.blood",
     "if e.kind is .BadWriteId | .WriteExpired {", "if e.kind is .WriteExpired {"),
    ("a refusal replaces a reply that's there", "replies.blood",
     "        if earlier is .New { save_one_reply(m, mut d, r, now)? }", "        save_one_reply(m, mut d, r, now)?"),
    ("a reply isn't in the log", "finish.blood",
     "        push_reply(mut r, saved, floor)\n", "        let _ = floor\n"),
    # The full check of what the database remembers about itself
    ("the full check doesn't look at the format", "check.blood",
     "value.len() == 4 && std.bytes.load_u32_be(value, 0) == FORMAT", "true"),
    ("the full check doesn't look at the database's ID", "check.blood",
     "value.view_of() == id_key(c.id)", "true"),
    ("the full check only looks at whether the keys can be read", "check.blood",
     "if read_keys(value) is .Some(keys) { are_same_keys(keys, c.keys) } else { false }", "read_keys(value).is_some()"),
    ("the full check only counts the keys", "check.blood",
     "    for i in 0..a.len { if a[i].stopped != b[i].stopped ||", "    for i in 0..0u64 { if a[i].stopped != b[i].stopped ||"),
    ("the full check doesn't look at the floor", "check.blood",
     "value.len() == 16 && hemolith.value.is_v7(id_at(value, 0))", "true"),
    ("the full check takes any floor that's long enough", "check.blood",
     "value.len() == 16 && hemolith.value.is_v7(id_at(value, 0))", "value.len() == 16"),
    ("the full check takes a limit on IDs that can't be opened", "check.blood",
     "c.limit != 0 && (try Maker.starting_after(c.limit)).is_ok()", "c.limit != 0"),
    ("the full check takes a limit on IDs of 0", "check.blood",
     "c.limit != 0 && (try Maker.starting_after(c.limit)).is_ok()", "(try Maker.starting_after(c.limit)).is_ok()"),
    ("the full check doesn't miss a setting", "check.blood",
     "{ c.report(\"missing_setting\", 0, 0, 0, name) }", "{}"),
    ("the full check doesn't miss a piece of the structure", "check.blood",
     "{ c.report(\"missing_setting\", 0, 0, 0, \"piece $i\"); return pieces }", "{ return pieces }"),
    ("the full check doesn't look at a piece that's left over", "check.blood",
     "            is_known = i < pieces\n", "            is_known = i < pieces || true\n"),
    ("the full check doesn't look at the structure's size", "check.blood",
     "std.bytes.load_u64_be(head, 8) != all.len() || !is_same", "!is_same"),
    ("the full check doesn't compare the structures", "check.blood",
     "std.bytes.load_u64_be(head, 8) != all.len() || !is_same", "std.bytes.load_u64_be(head, 8) != all.len()"),
    ("the full check takes any structure that can be read", "check.blood",
     "(try hemolith.schema.save(saved)) is .Ok(again) && again == own", "(try hemolith.schema.save(saved)).is_ok() && own.len() > 0"),
    ("the full check takes any next row number", "check.blood",
     "            is_right = first_free != 0 && first_free <= MOST_ROWS + 1\n", "            is_right = value.len() == 8\n"),
    ("the full check doesn't miss a value that has to be there", "check.blood",
     "        if v.is_missing() && !f.optional { c.report(\"missing_value\", t.number, 0, number, f.name) }\n", ""),
    ("the full check takes a choice that isn't one", "check.blood",
     "        if v is .Enum(choice) { if c.schema.choice_text(choice).is_none() { c.report(\"unknown_choice\", t.number, 0, number, f.name) } }\n", ""),
    ("the full check takes a reference to a row that isn't there", "check.blood",
     "        if real == 0 && !v.is_missing() { c.report(\"points_at_nothing\", t.number, 0, number, f.name) }\n", ""),
    ("the full check takes any row ID", "check.blood",
     "    if !hemolith.value.is_v7(saved.id) { c.report(\"bad_row_id\", t.number, 0, number, \"${saved.id}\") }\n", ""),
    ("the full check gives one problem too many", "check.blood",
     "    if c.problems.len() < c.most {", "    if c.problems.len() <= c.most {"),
    # How requests end
    ("after a save that was refused, nobody waits for what the request read", "finish.blood",
     "        d.is_unsettled = true\n", ""),
    ("`settle` says yes between a save that was refused and its undo", "layer.blood",
     "if !(d[0].phase is .Idle) { fail refused(\"must_undo\", 0) }; settle_all", "if d[0].trees.is_writing() { fail refused(\"must_undo\", 0) }; settle_all"),
    ("the structure can be read between a save that was refused and its undo", "layer.blood",
     "            check_undone(d[0])?\n            let id", "            if false { check_undone(d[0])? }\n            let id"),
    ("an undo forgets that something was saved", "layer.blood",
     "    d.phase = .Idle\n}\n", "    d.phase = .Idle\n    d.is_over = false\n}\n"),
    ("an undone structure change goes in the next record", "writes.blood",
     "    w.record.clear()\n", ""),
    ("an undone request's rows go in the next record", "writes.blood",
     "    if !w.changed.is_empty() { w.changed.clear() }\n", ""),
    ("reads go on after a save", "layer.blood",
     "    if d.is_over { fail fault(\"request_over\", 0) }\n", ""),
    ("a failed change can be carried on with", "layer.blood",
     "    check_open(d)?\n    d.phase = .Failed\n", "    check_open(d)?\n"),
    ("a request can start from another opening's structure", "layer.blood",
     "    if structure.opened != m.s.db.opened || structure.number != number {", "    if structure.number != number {"),
    ("a request can start from an old structure", "layer.blood",
     "    if structure.opened != m.s.db.opened || structure.number != number {", "    if structure.opened != m.s.db.opened {"),
    ("a second layer takes over the first one's request", "layer.blood",
     "    let is_ours = !d[0].is_used\n", "    let is_ours = true\n"),
    ("a failed flush says that nothing was saved", "finish.blood",
     "        if e == hemolith.store.Error.Stopped { fail maybe_saved(e) }\n", ""),
    ("a full disk says that nobody knows", "finish.blood",
     "        if e == hemolith.store.Error.Stopped { fail maybe_saved(e) }\n", "        fail maybe_saved(e)\n"),
    ("every save tidies up", "finish.blood",
     "    forget_waits(m, mut d)\n    //", "    m.s.inner.tidy() ?? {}\n    forget_waits(m, mut d)\n    //"),
    ("a saved write is reported as an error", "finish.blood",
     "    forget_waits(m, mut d)\n    //", "    settle_all(m, mut d)?\n    //"),
    # This one is the store's. After some saves it writes its root again, and after others it doesn't, so there are two of them.
    ("a delete can't use the space that's kept back for it", "finish.blood",
     "if (d.work.has_deletes || d.work.has_drops)", "if d.work.has_drops"),
    ("a database has another ID than its data file", "tables.blood", "    set_up(s, store.id())?\n", "    set_up(s, id)?\n"),
    ("an opening that got no number isn't given a random one", "tables.blood", "open_store(folder, numbered(options)?)?", "open_store(folder, options)?"),
    ("openings with the same random numbers all get the same number", "tables.blood", " ^ std.sync.next_unique_id())\n", ")\n"),
    ("a number that the caller gave isn't used", "tables.blood", "    if o.store.log.opening is .Some(_) { return o }\n", ""),
    ("a database can be made over one that's there", "tables.blood",
     "    if is_set_up(s)? { fail store_error(hemolith.store.Error.AlreadyThere) }\n", ""),
    ("after a change that failed, reads can see half of it", "layer.blood",
     "    if d.phase is .Failed { fail fault(\"must_undo\", 0) }\n", ""),
    ("a damaged floor is used if it's as long as an ID", "replies.blood",
     "        if floor.len() != 16 || !hemolith.value.is_v7(id_at(floor, 0)) {", "        if floor.len() != 16 {"),
    ("a tidy-up that fails after the first save since the last one says that nobody knows", "../store/write.blood", LAST_OF_A_SAVE,
     LOOKS_AT_THE_ROOT + "    if again { s.tidy_if_due()? } else { s.tidy_if_due() ?? {} }\n"),
    ("a tidy-up that fails after a later save says that nobody knows", "../store/write.blood", LAST_OF_A_SAVE,
     LOOKS_AT_THE_ROOT + "    if again { s.tidy_if_due() ?? {} } else { s.tidy_if_due()? }\n"),
    ("nobody waits for what an undone request read", "layer.blood",
     "            .Ok(u) => if (try u.wait(m.s.inner)) is .Err(e) { why = .Some(e) },", "            .Ok(u) => wait_quietly(m.s.inner, move u),"),
    ("a request that changed nothing doesn't wait for what it read", "finish.blood",
     "        end_early(m, mut d)\n        settle_all(m, mut d)?\n        return", "        end_early(m, mut d)\n        return"),
    # The log
    ("rows from before a structure change are logged after it", "structure.blood",
     "    close_rows(mut d.work, cutoff)?\n", ""),
    ("the limit on IDs isn't in the log", "finish.blood",
     "    if d.work.is_limit_new { push_limit(mut r, d.work.limit ?? 0) }\n", ""),
    ("the numbers that are set aside aren't in the log", "record.blood",
     "push_varint(mut r, if reserve.is_new { reserve.first_free } else { 0 })", "push_varint(mut r, 0)"),
    ("a damaged record can say that it's longer than it is", "record.blood",
     "    if at > b.len() || len > b.len() - at { fail bad_record(at) }\n", ""),
    ("a damaged record can have a row number that's too big", "record.blood",
     "        let number = next_number(b, mut at, MOST_ROWS)?\n", "        let number = next_number(b, mut at, std.u64.MAX)?\n"),
    ("a replay forgets the IDs that were used", "record.blood",
     "        if end == 2 { w.put(s, used_tree(table), bytes, []) catch { e => fail store_error(e) } }\n", ""),
    ("the floor isn't in the log", "record.blood",
     "    if floor is .Some(id) {\n        r.push(FLOOR)", "    if floor is .Some(id) && id == std.Uuid.nil() {\n        r.push(FLOOR)"),
    ("a replay only takes the next structure number", "record.blood",
     "    if number <= a.plan.number || number > MOST_STRUCTURES {", "    if number != a.plan.number + 1 {"),
    ("a replay carries on with the old structure", "record.blood",
     "    save_schema(mut w, s, number, bytes) catch { e => fail store_error(e) }\n    a.plan = next\n", "    save_schema(mut w, s, number, bytes) catch { e => fail store_error(e) }\n"),
    # Structure
    ("a structure number is used again after an undo", "structure.blood",
     "    d.common[0].structures = std.num.max(d.common[0].structures, plan.number) + 1\n", "    d.common[0].structures = plan.number + 1\n"),
    ("a structure gets a number that can't be read again", "structure.blood",
     "plan.number) >= MOST_STRUCTURES {", "plan.number) > MOST_STRUCTURES {"),
    ("a table with rows gets a field that every row needs", "structure.blood",
     "        if rows > 0 { fail .NotEmpty { step: i } }\n", "        let _ = rows\n"),
    ("a text index is only refused if there are rows to build it from", "structure.blood",
     "    if new.schema.tables().any({ t => !t.text_indexes.is_empty() }) { fail", "    if steps.any({ x => x.work is .BuildText { .. } }) { fail"),
    ("no text index is refused", "structure.blood",
     "    if new.schema.tables().any({ t => !t.text_indexes.is_empty() }) { fail", "    if false { fail"),
    ("a dropped table leaves its trees", "structure.blood",
     "for tree in [rows_tree(t.number), ids_tree(t.number), used_tree(t.number)]", "for tree in [ids_tree(t.number), used_tree(t.number)]"),
    ("a dropped index leaves its tree", "structure.blood",
     "    let drop = [old.indexes[i].tree for i in unmatched(old, new) if !kept.contains(old.indexes[i].tree)]\n", "    let drop: Vec<u64> = []\n"),
    ("setting the ends of a link builds nothing", "structure.blood",
     "        (.Points(x), .Points(y)) => Points { on_delete: y.on_delete, ..x } == y,", "        (.Points(_), .Points(_)) => true,"),
    ("a new index counts as empty when it isn't", "rebuild.blood",
     "        if new.indexes[i].job is .Points(points) {\n            let slot", "        if !(new.indexes[i].job is .Points(_)) { continue }\n        if new.indexes[i].job is .Points(points) {\n            let slot"),
    ("a session keeps its old structure", "tables.blood",
     "    if number == known { return .None }", "    if number == known || known != 0 { return .None }"),
    # Changes that go through every row
    ("nobody looks at a field that's required now", "rebuild.blood", "        .Missing => x.optional,\n", "        .Missing => true,\n"),
    ("nobody looks for a choice that's gone", "rebuild.blood", "        .Enum(choice) => next.choice_text(choice).is_some(),\n", "        .Enum(_) => true,\n"),
    ("nobody looks for a target that's gone", "rebuild.blood",
     "        .Reference(to) => if x.kind is .Reference(targets) { targets.contains(to.table) } else { false },\n", ""),
    ("a field that's required now doesn't count as stricter", "rebuild.blood", "    if a.optional && !b.optional { return true }\n", ""),
    ("a choice that's gone doesn't make a field stricter", "rebuild.blood",
     "(.Enum(x), .Enum(y)) => x != y || shorter.contains(x),", "(.Enum(x), .Enum(y)) => x != y,"),
    ("a target that's gone doesn't make a field stricter", "rebuild.blood",
     "        (.Reference(x), .Reference(y)) => x != y && x.any({ t => !y.contains(t) }),\n", "        (.Reference(_), .Reference(_)) => false,\n"),
    ("a new field doesn't count as stricter", "rebuild.blood",
     "    let .Some(a) = was else { return true }\n", "    let .Some(a) = was else { return false }\n"),
    ("a value that doesn't fit its new type goes missing", "rebuild.blood", ".Ok(fitted) => .Some(fitted), .Err(_) => .None }", ".Ok(fitted) => .Some(fitted), .Err(_) => .Some(.Missing) }"),
    ("a choice keeps its old number in a new type", "rebuild.blood", "enum_type: number, choice: choices[at].to }))", "enum_type: number, choice: choices[at].from }))"),
    ("a row that's older than a field has nothing in it once it's written again", "entries.blood",
     "        .NotYet => part.before.clone(),\n", "        .NotYet => .Missing,\n"),
    ("a row that gets too long is saved as nothing", "rebuild.blood", "    if written.is_err() { return false }\n", "    let _ = written\n"),
    ("a row that doesn't fit is also counted as too long", "rebuild.blood", "    if job.rewrite is .Some(step) && fits {\n", "    if job.rewrite is .Some(step) {\n"),
    ("a pointer stays in its field's old slot", "rebuild.blood", "    move_pointers(job, mut finds.places.pointers)\n", ""),
    ("a reference that waits isn't moved", "structure.blood", "    move_pending(mut d.work, plan, new, steps, cutoff)?\n", ""),
    ("a row between two batches is skipped", "rebuild.blood", "        from.push(0)\n", "        from[from.len() - 1] = from[from.len() - 1].wrapping_add(1)\n        from.push(0)\n"),
    ("only the first row with a key that's too long is counted", "rebuild.blood", "        if !more { return }\n", "        if !more || finds.has_long { return }\n"),
    ("a key that's too long comes before a row that doesn't fit", "rebuild.blood",
     "        if finds.has_long || job.rewrite.is_none() { continue }\n", "        if finds.has_long { break }\n        if job.rewrite.is_none() { continue }\n"),
    ("saved rows with a missing field clash", "rebuild.blood", "if finds.places.marks[i].is_whole { WHOLE } else { [] }", "if true { WHOLE } else { [] }"),
    ("saved rows that clash aren't looked for", "rebuild.blood", "            if lots.is_unique { lots.look(", "            if false { lots.look("),
    ("the last lot of rows that clash isn't counted", "rebuild.blood", "        lots.end()\n        if lots.clashes", "        if lots.clashes"),
    ("indexes are loaded in the order their tables come", "rebuild.blood", "    builds.sort()\n", ""),
    ("a new type for a reference leaves its links out", "rebuild.blood",
     " && !moved.contains(slot) { continue }", " { continue }"),
    ("a tree that both structures use is dropped after it's built", "structure.blood",
     " if !kept.contains(old.indexes[i].tree)]", "]"),
    ("nobody looks at an enum field that's required now", "rebuild.blood", "        .Missing => x.optional,\n", "        .Missing => x.optional || x.kind is .Enum(_),\n"),
    ("a choice that's in another place keeps its old number", "rebuild.blood",
     "        if at == choices.len || choices[at].from != choice.choice { return .None }\n", "        if choices.len > 0 { return .Some(.Enum(hemolith.value.EnumChoice { enum_type: number, choice: choice.choice })) }\n"),
    # A file in the database's folder that isn't the database's
    ("sorting writes over a file that was there", "../sort/sort.blood", "std.sys.Fs.open(name, .ReadWriteCreateNew)", "std.sys.Fs.open(name, .ReadWriteCreateTrunc)"),
    ("sorting removes the file that was there instead of its own", "../sort/sort.blood", "    std.sys.Fs.remove(name) catch", "    std.sys.Fs.remove(path) catch"),
    ("sorting removes a file that was there first", "../sort/sort.blood",
     "    let taken: u64 = 0\n", "    let taken: u64 = 0\n    std.sys.Fs.remove(path) catch { _ => {} }\n"),
    # Who's to blame. The two kinds of tables work it out separately, so each has the same mistakes.
    ("a stored table blames the first step that asks for anything", "rebuild.blood",
     "    job.blame.lookup(why)\n", "    if !job.blame.contains(why) { return .None }\n    let lowest: Option<u64> = .None\n"
     "    for x in job.blame.keys_view() { let step = job.blame.lookup(x); if lowest is .None || (step ?? 0) < (lowest ?? 0) { lowest = step } }\n    lowest\n"),
    ("a table in memory blames the first step that asks for anything", "../run/memory_structure.blood",
     "        let .CheckRows { why } = steps[i].work else { continue }\n", "        let .CheckRows { why } = steps[i].work else { continue }\n        if why != .Rules { return .Some(i) }\n"),
    ("a stored table counts everything that's wrong with a field together", "rebuild.blood",
     "let key = (slot, steps[i].change)", "let key = (slot, steps[i].change * 0)"),
    ("a table in memory counts everything that's wrong with a field together", "../run/memory_structure.blood",
     "if change == steps[i].change { j } else { i }", "if change <= steps[i].change { j } else { i }"),
    ("a stored table has a refusal for each choice that one change took", "rebuild.blood",
     "blame.insert(why, first.lookup(key) ?? i)", "blame.insert(why, i)"),
    ("a table in memory has a refusal for each choice that one change took", "../run/memory_structure.blood",
     "if change == steps[i].change { j } else { i }", "if false && change == steps[i].change { j } else { i }"),
    ("a stored table doesn't look for what a choice was taken by", "rebuild.blood",
     "    let why = hemolith.schema.Demand.about(slot, v)?\n    job.blame.lookup(why)\n",
     "    let why = hemolith.schema.Demand.about(slot, v)?\n    if !(v is .Enum(_)) { return job.blame.lookup(why) }\n"
     "    for x in job.blame.keys_view() { if x is .Choice { slot: own, .. } && own == slot { return job.blame.lookup(x) } }\n    .None\n"),
    ("a table in memory doesn't look for what a choice was taken by", "../run/memory_structure.blood",
     "if v is .Enum(own) { own.choice == choice } else { false }", "if v is .Enum(own) { own.choice == choice || true } else { false }"),
    ("two fields that one change is about go by slot", "../schema/steps.blood",
     "    for i in 0..now.fields.len() {\n        let f = now.fields[i]\n        let from = slot_before(",
     "    let places = [j for j in 0..now.fields.len()]\n    places.sort_by { a, b => now.fields[a].slot.cmp(now.fields[b].slot) }\n    for i in places {\n        let f = now.fields[i]\n        let from = slot_before("),
    ("a row that's too long comes before a later field", "../run/misfits.blood", "    if slot.is_some() != than_slot.is_some() { return slot.is_some() }\n", ""),
    ("a check that's gone again still has its step", "../schema/apply.blood", "                let _ = d.notes.try_remove(i)\n", ""),
    ("a step in the log forgets which choice it was about", "record.blood",
     "push_varint(mut r, slot.to_u64()); push_varint(mut r, choice.to_u64()) }", "push_varint(mut r, slot.to_u64()); push_varint(mut r, choice.to_u64() * 0) }"),
    ("a step in the log forgets which table it was about", "record.blood",
     "push_varint(mut r, slot.to_u64()); push_varint(mut r, table.to_u64()) }", "push_varint(mut r, slot.to_u64()); push_varint(mut r, table.to_u64() * 0) }"),
    ("a stored table blames a new type for what another change took", "rebuild.blood",
     "finds.misfits.add(to_blame(job, x.slot, v) ?? step, ", "finds.misfits.add(step, "),
    ("a table in memory blames a new type for what another change took", "../run/memory_structure.blood",
     "misfits.add(mem_to_blame(steps, t.number, f.slot, v) ?? step, ", "misfits.add(step, "),
    ("nobody says which change took a choice before the field got its new type", "../schema/steps.blood",
     "if gone.change < moved && gone.was_there {", "if gone.change < moved && !gone.was_there {"),
    ("nobody says which change took a choice from the field's new type", "../schema/steps.blood",
     "                for m in choices { moved_from.insert(m.to, m.from) }\n", ""),
    ("a table that a reference got back is still lost", "../schema/steps.blood",
     "if back.contains(loss.target) { continue }", "if back.is_empty() { continue }"),
    ("nobody says that a dropped table took its links with it", "../schema/apply.blood",
     "            if !points_at(d.schema.tables[i].fields[j].kind, number) { continue }\n", "            if number > 0 { continue }\n"),
    ("a new list of tables is blamed for one that was dropped", "../schema/apply.blood",
     "if !kept.contains(target) && d.schema.table(target).is_some() {", "if !kept.contains(target) {"),
    ("a field's new type is blamed for a table that was dropped", "../schema/apply.blood",
     "[x for x in all if d.schema.table(x).is_some()]", "all.clone()"),
    ("the links in a table's last field are left out when its ends change", "rebuild.blood",
     "slot.to_u64() >= was.slots.len() &&", "slot.to_u64() + 1 >= was.slots.len() &&"),
    ("only the first row with a key that's too long is counted for a later index", "rebuild.blood",
     "        if finds.has_long { continue }\n        for i in", "        if finds.has_long { return }\n        for i in"),
    ("rows whose keys are too long are named to a login that can't read them", "../run/change.blood",
     "to index.\", table, name, rows, unseen)", "to index.\", table, name, rows, [])"),
    ("a reference that lost its table is said to be empty", "../run/change.blood",
     "        .CheckRows { why: .Target { .. } } => \"$has something in ${f.name} from a table that it can't point at any more\",\n", ""),
    ("nobody can stop the sort for a new index", "rebuild.blood", "    if (try cutoff.check()) is .Err(why) { over = .Some(why) }\n", "    let _ = cutoff.check() catch { _ => return true }\n"),
    ("a sort that ran out of time while it merged is called a fault", "rebuild.blood", "is_on(cutoff, mut over) }) catch { e => fail over ?? sort_refusal(e) }\n    defer sorted", "is_on(cutoff, mut over) }) catch { e => fail sort_refusal(e) }\n    defer sorted"),
    ("a sort that ran out of time while an index was loaded is called a fault", "rebuild.blood", "is_on(cutoff, mut over) }) catch { e => fail over ?? sort_refusal(e) }\n}", "is_on(cutoff, mut over) }) catch { e => fail sort_refusal(e) }\n}"),
    ("a sort that ran out of time in the middle of the rows is called a fault", "rebuild.blood", "is_on(cutoff, mut over) }) catch { e => fail over ?? sort_refusal(e) }\n        }", "is_on(cutoff, mut over) }) catch { e => fail sort_refusal(e) }\n        }"),
    ("nobody can stop the sort in the middle of the rows", "rebuild.blood", "finds.places.key(i), value, { => is_on(cutoff, mut over) })", "finds.places.key(i), value, { => true })"),
    ("nobody can stop the merging for a new index", "rebuild.blood", "sorter.finish({ => is_on(cutoff, mut over) })", "sorter.finish({ => true })"),
    ("nobody can stop the sort while an index is loaded", "rebuild.blood", "    sorted.next({ => is_on(cutoff, mut over) })", "    sorted.next({ => true })"),
    ("nobody can stop a change while it goes through short rows", "rebuild.blood", "                    pace.step(bytes.len(), cutoff)?\n", ""),
    ("nobody can stop a change while it loads an index", "rebuild.blood", "            pace.step(sorted.key().len() + sorted.value().len(), cutoff)?\n", ""),
    ("a stop that comes just before the rows refuse a change is forgotten", "rebuild.blood", " { cutoff.check()? }\n            fail e\n", " {}\n            fail e\n"),
    ("a slow change never looks at the time", "rebuild.blood", "    p.count = 0\n    p.bytes = 0\n    cutoff.check()?\n", "    p.count = 0\n    p.bytes = 0\n    let _ = cutoff\n"),
    ("a structure with a table that's still to come isn't in the log", "structure.blood",
     "    push_structure(mut d.work.record, new.number, bytes, steps)\n",
     "    if !next.tables().any({ t => t.version == 0 }) { push_structure(mut d.work.record, new.number, bytes, steps) }\n"),
    ("a replay leaves the rows as they were", "structure.blood",
     "start_move(mut w, s, old, new, steps, sorting, hemolith.run.Cutoff {})?", "start_move(mut w, s, old, new, [], sorting, hemolith.run.Cutoff {})?"),
    ("nothing is tidied after a slow change", "finish.blood", "    if is_slow { m.s.inner.tidy() ?? {} }\n", "    let _ = is_slow\n"),
    ("dropping something can't use what's kept back on a full disk", "finish.blood", "(d.work.has_deletes || d.work.has_drops)", "d.work.has_deletes"),
    ("a request that adds something can use what's kept back on a full disk", "finish.blood", " && !d.work.has_additions { .Frees }", " { .Frees }"),
    ("pieces of a structure are left over when it gets smaller", "meta.blood",
     "    for i in pieces..std.num.min(std.num.max(before, pieces), MOST_PIECES) { let _ = w.delete(s, META, piece_key(i))? }\n", ""),
    ("the error for a bad structure says what's in it", "structure.blood",
     "{ refused(\"bad_schema\", 0) }", "{ .Failed(hemolith.run.ReadError { code: \"bad_schema\", at: 0, detail: _e.message() }) }"),
    ("the error for a damaged structure says what's in it", "meta.blood",
     "        .Refused(_) => fault(\"damaged_schema\", 0),\n", "        .Refused(why) => hemolith.run.ReadError { code: \"damaged_schema\", at: 0, detail: why.message() },\n"),
    # Reads
    ("an ID with no row is left out of the order", "reads.blood",
     "number, mut batch)? { fail damaged_row(number) }\n            if batch.id", "number, mut batch)? { continue }\n            if batch.id"),
    ("rows in order of ID can be read after a change that failed", "layer.blood",
     "{ check_reading(is_ours, d[0])?; read_in_order(", "{ read_in_order("),
    ("a row in order of ID isn't checked for that ID", "reads.blood",
     "            if batch.id(batch.len() - 1) != id { fail damaged_row(number) }\n", ""),
    ("an entry that isn't an ID is left out of the order", "reads.blood",
     "d.trees.part.value(i)) else { fail fault(\"damaged_entry\", ids_tree(table)) }", "d.trees.part.value(i)) else { continue }"),
    ("nobody looks how long an ID is", "reads.blood",
     "    if key.len() != 16 { return .None }\n    let number", "    if key.len() < 16 { return .None }\n    let number"),
    ("a full batch of rows in order of ID says there's no more", "reads.blood",
     "ids_tree(table)) }\n            if !is_first && !batch.has_room() { return true }", "ids_tree(table)) }\n            if !is_first && !batch.has_room() { return false }"),
    ("the first look at the order of ID copies more IDs than the batch takes", "reads.blood",
     "ids_spot(t), from, to, way, std.num.min(A_FEW, batch.room().saturating_add(1)))?", "ids_spot(t), from, to, way, A_FEW)?"),
    ("a later look at the order of ID copies more IDs than the batch still takes", "reads.blood",
     "ids_spot(t), from, to, way, batch.room().saturating_add(1))?", "ids_spot(t), from, to, way, MOST_COPIED)?"),
    ("damage right after a full batch is jumped over", "reads.blood",
     "            // Before asking for room, because", "            if !is_first && !batch.has_room() { return true }\n            // Before asking for room, because"),
    ("only the first part of the order of ID is read", "reads.blood",
     "        if !more { return false }\n        more = d.trees.next_part", "        if more || !more { return false }\n        more = d.trees.next_part"),
    ("a stretch of IDs has no end", "reads.blood",
     "if ids.to.is_some() { .Some(end) } else { .None }", "if ids.to.is_some() && end.len() == 0 { .Some(end) } else { .None }"),
    ("a stretch of IDs is always read forwards", "reads.blood",
     "let way: hemolith.pages.Direction = if backwards { .Backwards } else { .Forwards }", "let way: hemolith.pages.Direction = if backwards && table == 0 { .Backwards } else { .Forwards }"),
    ("a range gives its last row again", "reads.blood",
     "            d.from.push_bytes(place.bytes)\n            d.from.push(0)\n", "            d.from.push_bytes(place.bytes)\n"),
    ("a scan stops at a long row", "reads.blood",
     "                if i > 0 && !batch.has_room() { return true }\n", "                if i > 0 { return false }\n"),
    ("a full batch says there's no more", "reads.blood",
     "    }\n    more\n}\n\nfn read_get", "    }\n    more && batch.has_room()\n}\n\nfn read_get"),
    ("a walk backwards gives the last entry of each part again", "sources.blood",
     "from, .Some(mark), way, most) }", "from, to, way, most) }"),
    ("targets are lost when it jumps to the next one", "reads.blood",
     "                next = first_above(.Some(number))\n                return false", "                return false"),
    ("a walk gives the last entry of each part again", "sources.blood",
     "        mark.push(0)\n", ""),
    ("a walk skips entries between two parts", "sources.blood",
     "        mark.push(0)\n", "        mark[mark.len() - 1] = 255\n"),
    # Requests that are told to give up, or run out of time
    ("a write that's stopped goes on record", "finish.blood",
     "    cutoff.check()?\n    hand_over(m, mut d, now, r, room)?\n", "    let cut = try cutoff.check()\n    hand_over(m, mut d, now, r, room)?\n    cut?\n"),
    ("it looks again after the save has been handed over", "finish.blood",
     "    hand_over(m, mut d, now, r, room)?\n", "    hand_over(m, mut d, now, r, room)?\n    cutoff.check()?\n"),
    ("`finish` never looks while it counts one row's links", "finish.blood",
     "find_users(m, plan, mut d, i, row, cutoff) { x => in_the_way", "find_users(m, plan, mut d, i, row, hemolith.run.Cutoff {}) { x => in_the_way"),
    ("`finish` never looks between deleted rows", "finish.blood",
     "        for row in used {\n            cutoff.check()?\n", "        for row in used {\n"),
    ("`finish` never looks at a deleted row that a reference can't point at", "finish.blood",
     "        for row in used {\n            cutoff.check()?\n            if !can_point_at(plan.indexes[i], row.table) { continue }\n",
     "        for row in used {\n            if !can_point_at(plan.indexes[i], row.table) { continue }\n            cutoff.check()?\n"),
    ("`finish` never looks while it finds out which tables lost a row", "finish.blood",
     "    for row in d.work.gone.keys_view() {\n        cutoff.check()?\n", "    for row in d.work.gone.keys_view() {\n"),
    ("`finish` goes through every deleted row for every reference", "finish.blood",
     "        if !lost.any({ t => can_point_at(plan.indexes[i], t) }) { continue }\n", ""),
    ("`finish` never looks between keys", "finish.blood",
     "        cutoff.check()?\n        let end = d.kit.ends[n]\n", "        let end = d.kit.ends[n]\n"),
    ("`finish` never looks while it works out which clash to name", "finish.blood",
     "        cutoff.check()?\n        let .Some(t) = plan.table_at(row.table)", "        let .Some(t) = plan.table_at(row.table)"),
    ("`finish` never looks between references that wait", "finish.blood",
     "            cutoff.check()?\n            if still_waiting", "            if still_waiting"),
    ("building the record never looks", "record.blood",
     "            if i % 1024 == 1023 { cutoff.check()? }\n", ""),
    ("`delete` never looks", "layer.blood",
     "table, numbers, most, cutoff, mut cleared, mut pointed_from)", "table, numbers, most, hemolith.run.Cutoff {}, mut cleared, mut pointed_from)"),
    ("`delete` never looks while it finds out which tables lost a row", "writes.blood",
     "    for row in doomed.keys_view() {\n        cutoff.check()?\n        if !lost", "    for row in doomed.keys_view() {\n        if !lost"),
    ("`delete` never looks between the rows that something could point at", "writes.blood",
     "                cutoff.check()?\n                if row.table != table { continue }\n", "                if row.table != table { continue }\n"),
    ("`delete` never looks at a row that a cascade took from another table", "writes.blood",
     "                cutoff.check()?\n                if row.table != table { continue }\n", "                if row.table != table { continue }\n                cutoff.check()?\n"),
    ("following links never looks", "writes.blood",
     "        if !more { return false }\n        cutoff.check()?\n", "        if !more { return false }\n"),
    ("taking rows out never looks", "writes.blood",
     "        cutoff.check()?\n        remove_row(", "        remove_row("),
    ("clearing references never looks", "writes.blood",
     "    for row in rows {\n        cutoff.check()?\n", "    for row in rows {\n"),
    ("dropping trees never looks", "structure.blood",
     "        cutoff.check()?\n        d.trees.write[0].drop_tree", "        d.trees.write[0].drop_tree"),
    ("`begin` queues for a turn after it was told to stop", "layer.blood",
     "    let w = take_turn(m, mut d, cutoff)?\n", "    let w = m.s.inner.begin() catch { e => fail store_refusal(e) }\n"),
    ("a refusal that has to be kept queues for a turn and never looks", "replies.blood",
     "    let w = take_turn(m, mut d, cutoff)?\n", "    let w = m.s.inner.begin() catch { e => fail store_refusal(e) }\n"),
    ("a refusal is kept, and then says that it gave up", "replies.blood",
     "{ save_one_reply(m, mut d, r, now)? }\n", "{ save_one_reply(m, mut d, r, now)? }\n        cutoff.check()?\n"),
    ("`begin` never looks while it waits for its turn", "layer.blood",
     "    loop {\n        cutoff.check()?\n        match move (try m.s.inner.begin_within", "    cutoff.check()?\n    loop {\n        match move (try m.s.inner.begin_within"),
    ("`begin` waits too long between looks", "layer.blood", "TURN_WAIT_MS: i64 = 50", "TURN_WAIT_MS: i64 = 400"),
    ("a store that stops looks like a turn that hasn't come", "layer.blood",
     "            .Err(e) => fail store_refusal(e),\n        }\n    }\n}", "            .Err(_) => fail .Stopped,\n        }\n    }\n}"),
    ("`begin` doesn't look once it has its turn", "layer.blood",
     "    if (try cutoff.check()) is .Err(why) {", "    if (try hemolith.run.Cutoff {}.check()) is .Err(why) {"),
    ("`begin` gives up and keeps its turn", "layer.blood",
     "                    d.unsure.push_linear(w.give_up(m.s.inner, ()))\n                    fail why\n", "                    d.trees.write.push_linear(w)\n                    fail why\n"),
    ("a write that's cut short forgets the replies it was going to clear", "layer.blood",
     "    if !d.common.is_empty() { d.common[0].oldest = .None }\n", ""),
    ("a big sort loses its place between two stretches", "finish.blood",
     "        width *= 2\n", "        width *= 4\n"),
    ("a big sort never looks", "finish.blood",
     "                if sorted.len() % SORTED_AT_ONCE == 0 { cutoff.check()? }\n", ""),
    # What the third review found that no test noticed
    ("`finish` never looks between one reference and the next", "finish.blood",
     "    for i in 0..plan.indexes.len() {\n        cutoff.check()?\n        let .Points(points)", "    for i in 0..plan.indexes.len() {\n        let .Points(points)"),
    ("`delete` never looks while it reads the rows it was given", "writes.blood",
     "    for number in numbers {\n        cutoff.check()?\n        let row = RowKey", "    for number in numbers {\n        let row = RowKey"),
    ("after a save that nobody knows about, reads come from before it", "layer.blood",
     "        if done is .Ok(_) | .Err(.MaybeSaved(_)) {\n            d[0].phase = .Idle\n            d[0].is_over = true\n        } else { d[0].plan = own }",
     "        if done is .Ok(_) {\n            d[0].phase = .Idle\n            d[0].is_over = true\n        } else if done is .Err(.MaybeSaved(_)) { d[0].phase = .Idle } else { d[0].plan = own }"),
    ("a refusal that's kept while a request is open waits for that request's turn", "replies.blood",
     "    if d.phase is .Open | .Failed { fail refused(\"already_begun\", 0) }\n", ""),
    ("the full check takes any 16 bytes as a write ID", "check.blood",
     "value.len() < FINGERPRINT || !hemolith.value.is_v7(id_at(key, 0)) {", "value.len() < FINGERPRINT {"),
    ("the full check doesn't look at which version of its table a row is from", "check.blood",
     "    if row.version > t.version || form.is_err() {", "    if form.is_err() {"),
    ("the full check doesn't look at the form of a row's values", "check.blood",
     "    if row.version > t.version || form.is_err() {", "    if row.version > t.version {"),
    ("the full check doesn't look at what's kept with an ID that's been used up", "check.blood",
     "if key.len() != 16 || !is_empty { c.report(\"bad_used_id\"", "if key.len() != 16 { c.report(\"bad_used_id\""),
    ("a damaged link is read as a link to nothing", "reads.blood",
     "        let .Some(across) = across_in(bytes) else { is_bad = true; return false }\n        batch.add_link(",
     "        let across = across_in(bytes) ?? Across { other: 0, side: 1 }\n        batch.add_link("),
    # The saving test used to let this one through. Saves would save the root again for nothing, and if that failed, an app would hear that
    # nobody knows about a write that was safe.
    ("the store forgets that a tidy-up has told the root how long the log's files are", "../store/tidy.blood",
     "        d.known = known\n        d.tidied += 1\n", "        d.known = Known { sizes: d.known.sizes, reached: known.reached }\n        d.tidied += 1\n"),
    # The structure that sessions share
    ("a shared structure is used whatever its number is", "tables.blood", "    if number == known { return .None }", "    if known != 0 { return .None }"),
    ("a newer structure is used for an older moment", "tables.blood",
     "    if newest.with({ p => p.number }) == number { return .Some(move newest) }\n", "    if newest.with({ p => p.number }) >= number { return .Some(move newest) }\n"),
    ("what a request changes the structure to is shared before it's saved, and its number is used again", "structure.blood",
     "    d.common[0].structures = std.num.max(d.common[0].structures, plan.number) + 1\n    let new = Plan.of(d.common[0].structures, next.clone())\n",
     "    d.common[0].structures = plan.number + 1\n    let new = Plan.of(d.common[0].structures, next.clone())\n"
     "    std.sync.Shared.release(share_plan(m.s.db, Plan.of(d.common[0].structures, next.clone())))\n"),
    ("a session starts with the newest structure and never looks at the moment", "tables.blood",
     "    let known = s.plan.with { p => p.number }\n",
     "    let taken = s.db.newest.with { mut newest => newest.share() }\n    let is_newer = taken.with { p => p.number } > s.plan.with { p => p.number }\n"
     "    std.sync.Shared.release(std.mem.replace(mut s.plan, move taken))\n    if is_newer { return Moment { s, snapshot: s.inner.read() catch { e => fail store_error(e) } } }\n"
     "    let known = s.plan.with { p => p.number }\n"),
    ("a start goes round again once it has the new structure", "tables.blood",
     "        .Ok(.Some(plan)) => std.sync.Shared.release(std.mem.replace(mut s.plan, move plan)),\n",
     "        .Ok(.Some(plan)) => {\n            snapshot.close()\n            std.sync.Shared.release(std.mem.replace(mut s.plan, move plan))\n            return s.start()?\n        },\n"),
    ("a start goes round again if it had to work out the new structure", "tables.blood",
     "    .Some(share_plan(db, newer))\n}\n", "    std.sync.Shared.release(share_plan(db, newer))\n    newer_plan(db, n, known)?\n}\n"),
    ("a start drops the new structure and goes on with the one it knew", "tables.blood",
     "std.sync.Shared.release(std.mem.replace(mut s.plan, move plan))", "std.sync.Shared.release(move plan)"),
    ("a request that's running goes by the newest structure", "layer.blood",
     "            if known.id != id { known = hemolith.run.Structure { id, schema: plan.schema.clone() } }\n",
     "            if known.id != id { known = hemolith.run.Structure { id, schema: here.s.db.newest.with { mut newest => newest.with { p => p.schema.clone() } } } }\n"),
    ("the structure of a change that was undone is shared", "layer.blood", "    d.plan = []\n    d.work.clear()\n    d.phase = .Idle\n}\n",
     "    let undone = std.mem.take(mut d.plan)\n    for i in 0..undone.len() { std.sync.Shared.release(share_plan(m.s.db, undone[i].clone())) }\n    d.work.clear()\n    d.phase = .Idle\n}\n"),
    ("an older structure takes the place of a newer one", "tables.blood", "        if newest.with({ p => p.number }) < number {", "        if newest.with({ p => p.number }) != number {"),
    ("new sessions never get a newer structure, so each one works it out", "tables.blood", "        if newest.with({ p => p.number }) < number {", "        if newest.with({ p => p.number }) == 0 {"),
    ("two sessions that work out the same structure both keep their own", "tables.blood", "    if other.with({ p => p.number }) == number {", "    if other.with({ p => p.number }) > std.u64.MAX - 1 {"),
    ("a session starts with a structure of its own, so it's worked out for each one", "tables.blood",
     "    let plan = db.newest.with { mut newest => newest.share() }\n    Session {", "    let plan = std.sync.Shared.new(Plan.nothing())\n    Session {"),
]


def test(folder, names):
    """Runs the tests with these words in their names, and answers with Blood's own report."""
    env = dict(os.environ, BLOOD_NO_VERDICT_CACHE="1", BLOOD_JOBS=os.environ.get("BLOOD_JOBS", "4"), BLOOD_TEST_TIMEOUT_MS="90000")
    command = [*THROUGH, "blood", "--db", str(folder / "cache"), "--json", "test", str(PACKAGE)]
    for name in names:
        command += ["-k", f"hemolith.tables.{name}"]
    run = subprocess.run(command, cwd=folder, env=env, capture_output=True, text=True)
    try:
        return json.loads(run.stdout)
    except ValueError:
        return {"passed": 0, "failed": 0, "refused": 1, "choices": [], "refusals": [{"why": run.stdout + run.stderr}]}


def why(choice):
    """What a failed test said, on one line. A test can fail for a reason that has nothing to do with the mistake, and this shows it."""
    seen = choice["observation"]
    said = " ".join((seen["stderr"] + " " + seen["detail"]).split())
    return said.replace(f"assert failed in hemolith.tables:{choice['name']} ", "assert failed ")[:300]


def copy_workspace(base, name):
    folder = Path(base) / name
    folder.mkdir()
    for f in ("workspace.blood", "package.lock"):
        shutil.copy(WORKSPACE / f, folder)
    shutil.copytree(WORKSPACE / "hemolith", folder / "hemolith", ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    return folder


def plant(folders, mistake, everything):
    """Answers with what went wrong, or "", and the tests that noticed."""
    what, file, old, new = mistake
    folder = folders.get()
    path = folder / PACKAGE / file
    code = path.read_text()
    try:
        if code.count(old) != 1:
            return f"this code is there {code.count(old)} times", []
        path.write_text(code.replace(old, new))
        for names in [BY_HAND + THE_REST] if everything else [BY_HAND, THE_REST]:
            report = test(folder, names)
            if report["refused"]:
                whys = [r["why"] for r in report["refusals"]] + [c["refusal"] for c in report["choices"] if c["refusal"]]
                return "the broken code doesn't compile: " + whys[0][:600], []
            stops = [(c["name"].removeprefix("hemolith.tables."), c["observation"]["stop"]) for c in report["choices"]]
            noticed = [f"{name}\n            {why(c)}" for (name, stop), c in zip(stops, report["choices"]) if stop == "Failed"]
            if noticed:
                return "", noticed
            # Running out of time isn't noticing: a busy machine could do that to any test.
            unsure = [f"{name} ({stop})" for name, stop in stops if stop != "Complete"]
            if unsure:
                return "a test stopped without passing or failing: " + ", ".join(unsure), []
        return "no test noticed", []
    finally:
        path.write_text(code)
        folders.put(folder)


def main():
    args = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    args.add_argument("--only", action="append", help="plant only the mistakes with these words in their description")
    args.add_argument("--at-once", type=int, default=6, help="how many to run at the same time")
    args.add_argument("--everything", action="store_true", help="run every test for every mistake")
    args.add_argument("--through", default="", help="a command that runs each `blood` command, such as one that waits for free memory")
    args = args.parse_args()
    THROUGH[:] = shlex.split(args.through)
    chosen = [m for m in MISTAKES if not args.only or any(words in m[0] for words in args.only)]
    for what, file, old, _ in chosen:
        count = (WORKSPACE / PACKAGE / file).read_text().count(old)
        if count != 1:
            print(f"The code for this one is there {count} times: {what}")
    started = time.monotonic()
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-") as base:
        first = copy_workspace(base, "copy-0")
        report = test(first, BY_HAND + THE_REST)
        if report["failed"] or report["refused"] or not report["passed"]:
            sys.exit("the tests have to pass before planting anything: " + json.dumps(report["refusals"])[:2000])
        print(f"{report['passed']} tests pass with nothing planted.\n", flush=True)
        # Each copy is used for one mistake after another, so that only what changed is compiled again.
        folders = queue.Queue()
        folders.put(first)
        for n in range(1, args.at_once):
            folders.put(Path(shutil.copytree(first, Path(base) / f"copy-{n}")))
        with ThreadPoolExecutor(args.at_once) as pool:
            results = pool.map(lambda mistake: plant(folders, mistake, args.everything), chosen)
            for mistake, (problem, noticed) in zip(chosen, results):
                print(("PROBLEM " if problem else "noticed ") + mistake[0])
                if problem:
                    problems += 1
                    print("        " + problem)
                for name in noticed:
                    print("        by: " + name)
                sys.stdout.flush()
    print(f"\n{len(chosen) - problems} of {len(chosen)} mistakes noticed, in {time.monotonic() - started:.0f} seconds.")
    sys.exit(1 if problems or not chosen else 0)


if __name__ == "__main__":
    main()
