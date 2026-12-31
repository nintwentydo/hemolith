"""The mistakes that `plant_mistakes.py` puts in hemolith.tables, one at a time.

Each is what the code would get wrong, what's most likely to notice, then the changes: a file, the code that's there and what goes in its
place. `ROWS` is for what a request is told or leaves behind, so the random histories go first. `SAVING` is for power cuts, failures
and waiting, so `power_tests.blood` goes first. Whichever goes first, the others get a turn if it sees nothing.
"""
ROWS, SAVING = "rows", "saving"

WRITES, FINISH, REPLIES, IDS = "writes.blood", "finish.blood", "replies.blood", "ids.blood"
READS, LAYER, RECORD, STRUCTURE, ENTRIES, OPEN = "reads.blood", "layer.blood", "record.blood", "structure.blood", "entries.blood", "tables.blood"
SOURCES = "sources.blood"
TIDY, ROOTS = "../store/tidy.blood", "../store/roots.blood"

# Code that several mistakes change
END_EARLY_AND_WAIT = """        // Nothing to save, but what it read still has to be safe before anyone hears about it.
        end_early(m, mut d)
        settle_all(m, mut d)?
"""
KEPT_OR_WAITING = """    if saved is .Ok(.New) | .Err(.MaybeSaved(_)) { return saved? }
    end_early(m, mut d)
    settle_all(m, mut d)?
"""
BEGIN_WAITS = "            w.give_up(m.s.inner, ()).wait(m.s.inner) catch { e => fail store_refusal(e) }\n            fail why\n"
FOR_READING = """    // It sees everything through its own write.
    if d.trees.is_writing() { return }
    check_undone(d)?
    if d.is_over { fail fault("request_over", 0) }
"""
COVER_KEPT = "    if !d.common.is_empty() { if d.common[0].maker.newest() is .Some(id) { cover_id(m, mut d, id)? } }\n"
TOO_FAR_AHEAD = "    if time_of(write.id) > ms + MOST_AHEAD { fail .BadWriteId }\n"
BLAME = "    job.blame.lookup(why)\n"
CLOSED = """    w.earlier.append_copy(w.changed.keys())
    w.changed.clear()
"""
PAGES_LENGTH = "    let pages = store.with_desk { mut d => d.length() }\n"
NEXT_ROOT = "    let saved = Saved { number: state.number, generation: last.generation + 1, names: state.names, map, pages, mark }\n"
NO_ROOM = "                if i > 0 && !batch.has_room() { return true }\n"
AFTER_THE_LAST = "        d.from.push_bytes(number_key(n))\n        d.from.push(0)\n    }\n    batch.start_row()\n"
SCANNED_TREE = "    let tree = t.still(m, name, spot)?\n    tree.part_onto("

MISTAKES = [
    # Waiting until it's safe
    ("nothing waits", SAVING, (LAYER, "    while !d.unsure.is_empty_linear() {\n", "    while !d.unsure.is_empty_linear() && !d.is_used {\n")),
    ("whoever waited isn't told that it failed", SAVING, (LAYER, "    if why is .Some(e) { fail maybe_saved(e) }\n", "")),
    ("whoever waited is told that nothing was saved", SAVING, (LAYER, "    if why is .Some(e) { fail maybe_saved(e) }\n", "    if why is .Some(e) { fail store_refusal(e) }\n")),
    ("a request with nothing to save doesn't wait", SAVING, (FINISH, END_EARLY_AND_WAIT, "        end_early(m, mut d)\n")),
    ("a kept refusal's earlier copy doesn't wait", SAVING, (REPLIES, KEPT_OR_WAITING, KEPT_OR_WAITING.replace("    settle_all(m, mut d)?\n", ""))),
    ("settle doesn't wait", SAVING, (LAYER, "fail refused(\"must_undo\", 0) }; settle_all(here, mut d[0])? }", "fail refused(\"must_undo\", 0) } }")),
    ("a changed structure is reported before it's safe", SAVING, (LAYER, BEGIN_WAITS, "            d.unsure.push_linear(w.give_up(m.s.inner, ()))\n            fail why\n")),
    ("a changed structure is reported even if it's lost", SAVING, (LAYER, BEGIN_WAITS, "            wait_quietly(m.s.inner, w.give_up(m.s.inner, ()))\n            fail why\n")),
    ("a save that worked is reported as an error if something it waited for failed", SAVING, (FINISH, "    forget_waits(m, mut d)\n    //", "    d.is_unsettled = true\n    settle_all(m, mut d)?\n    //")),
    ("what writes share comes back after the next one has begun", SAVING,
     (FINISH, "    give_common(m, mut d)\n    let done = try w.finish(m.s.inner, now, record, room)\n", "    let done = try w.finish(m.s.inner, now, record, room)\n    give_common(m, mut d)\n")),

    # The store's, about flushes that run beside something else. The first only shows if a flush that fails also loses what was written while it
    # ran, and the second if a length that the file reached meanwhile isn't safe.
    ("a tidy-up trusts its flush after somebody else's failed", SAVING,
     (TIDY, "    // Whoever flushed last may have lost some of this caller's pages.\n    if s.is_stopped() { fail Error.Stopped }\n", ""),
     (ROOTS, "        // It may have stopped since the last flush, and then nothing more is written.\n        if s.is_stopped() { fail Error.Stopped }\n", "")),
    ("a root counts on a length that came after its flush began", SAVING, (TIDY, PAGES_LENGTH, ""), (TIDY, NEXT_ROOT, PAGES_LENGTH + NEXT_ROOT)),

    # The four faults that these checks found, with the code as it was
    ("after a structure change, only the references that restrict now are looked at", ROWS,
     (FINISH, "if points.on_delete != .Restrict && !d.work.is_restructured { continue }", "if points.on_delete != .Restrict { continue }")),
    ("an undo forgets that the moment is older than what was saved", ROWS,
     (LAYER, "    d.plan = []\n    d.work.clear()\n    d.phase = .Idle\n", "    d.plan = []\n    d.work.clear()\n    d.phase = .Idle\n    d.is_over = false\n")),
    ("a kept refusal leaves the limit on IDs alone", ROWS, (REPLIES, COVER_KEPT, "")),
    ("a save that nobody knows about says that it failed", SAVING, (FINISH, "        if e == hemolith.store.Error.Stopped { fail maybe_saved(e) }\n", "")),

    # Row IDs
    ("an ID that Hemolith made can be used again after its row goes", ROWS, (WRITES, "    if is_ours(m.s.db.keys, table, id) { fail .IdTaken { table, id } }\n", "")),
    ("an ID that an app made can be used again after its row goes", ROWS, (WRITES, "    let is_used = !is_ours(m.s.db.keys, row.table, id)\n", "    let is_used = false\n")),
    ("an app's ID is taken if the row is gone, and not if it's there", ROWS, (WRITES, "    if is_here { fail .IdTaken { table, id } }\n", "")),
    ("an ID that Hemolith made counts as an app's when its row goes", ROWS, (WRITES, "    let is_used = !is_ours(m.s.db.keys, row.table, id)\n", "    let is_used = true\n")),
    ("an ID that's ours in one table is ours in every table", ROWS,
     (IDS, "[(table >> 24).to_u8(), (table >> 16 & 255).to_u8(), (table >> 8 & 255).to_u8(), (table & 255).to_u8(),", "[0, 0, 0, 0,")),
    ("the limit on IDs stays where it was first put", ROWS, (IDS, "    if time < limit { .None }", "    if limit != 0 { .None }")),
    ("IDs start again from the clock when the database is opened", ROWS, (OPEN, "Maker.starting_after(known.ids)", "Maker.starting_after(0)")),
    ("the limit on IDs isn't in the log", SAVING, (FINISH, "    if d.work.is_limit_new { push_limit(mut r, d.work.limit ?? 0) }\n", "")),

    # Row numbers
    ("the last number that's set aside is one too few", ROWS, (WRITES, "    if number >= reserve.first_free {", "    if number > reserve.first_free {")),
    ("the numbers set aside aren't in the log", SAVING, (RECORD, "if reserve.is_new { reserve.first_free } else { 0 }", "0")),
    ("a dropped table leaves its row numbers behind", ROWS, (STRUCTURE, "        let _ = w.delete(s, META, next_key(t.number)) catch { e => fail store_refusal(e) }\n", "")),

    # Unique rules
    ("a row that changes to a key that's taken isn't noticed", ROWS,
     (ENTRIES, "if kit.is_noting && plan.indexes[index].job", "if kit.is_noting && kit.was.marks.is_empty() && plan.indexes[index].job")),
    ("rows with a missing value clash", ROWS, (ENTRIES, "        if v.is_missing() { is_whole = false }\n", "")),
    ("a pair counts as different the other way round", ROWS,
     (ENTRIES, "    if plan.indexes[at].either_way is .Some((first, second)) { put_in_order(mut p, start, first, second) }\n", "")),
    ("a clash names a rule that another row broke", ROWS, (FINISH, "            if second == 0 { continue }\n", "")),
    ("only the newest key is looked at", ROWS, (ENTRIES, "    kit.suspects.push_u32_be(rule)\n", "    kit.suspects.clear()\n    kit.ends.clear()\n    kit.suspects.push_u32_be(rule)\n")),

    # Deletes
    ("a cascade stops after one step", ROWS, (WRITES, "        let row = doomed.keys_view()[next]\n        next += 1\n", "        let row = doomed.keys_view()[next]\n        next = doomed.len()\n")),
    ("a cascade takes one row too many", ROWS, (WRITES, "                    if doomed.len() >= most { return false }\n", "                    if doomed.len() > most { return false }\n")),
    ("rows that are cleared don't count towards the most", ROWS, (WRITES, "if own.is_empty() && doomed.len() + slots.len() >= most", "if own.is_empty() && slots.len() >= most")),
    ("only one reference is cleared in each row", ROWS, (WRITES, "                own.push(slot)\n", "                own = [slot]\n")),
    ("a row that was cleared isn't given back", ROWS, (WRITES, "        cleared.push(hemolith.run.RowAt { table: row.table, number: row.number })\n", "")),
    ("a delete leaves the rows it cascades to out of its count", ROWS,
     (WRITES, "    let next: u64 = 0\n    while next < doomed.len() {", "    let own = doomed.len()\n    let next: u64 = 0\n    while next < doomed.len() {"),
     (WRITES, "    doomed.len()\n}", "    own\n}")),
    ("a delete counts a row once for every way that leads to it", ROWS,
     (WRITES, "    let next: u64 = 0\n    while next < doomed.len() {", "    let again: u64 = 0\n    let next: u64 = 0\n    while next < doomed.len() {"),
     (WRITES, "                if !doomed.contains(x) {", "                if doomed.contains(x) { again += 1 } else {"),
     (WRITES, "    doomed.len()\n}", "    doomed.len() + again\n}")),
    ("a delete counts the rows it cleared", ROWS, (WRITES, "    doomed.len()\n}", "    doomed.len() + cleared.len()\n}")),
    ("a delete counts a row each time it's asked for", ROWS, (WRITES, "    doomed.len()\n}", "    std.num.max(doomed.len(), numbers.len)\n}")),
    ("a link counts for its other end too", ROWS, (WRITES, "                if across.side & points.side == 0 { continue }\n", "")),
    ("the count of rows in the way stops at how many are named", ROWS, (FINISH, "    w.count += 1\n", "    w.count = std.num.min(w.count + 1, hemolith.run.MOST_BLOCKERS_SHOWN)\n")),
    ("the rows in the way that are named aren't the lowest", ROWS, (FINISH, "    if at >= hemolith.run.MOST_BLOCKERS_SHOWN { return }\n", "    if w.count > hemolith.run.MOST_BLOCKERS_SHOWN { return }\n")),
    ("a reference to a row that's just gone isn't in the way if it's new", ROWS, (FINISH, "        let was_deleted = d.work.gone_ids.contains(target)\n", "        let was_deleted = false\n")),

    # References to rows that aren't there yet
    ("a reference to a row that isn't there is saved", ROWS, (FINISH, "            if is_first { missing = .Some((each, to)) }\n", "            if is_first && each.index == 0 { missing = .Some((each, to)) }\n")),
    ("a row that arrives later isn't linked", ROWS, (WRITES, "    if !d.work.pending.is_empty() { settle_pending(m, plan, mut d, table, own, number)? }\n", "")),
    ("a reference is still waiting after it changed", ROWS,
     (WRITES, "    if !is_here || !is_same_target(d.old, plan.indexes[i].parts[0], target) { return .None }\n", "    if !is_here { return .None }\n")),
    ("the last missing row is named, not the first", ROWS, (FINISH, "by_row(a.row, b.row) is .Less }", "by_row(a.row, b.row) is .Greater }")),
    ("only one row that waits for a target gets it", ROWS, (WRITES, "    list.push(waiting)\n", "    if list.is_empty() { list.push(waiting) }\n")),

    # Links and reads
    ("links from a row that's gone are still there until the end", ROWS, (READS, "    if d.work.is_gone(target.table, target.number) { return false }\n", "")),
    ("the other end of a link can be a row that's gone", ROWS, (READS, "if work.is_gone(far_table, across.other) { 0 } else { across.other }", "across.other")),
    ("links go on from the next number, so they pass over a damaged key in between", ROWS,
     (READS, "        d.from.push_u64_be(n)\n        d.from.push(0)\n", "        d.from.push_u64_be(n + 1)\n")),
    ("links start at the first number, so they pass over a damaged key below it", ROWS,
     (READS, "        d.from.push_u64_be(n)\n        d.from.push(0)\n    }\n", "        d.from.push_u64_be(n)\n        d.from.push(0)\n    } else { d.from.push_u64_be(1) }\n")),
    ("a link's key can be too long, and then it's from another row", ROWS,
     (READS, "        if key.len() != start + 8 { is_bad = true; return false }\n        let .Some(number) = number_in(key[start..])", "        let .Some(number) = last_number(key)")),
    ("a target that's gone is still a target", ROWS, (READS, "            if work.is_gone(table, number) { last = number; repeats = 0; return true }\n", "")),
    ("a link that goes both ways is only found from one end", ROWS,
     (ENTRIES, "    if far != 0 { push_link(mut p, at, far, number, Across { other: near, side: BOTH_SIDES - points.side }) }\n", "")),
    ("a link's other end isn't updated when it moves", ROWS, (ENTRIES, "    for i in from..to { if p.key(i) == key && p.value(i) == value { return true } }", "    for i in from..to { if p.key(i) == key && p.value(i).len() == value.len() { return true } }")),
    ("going backwards gives the last one twice", ROWS, (READS, "            if !ends || std.bytes.cmp(place.bytes, d.to) is .Less {", "            if !ends {")),
    ("a missing row is left out", ROWS, (READS, "mut batch)? { batch.add_absent() }\n    }\n}\n\nfn read_find", "mut batch)? { continue }\n    }\n}\n\nfn read_find")),
    ("the highest row number is the lowest one", ROWS, (READS, ".Backwards, 1, 1) { key, _value => last", ".Forwards, 1, 1) { key, _value => last")),
    ("the highest row number isn't given once the request has changed the table", ROWS,
     (READS, "    let last: Option<u64> = .None\n    let is_bad", "    if d.work.changed.keys_view().any({ r => r.table == table }) { return .None }\n    let last: Option<u64> = .None\n    let is_bad")),
    ("trees from the last moment are used again", ROWS, (OPEN, "    s.desk.with { mut d => if d.len_linear() > 0 { d[0].forget_moment() } }\n", "")),

    # Scans, which copy whole pages
    ("a scan gives a row more than the batch takes", ROWS, (READS, "batch.room(), batch.full_at()", "batch.room().saturating_add(1), batch.full_at()")),
    ("a scan that wants one row copies its whole page", ROWS, ("../pages/entries.blood", "    if h.used() * (to - from) * SMALL_PART < PAGE * h.count {\n", "    if false {\n")),
    ("a scan goes on when the batch has all the bytes it takes", ROWS, (READS, "batch.room(), batch.full_at()", "batch.room(), std.u64.MAX")),
    ("a scan leaves out the first row of the next batch", ROWS,
     (READS, AFTER_THE_LAST, AFTER_THE_LAST.replace("number_key(n)", "number_key(n + 1)"))),
    ("a batch goes on from the next number, so it passes over a damaged key in between", ROWS,
     (READS, AFTER_THE_LAST, "        d.from.push_bytes(number_key(n + 1))\n    }\n    batch.start_row()\n")),
    ("a scan starts at the first number, so it passes over a damaged key below it", ROWS,
     (READS, AFTER_THE_LAST, AFTER_THE_LAST.replace("    }\n", "    } else { d.from.push_bytes(number_key(1)) }\n"))),
    ("a full batch still gets every long row of its last page", ROWS, (READS, NO_ROOM, "")),
    ("a batch that's full before a long row says that it's the last", ROWS, (READS, NO_ROOM, NO_ROOM.replace("true", "more"))),
    ("a long row cuts off the rows that come after it in the page", ROWS,
     (READS, "                let end = batch.bytes.len()\n", "                batch.start_row()\n                let end = batch.bytes.len()\n")),
    ("a scan leaves out a damaged row", ROWS, (READS, "[start..start + len]) else { fail damaged_row(number) }", "[start..start + len]) else { continue }")),
    ("a row with an ID that can't be one is given all the same", ROWS, (READS, "    if !hemolith.value.is_v7(saved.id) { return .None }\n", "")),
    ("a scan believes a key that can't be a row number", ROWS, (READS, "        if number == 0 || number > MOST_ROWS { fail damaged_row(0) }\n", "")),
    ("a scan doesn't see what its own request has changed", ROWS,
     (SOURCES, "    if t.is_writing() { return t.write[0].part_onto(m.s.inner, name, from, most, full, mut into, mut t.places) catch { e => fail page_fault(e) } }\n", "")),
    ("a scan sees what others save while it runs", ROWS,
     (SOURCES, SCANNED_TREE, "    let _ = spot\n    let newest = m.s.inner.read() catch { _ => fail fault(\"no_moment\", 0) }\n    defer newest.close()\n"
      "    let tree = newest.tree(name) catch { e => fail page_fault(e) }\n    tree.part_onto(")),
    ("only half of a scan's buffer counts towards the memory of its request", ROWS,
     ("../run/loops.blood", "    let size = s.batch.bytes.len() + s.batch.len()", "    let size = s.batch.bytes.len() / 2 + s.batch.len()")),
    ("the memory of a request counts 32 bytes for a row that takes 40", ROWS, ("../run/loops.blood", "priv const ROW_EXTRA: u64 = 40", "priv const ROW_EXTRA: u64 = 32")),

    # Keys and older rows
    ("a key can be longer than the store takes", ROWS, (ENTRIES, "    if key > hemolith.pages.MAX_KEY { fail", "    if key > hemolith.pages.MAX_KEY * 2 { fail")),
    ("the longest key is refused", ROWS, (ENTRIES, "    if key > hemolith.pages.MAX_KEY { fail", "    if key >= hemolith.pages.MAX_KEY { fail")),
    ("an older row has nothing in a new field", ROWS, (ENTRIES, "        .NotYet => part.before.clone(),\n", "        .NotYet => .Missing,\n")),

    # Write IDs and replies
    ("another write with the same ID gets the first one's reply", ROWS, (REPLIES, "return if saved.view_of()[..FINGERPRINT] == write.fingerprint {", "return if saved.len() >= FINGERPRINT {")),
    ("a write ID from far ahead is fine", ROWS, (REPLIES, TOO_FAR_AHEAD, "")),
    ("clearing old replies leaves no floor", ROWS, (REPLIES, "    d.trees.write[0].put(m.s.inner, META, b\"floor\", last) catch { e => fail store_refusal(e) }\n", "")),
    ("a write at the floor is new", ROWS, (REPLIES, "        if !(std.bytes.cmp(key, floor) is .Greater) { return .Expired }\n", "")),
    ("a saved write is refused if the clock has gone back past its ID", ROWS, (REPLIES, "    let saved: Vec<u8> = []\n    let key = id_key(write.id)\n",
                                                                              TOO_FAR_AHEAD + "    let saved: Vec<u8> = []\n    let key = id_key(write.id)\n")),
    ("a write whose reply has gone is refused if the clock has gone back past its ID", ROWS, (REPLIES, "    let floor: Vec<u8> = []\n", TOO_FAR_AHEAD + "    let floor: Vec<u8> = []\n")),
    ("only the last write whose reply went is known to have gone, if the clock has gone back past it", ROWS,
     (REPLIES, "        if !(std.bytes.cmp(key, floor) is .Greater) { return .Expired }\n",
      "        let side = std.bytes.cmp(key, floor)\n        if side is .Equal { return .Expired }\n" + TOO_FAR_AHEAD.replace("    if", "        if", 1)
      + "        if side is .Less { return .Expired }\n")),
    ("replies are never cleared", ROWS, (REPLIES, "        if time_of(id) + keep >= ms || old.len() == CLEARED {", "        if time_of(id) + keep >= ms || old.len() < CLEARED {")),
    ("a reply that isn't old goes too", ROWS, (REPLIES, "        if time_of(id) + keep >= ms || old.len() == CLEARED {", "        if time_of(id) + keep / 2 >= ms || old.len() == CLEARED {")),
    ("finish doesn't look at the reply before it keeps it", ROWS, (FINISH, "    if reply is .Some(r) { check_reply(m, mut d.trees.write[0], r, now)? }\n", "")),
    ("finish keeps a second reply for one write", ROWS, (REPLIES, "        .Same(_) | .Different => fail refused(\"write_id_used\", 0),\n", "        .Same(_) | .Different => {},\n")),
    ("the reply isn't in the log", SAVING, (FINISH, "        push_reply(mut r, saved, floor)\n", "        let _ = floor\n")),
    ("the floor isn't in the log", SAVING, (RECORD, "    if floor is .Some(id) {\n", "    if floor is .Some(id) && id == saved.write.id {\n")),
    ("a kept refusal isn't in the log", SAVING, (REPLIES, "    push_reply(mut record, r, floor)\n", "    let _ = floor\n")),

    # What the log leaves behind
    ("an app's ID isn't used up after a replay", SAVING, (RECORD, "        if end == 2 { w.put(s, used_tree(table), bytes, [])", "        if end == 3 { w.put(s, used_tree(table), bytes, [])")),
    ("a replay forgets the replies that went", SAVING, (RECORD, "    for key in old { let _ = w.delete(s, REPLIES, key) catch { e => fail store_error(e) } }\n", "")),
    ("a replay forgets rows that went", SAVING, (RECORD, "        change_row(a.plan, t, number, a.old, [], mut w, s, mut a.kit) catch { e => fail change_error(e) }\n", "")),
    ("a replay keeps the old structure", SAVING, (RECORD, "    save_schema(mut w, s, number, bytes) catch { e => fail store_error(e) }\n    a.plan = next\n", "    a.plan = next\n")),

    # Structure changes, and what the request did before one
    ("rows changed before the structure aren't in the log", SAVING, (STRUCTURE, "    push_rows(mut record, w, cutoff)?\n", "    cutoff.check()?\n")),
    ("the structure isn't in the log", SAVING, (STRUCTURE, "    push_structure(mut d.work.record, new.number, bytes, steps)\n", "    let _ = steps\n")),
    ("a structure change forgets which rows went", ROWS, (STRUCTURE, CLOSED, CLOSED + "    w.gone.clear()\n    w.gone_ids.clear()\n")),
    ("a structure change forgets which references wait", ROWS, (STRUCTURE, CLOSED, CLOSED + "    w.pending.clear()\n")),
    ("a structure change forgets which rows changed, so a clash can't be named", ROWS, (STRUCTURE, CLOSED, "    w.changed.clear()\n")),
    ("a structure change forgets new keys", ROWS, (STRUCTURE, "    close_rows(mut d.work, cutoff)?\n", "    close_rows(mut d.work, cutoff)?\n    d.kit.suspects.clear()\n    d.kit.ends.clear()\n")),
    ("only a delete before the structure change is looked at again", ROWS, (STRUCTURE, "    d.work.is_restructured = true\n", "    d.work.is_restructured = d.work.pending.is_empty()\n")),
    ("a structure that was undone leaves its number for the next one", ROWS, (STRUCTURE, "std.num.max(d.common[0].structures, plan.number) + 1", "plan.number + 1")),
    ("a structure number from another opening is fine", ROWS, (LAYER, "    if structure.opened != m.s.db.opened || structure.number != number {", "    if structure.number != number {")),
    ("a request can go on with an old structure", ROWS, (LAYER, "    if structure.opened != m.s.db.opened || structure.number != number {", "    if structure.opened != m.s.db.opened {")),
    ("a dropped index leaves its tree", ROWS, (STRUCTURE, "    let drop = [old.indexes[i].tree for i in unmatched(old, new) if !kept.contains(old.indexes[i].tree)]\n", "    let drop: Vec<u64> = []\n")),
    ("a dropped table leaves its used IDs", ROWS, (STRUCTURE, "for tree in [rows_tree(t.number), ids_tree(t.number), used_tree(t.number)]", "for tree in [rows_tree(t.number), ids_tree(t.number)]")),
    ("the first step that asks for anything is to blame", ROWS,
     ("rebuild.blood", BLAME, "    if !job.blame.contains(why) { return .None }\n    let lowest: Option<u64> = .None\n"
      "    for x in job.blame.keys_view() { let step = job.blame.lookup(x); if lowest is .None || (step ?? 0) < (lowest ?? 0) { lowest = step } }\n    lowest\n")),
    ("everything that's wrong with a field is counted together", ROWS,
     ("rebuild.blood", "let key = (slot, steps[i].change)", "let key = (slot, steps[i].change * 0)")),
    ("any change that took a choice is to blame for every choice", ROWS,
     ("rebuild.blood", BLAME, "    if !(v is .Enum(_)) { return job.blame.lookup(why) }\n"
      "    for x in job.blame.keys_view() { if x is .Choice { slot: own, .. } && own == slot { return job.blame.lookup(x) } }\n    .None\n")),
    ("any change that took a table is to blame for every table", ROWS,
     ("rebuild.blood", BLAME, "    if !(v is .Reference(_)) { return job.blame.lookup(why) }\n"
      "    for x in job.blame.keys_view() { if x is .Target { slot: own, .. } && own == slot { return job.blame.lookup(x) } }\n    .None\n")),
    ("rows aren't gone through for a new structure", ROWS, (STRUCTURE, "    let is_slow = rebuild(mut w, s, old, new, steps, sorting, cutoff)?\n", "    let is_slow = false\n    let _ = (sorting.bytes, cutoff.until)\n")),
    ("a change that needs an empty table goes ahead", ROWS, (STRUCTURE, "        if rows > 0 { fail .NotEmpty { step: i } }\n", "        let _ = rows\n")),
    ("nobody notices that a table's ends changed", ROWS, (STRUCTURE, "Points { on_delete: y.on_delete, ..x } == y", "x.several == y.several")),
    # What still points at a row, looked for right after its delete
    ("a delete doesn't note that something still points at a row", ROWS, (WRITES, "                d.work.gone.insert(row, true)\n", "")),
    ("a delete doesn't say that something still points at a row", ROWS, (WRITES, "                if !pointed_from.contains(from) { pointed_from.push(from) }\n", "")),
    ("only the rows that were asked for are looked for, and not what a cascade takes", ROWS,
     (WRITES, "                if row.table != table { continue }\n", "                if row.table != table || row != doomed.keys_view()[0] { continue }\n")),
    ("what points at a row is looked for before the delete, so one that points at itself counts", ROWS,
     (WRITES, "    for row in doomed.keys_view() {\n        cutoff.check()?\n        remove_row(m, plan, mut d, row)?\n    }\n",
      "    note_users(m, plan, mut d, doomed, cutoff, mut pointed_from)?\n    for row in doomed.keys_view() {\n        cutoff.check()?\n        remove_row(m, plan, mut d, row)?\n    }\n")),
    ("only the first reference to a table is looked at", ROWS, (WRITES, "            if !has_rule(plan, i, .Restrict) || !has_entries(m, plan, mut d, i)? { continue }\n",
     "            if !has_rule(plan, i, .Restrict) || !has_entries(m, plan, mut d, i)? || !pointed_from.is_empty() { continue }\n")),
    ("a second delete forgets what the first one noted", ROWS, (WRITES, "    let lost: Vec<u32> = []\n    for row in doomed.keys_view() {",
     "    for row in d.work.gone.keys_view().to_vec() { d.work.gone.insert(row, false) }\n    let lost: Vec<u32> = []\n    for row in doomed.keys_view() {")),
    ("a row with something pointing at it is refused, even if that's mended later", ROWS,
     (FINISH, "find_users(m, plan, mut d, i, row, cutoff) { x => in_the_way[i].add(x.number); true }?", "find_users(m, plan, mut d, i, row, cutoff) { x => in_the_way[i].add(x.number); true }?\n            if in_the_way[i].count == 0 { in_the_way[i].count = 1 }")),
    ("a row that waits for one that's gone isn't looked at", ROWS, (FINISH, "                if plan.index_at(each.index) is .Some(i) { late[i].push(each.row) }\n", "")),
    ("after a structure change, the rows that a delete noted aren't looked at", ROWS,
     (FINISH, "        if !(d.work.gone.get_cloned(row) ?? true) { continue }\n", "        if d.work.is_restructured || !(d.work.gone.get_cloned(row) ?? true) { continue }\n")),

    # Requests that are told to give up
    ("a write that's cut short goes on record", ROWS,
     (FINISH, "    cutoff.check()?\n    hand_over(m, mut d, now, r, room)?\n", "    let cut = try cutoff.check()\n    hand_over(m, mut d, now, r, room)?\n    cut?\n")),
    ("a save that worked is called cut short", ROWS, (FINISH, "    hand_over(m, mut d, now, r, room)?\n", "    hand_over(m, mut d, now, r, room)?\n    cutoff.check()?\n")),
    ("a delete that's told to give up carries on, and says that it worked", ROWS,
     (LAYER, "start_change(mut d[0])?; delete_rows(here, plan, mut d[0], table, numbers, most, cutoff, mut cleared, mut pointed_from)? } }\n",
      "start_change(mut d[0])?; match (try delete_rows(here, plan, mut d[0], table, numbers, most, cutoff, mut cleared, mut pointed_from)) { .Ok(n) => n, .Err(.Stopped | .OutOfTime) => 0, .Err(e) => fail e } } }\n")),
    ("a begin that gives up leaves its request open", ROWS,
     (LAYER, "        d.unsure.push_linear(w.give_up(m.s.inner, ()))\n        fail why\n    }\n    match", "        d.trees.write.push_linear(w)\n        d.phase = .Open\n        fail why\n    }\n    match")),

    # Calls in the wrong order
    ("a request that failed can carry on", ROWS, (LAYER, "        .Failed => fail refused(\"must_undo\", 0),\n", "        .Failed => {},\n")),
    ("half of a change that failed can be read", ROWS, (LAYER, "    if d.phase is .Failed { fail fault(\"must_undo\", 0) }\n", "")),
    ("reads after a save come from before it", ROWS, (LAYER, "    if d.is_over { fail fault(\"request_over\", 0) }\n", "")),
    ("reads after a save that failed come from before it", SAVING,
     (LAYER, "    if d.phase is .Failed { fail fault(\"must_undo\", 0) }\n", "    if d.phase is .Failed && d.trees.is_writing() { fail fault(\"must_undo\", 0) }\n"),
     (LAYER, FOR_READING, FOR_READING.replace("    check_undone(d)?\n", ""))),
]
