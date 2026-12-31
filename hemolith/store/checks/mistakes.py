"""Plants one mistake at a time in a copy of the store, and checks that the tests meant to notice it do.

Run from the workspace root: python3 hemolith/store/checks/mistakes.py FOLDER [TEXT...]
FOLDER is for the copies, and each TEXT picks mistakes by name.

Each mistake names the tests that have to notice it, and only those run. The script fails if they miss it, if a patch no longer fits
the code, or if a patched copy doesn't compile. Mistakes in how the store uses the log or the pages are sometimes easiest to plant in
those packages, but it's always the store's own tests that have to notice.

A test that was still going after TIMEOUT seconds is "hung". That only counts for the mistakes in WAITS, which leave somebody waiting
for ever. The model in model_tests.blood has its own planted mistakes, because it only shares the design.
"""
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

SIDE_BY_SIDE = 4
JOBS = 3
TIMEOUT = 150

STORE, TIDY, WRITE, OPEN, SESSION, LOAD = (f'hemolith/store/{name}.blood' for name in ('store', 'tidy', 'write', 'open', 'session', 'load'))
LOG, LOG_OPEN, LOG_BLOCK, LOG_RECORDS = (f'hemolith/log/{name}.blood' for name in ('log', 'open', 'block', 'records'))
PAGES_FILE, PAGES_READER = 'hemolith/pages/file.blood', 'hemolith/pages/reader.blood'

# The first flush in save_root is for the pages, and the second is for the root.
FLUSH = '    store.flush()?\n'
MAP = '    let map = write_map(store, store.with_desk({ mut d => d.saved.map }), changes)?\n'
PAGES_LENGTH = '    let pages = store.with_desk { mut d => d.length() }\n'
PAGES_FLUSH = PAGES_LENGTH + '    store.flush_turn.acquire(1)\n    defer store.flush_turn.release(1)\n' + FLUSH
DATA_FLUSH = 'std.sys.Fs.sync(s.data, .Stable) catch {'
ROOT_FLUSH = '        match (try std.sys.Fs.sync(store.data, .Stable)) {\n            .Ok(_) => return Copy { number, doubt },\n'
RELEASE = '        let _ = d.space.release(saved.number)\n'
LOG_WAIT = '    if (try log.wait(logged)).is_err() { s.store.stop(); fail Error.Stopped }\n'
TELL = '    s.tell_root(logged)?\n'
PUBLISH = '    s.store.publish(logged)\n'
# The store looks again closer to the disk, so a mistake that skips the first look has to skip these too.
STOPPED_IN_WAIT = '    if s.store.is_stopped() { fail Error.Stopped }\n    if (try log.wait'
STOPPED_IN_ROOM = '    // The database may have stopped while this write was making room.\n    if s.store.is_stopped() { fail Error.Stopped }\n'
STOPPED_IN_BATCH = "        // Somebody else's flush may have failed since the last batch.\n        if s.store.is_stopped() { fail Error.Stopped }\n"
STOPPED_IN_ROOT = '    // It may have stopped since the last flush, and then nothing more is written.\n    if store.is_stopped() { fail Error.Stopped }\n'
# Making sure of the last root: before any of it, the first copy, and the second one.
SECURE = '    let c = copies_of(slots, root.generation)\n    let last'
WHERE = 'if alone { .None } else { .Some(last) }'
FIRST_COPY = '    let safe = place_safely(store, root, ' + WHERE + ', start, MOVES)?\n'
OTHER_COPY = '    let _ = place_safely(store, root, .Some(other), Copy { number: safe.number + 1, ..safe }, MOVES)?\n'
SECOND_ROOT = '    let _ = place_safely(store, root, .None, first, if opening { MOVES } else { 0 })?\n'
TWO_BAD = 'if [i for i in 0u64..slots.len() if slots[i] is .Unreadable | .Damaged].len() > 1 {'
LOOK_AHEAD = '    if key.len <= hemolith.pages.MAX_KEY && value.len <= hemolith.pages.MAX_VALUE { l.look_ahead(s, value.len)? }\n'
LOG_FLUSH = 'if !t.records.is_empty() { flush(fd)? }'

# What it does wrong, the tests that have to notice and the seeds they get if it isn't the usual eight, then (file, code, code to put there instead) for each
# place. Those with a number are the ones from the log trial.
MISTAKES = [
    ('1. says "saved" without a flush', 'power: any', '', [(WRITE, '    s.wait_for(done?)?\n', '    let _ = done?\n')]),
    ('1. the same, with several writers', 'threads: the power', '0:4', [(WRITE, '    s.wait_for(done?)?\n', '    let _ = done?\n')]),
    ('2. shows a change before the flush', 'threads: a refusal', '', [
        (WRITE, 'names: sealed.names }, move sealed)\n    if looked', 'names: sealed.names }, move sealed)\n    store.publish(logged)\n    if looked'), (WRITE, '    if seen { return }\n', '    let _ = seen\n')]),
    ("3. doesn't check that a root is whole", 'damage: to the newest', '', [(PAGES_FILE, '    if std.bytes.load_u32_le(b, PAGE - 4) != checksum(b.view_of()[..PAGE - 4]) { return .Damaged }\n', '')]),
    ("3. doesn't check that a block of the log is whole", 'damage:', '', [(LOG_BLOCK, '    if std.bytes.load_u32_le(block, 0) != std.hash.crc32(block[4..BLOCK]) { return .NotWhole }\n', '')]),
    ("3. doesn't check that a page is whole", 'damage: in any', '', [(PAGES_READER, '    if checksum(bytes) != at.sum { fail Error.Damaged { page: at.page, what: .Checksum } }\n', '')]),
    ("4. ignores a root's generation", 'ordinary:', '', [(PAGES_FILE, 'if best.is_none() || root.generation > generation {', 'if best.is_none() {')]),
    ("4. ignores a log block's generation", 'power: any', '', [
        (LOG_OPEN, 'if h.generation != generation { w.ended = true; continue }', ''),
        (LOG_OPEN, 'h.generation == generation && makes_sense', 'makes_sense')]),
    ('5. after a crash, carries on in the old log', 'power: any', '0:16', [(LOG_OPEN, 'let generation = old.generation + 2', 'let generation = old.generation')]),
    ('6. writes the root before its pages are flushed', 'power: any', '', [(TIDY, PAGES_FLUSH, PAGES_FLUSH.replace(FLUSH, ''))]),
    ('7. keeps every generation in one log file', 'power: any', '0:16', [
        (LOG, '{ if generation % 2 == 0 { f.log0 } else { f.log1 } }', '{ if generation > 0 { f.log0 } else { f.log1 } }'),
        (LOG_OPEN, 'h.index == index && h.generation % 2 == file &&', 'h.index == index &&')]),
    ('7. lets go of the old log file before the root is safe', 'threads: the power', '0:16', [
        (TIDY, 'log.finish(move switched) { mark => s.save_root(state, changes, mark, log_sizes)? }', 'log.finish(move switched) { mark => kept = .Some(mark) }'),
        (TIDY, '    let done: Option<()> = try log.finish(move switched) { mark => kept', '    let kept: Option<hemolith.log.Mark> = .None\n    let done: Option<()> = try log.finish(move switched) { mark => kept'),
        (TIDY, '    leave_note(store, log)?\n', '    if kept is .Some(mark) { let saved: Option<()> = try s.save_root(state, changes, mark, log_sizes); if saved.is_none() { store.stop(); fail Error.Stopped } }\n    leave_note(store, log)?\n')]),
    ('8. uses old pages again before the new root is safe', 'power: any', '0:16', [
        (TIDY, RELEASE, ''), (TIDY, MAP, '    store.with_desk { mut d => let _ = d.space.release(d.saved.number) }\n' + MAP)]),
    ('9. uses pages again while somebody is reading them', 'ordinary: a snapshot', '', [(STORE, 'if !v.readers.any({ r => r.number == old }) { gone.push(old) }', 'gone.push(old)')]),
    ('9. the same, with many readers', 'threads: many', '0:2', [(STORE, 'if !v.readers.any({ r => r.number == old }) { gone.push(old) }', 'gone.push(old)')]),
    ('10. keeps one root', 'power: any', '0:16', [(TIDY, SECOND_ROOT, '    let _ = first\n'), (PAGES_FILE, '    let newest = newest_slot(slots)\n', '    if slots.len() > 0 { return 0 }\n    let newest = newest_slot(slots)\n')]),
    ('11. saves a write as two halves', 'power: any', '', [
        (WRITE, 'fn append_once(s: Session, log: hemolith.log.Log, time: i64, record: [u8], room: Room) -> u64 needs { std.sys.Fs } fails { Error } {\n',
                'fn append_once(s: Session, log: hemolith.log.Log, time: i64, record: [u8], room: Room) -> u64 needs { std.sys.Fs } fails { Error } {\n    if (try log.append(time, record[..record.len / 2])) is .Err(e) { fail log_error(e) }\n')]),
    ('12. tries a failed log flush again', 'errors: each', '', [(LOG, LOG_FLUSH, 'if !t.records.is_empty() { if !(try { flush(fd)?; true } catch { _ => false }) { flush(fd)? } }')]),
    ('12. tries a failed flush of the data file again', 'errors: each', '', [(TIDY, '    ' + DATA_FLUSH, '    if (try std.sys.Fs.sync(s.data, .Stable)).is_ok() { return }\n    ' + DATA_FLUSH)]),
    ("13. a tidy-up forgets what the last write did", 'power: any', '', [(TIDY, 'names: state.names, map, pages, extra', 'names: if saved.number > 1 { saved.names } else { state.names }, map, pages, extra')]),
    ('14. trusts a root that might only be in memory', 'errors: a root', '', [(OPEN, '        secure_root(core)?\n', '')]),
    ('15. takes damage in the middle of the log for the end', 'damage:', '', [
        (LOG_OPEN, 'if !fits || first.safe_blocks > first.found {', 'if !fits {'),
        (LOG_OPEN, '(b.0 != joiner.last || b.1 > first.found || !between_records(joiner))', '(b.0 != joiner.last)'),
        (LOG_OPEN, 'if second.safe_blocks > second.found { fail damaged_at(second) }', '')]),
    ('16. says a note is safe before a flush covers it', 'power: any', '0:16', [(LOG, 'index: s.next_block, safe_blocks: s.safe_blocks,', 'index: s.next_block, safe_blocks: s.next_block,')]),
    ("17. the log names a root that isn't safe yet", 'errors:', '', [(LOG, 'base: s.base, root: s.root }', 'base: s.base, root: s.generation }')]),
    ('18. writes over the last good root when opening fails again and again', 'errors: however', '', [
        (TIDY, FIRST_COPY, FIRST_COPY.replace(WHERE, '.None'))]),
    ('19. lets writes in during a structure change', 'threads: everyone', '', [
        (WRITE, '    defer s.store.turn.release(1)\n    if (try s.ready_for(', '    s.store.turn.release(1)\n    if (try s.ready_for(')]),
    ("20. says a structure change is done too early", 'power: any', '0:16', [
        (TIDY, ROOT_FLUSH, '        if moves == 0 { return Copy { number, doubt } }\n' + ROOT_FLUSH),
        (TIDY, 'let marked = mark_root(store, log) catch { _ => { store.stop(); fail Error.Stopped } }', 'let marked = state.logged')]),
    ('21. a refusal goes out before the flush under it', 'threads: a refusal', '', [(WRITE, '    s.wait_for(logged)?\n    answer\n', '    answer\n')]),
    ('21. the same, when the flush under it fails', 'threads: a write or flush', '', [(WRITE, '    s.wait_for(logged)?\n    answer\n', '    answer\n')]),

    # A failed flush.
    ("carries on after a failed log flush", 'errors: each', '', [(WRITE, LOG_WAIT, '    if (try log.wait(logged)).is_err() { return }\n')]),
    ("shows readers what a failed flush lost", 'threads: a write or flush', '', [(WRITE, LOG_WAIT, '    if (try log.wait(logged)).is_err() { s.store.publish(logged); s.store.stop(); fail Error.Stopped }\n')]),
    ("a failed tidy-up doesn't stop the database", 'errors: each', '', [(TIDY, '    if done.is_none() { store.stop(); fail Error.Stopped }\n    leave_note', '    if done.is_none() { return }\n    leave_note')]),
    ("doesn't flush how long the data file is", 'power: any', '0:16', [(TIDY, DATA_FLUSH, DATA_FLUSH.replace('.Stable', '.Ordered'))]),

    ("opening only flushes the last root again", 'errors: a root', '', [(TIDY, SECURE, '    if slots.len() > 0 { store.flush()?; return }\n' + SECURE)]),
    ("opening writes over the last root in its own place", 'errors: a failed flush', '', [(TIDY, WHERE, '.Some(last)')]),
    ("opening writes over the last root that the first version was sure of", 'errors: a database', '', [(TIDY, 'if generation == 0 || slots.any(', 'if generation < newest + 1 || slots.any(')]),
    ("the same, when the first version had started counting too late", 'errors: a database', '', [(TIDY, 'for back in [count + 1, count + 2]', 'for back in [count + 1]'), (TIDY, 'generation.saturating_sub(count + 2)', 'generation.saturating_sub(count + 1)')]),
    ("the same, when Linux has forgotten the first copy", 'errors: an old database survives it if Linux', '', [(TIDY, 'for generation in [newest, before] {', 'for generation in [newest] {')]),
    ("a copy of the first version's root says that it's a new one", 'errors: an old database', '', [(TIDY, 'extra: extra_bytes(Extra { copy: number, doubt, ..e }), ..root }', 'extra: extra_bytes(Extra { copy: number, doubt, ..e }), rules: RULES, ..root }')]),
    ("opens a database that a later version has saved by its own rules", 'errors: a database with', '', [('hemolith/store/open.blood', 'root.rules > RULES {', 'root.rules > RULES + 1 {')]),
    ("opening goes by a copy that it couldn't read the last time", 'errors: an old database survives all', '', [(TIDY, 'let start = if hidden != 0 {', 'let start = if hidden > 255 {')]),
    ("opening tries a slot again that has just failed", 'errors: after a disk', '', [(TIDY, 'if tried >> i & 1 == 0 && !(slots', 'if tried >> i & 1 < 2 && !(slots')]),
    ("opening gives up when every root might matter", 'errors: a root that the first', '', [(TIDY, 'for k in 1u64..older.len() { if ages', 'for k in 1u64..1 { if ages')]),
    ("opening only makes sure of the copy", 'errors: if a copy', '', [(TIDY, OTHER_COPY, '')]),
    ("opening writes the copy that was written first again", 'errors: openings', '', [(TIDY, FIRST_COPY, FIRST_COPY.replace('.Some(last)', '.Some(other)')), (TIDY, OTHER_COPY, OTHER_COPY.replace('.Some(other)', '.Some(last)'))]),
    ("opening doesn't flush the copy before it writes in the other place", 'errors: a failed flush', '', [(TIDY, FIRST_COPY,
        '    let safe = if alone { Copy { number: c.newest.number + 1, ..c.newest } } else { c.newest }\n    place_root(store, if alone { place_for_copy(slots, root.generation, safe.doubt, 0) ?? 0 } else { last }, numbered(root, safe.number, safe.doubt)?)?\n')]),
    ("opening doesn't flush the second copy", 'errors: one root', '', [(TIDY, OTHER_COPY, '    place_root(store, other, numbered(root, safe.number + 1, safe.doubt)?)?\n')]),
    ("opening gives up if a root slot can't be written", 'errors: one root slot', '0:2', [(TIDY, 'priv const MOVES: u64 = 2\n', 'priv const MOVES: u64 = 0\n')]),
    ("opening doesn't say which slot is in doubt", 'errors:', '', [(TIDY, '        doubt = doubt | bit\n', '')]),

    # Damage.
    ("a root slot that can't be read stops the database", 'damage: a root slot', '0:2', [(PAGES_FILE, 'slots.push(.Unreadable); continue', 'fail disk_error(e, page.to_u32())')]),
    ("opening doesn't go past a root that it can't read", 'damage: a root that', '0:2', [(TIDY, '    if hidden != 0 { save_as', '    if hidden > 255 { save_as')]),
    ("the same, and only by one", 'damage: a root that', '0:2', [(TIDY, 'root.generation + FURTHER', 'root.generation + 1')]),
    ("goes on from an older root without looking at its pages", 'damage: a root that', '', [(TIDY, 'root).len() > 0 { fail', 'root).len() > 99_999 { fail')]),
    ("opens with two roots that can't be read", 'damage: two root', '', [(TIDY, TWO_BAD, TWO_BAD.replace('> 1', '> 9'))]),
    ("opens with one root that can't be read and one that's damaged", 'errors: whichever', '', [(TIDY, TWO_BAD, TWO_BAD.replace(' | .Damaged', ''))]),
    ("a root goes in a slot that can't be read", 'damage: a root slot', '0:2', [(PAGES_FILE, 'if unreadable is .Some(i) && good < 3', 'if unreadable is .Some(i) && good < 9')]),
    ('one copy of the root after a structure change', 'damage: to the newest', '', [(TIDY, SECOND_ROOT, '')]),
    ("uses the old root's pages again when the new one is in one place", 'errors: whichever', '', [(TIDY, SECOND_ROOT, '    let _ = first\n')]),
    ('nothing in the log about a structure change', 'damage: to the newest', '', [(TIDY, 'let marked = mark_root(store, log) catch { _ => { store.stop(); fail Error.Stopped } }', 'let marked = state.logged')]),
    ("doesn't leave a note when things go quiet", 'damage: to the last', '', [(TIDY, '    leave_note(s.store, log)?\n', '    let _ = log\n')]),
    ("doesn't look at how long the log's files are", 'damage: a log file', '', [(OPEN, '        check_sizes(folder, found.known.sizes)?\n', '')]),
    ("doesn't save the size of a log file that grew", 'damage: a log file', '', [(TIDY, 'Known { sizes: larger(d.known.sizes, d.log_sizes), reached }', 'Known { sizes: d.known.sizes, reached }')]),
    ("believes how long a log file looks after a failed flush", 'errors: a failed', '', [(OPEN, 'mark, s.store.with_desk({ mut d => d.known.sizes }))?', 'mark, log_sizes(s.store.folder)?)?')]),
    ("the full check doesn't look at pages", 'damage: in any', '', [('hemolith/store/check.blood', '    problems\n}', '    let _ = problems\n    []\n}')]),

    # Room.
    ('keeps nothing back for deletes', 'full:', '', [(TIDY, '(if room == .Ordinary { s.options.kept_back / hemolith.pages.PAGE } else { 0 })', '0')]),
    ("doesn't check for room before a write goes in the log", 'full:', '', [(WRITE, '    s.room_for(pages + FEW, room)?\n', ''), (WRITE, '        store.make_room(highest(sealed), store.spare_after(room))?\n        put_pages(s, sealed)?\n        append', '        put_pages(s, sealed)?\n        append')]),
    ("doesn't tidy up when it runs out", 'full:', '', [(TIDY, 'if e != Error.DiskFull || !s.tidy_in_turn()? { fail e }', 'if e != Error.DiskFull || !s.tidy_in_turn()? || e == Error.DiskFull { fail e }')]),
    ('a refused write keeps its pages', 'full:', '', [(WRITE, 'e => { undo(store, sealed); if', 'e => { if')]),
    ("leaves an old page in memory when a tidy-up uses its number", 'threads: many', '0:16', [(TIDY, '    store.with_desk { mut d => for p in sealed.pages { hide_page(store, mut d, p.at.page) } }\n', '')]),
    ("leaves an old page in memory when a load uses its number", 'power: a day', '0:16', [(LOAD, '    store.with_desk { mut d => for p in out { hide_page(store, mut d, p.at.page) } }\n', '')]),
    ('a write as big as it likes', 'odd:', '', [(WRITE, '    if w.inner.pages() > w.most { fail', '    if false { fail')]),
    ('refuses its own old writes on opening', 'odd:', '', [(OPEN, 'let w = s.start(base, std.u64.MAX)', 'let w = s.start(base, s.store.options.write_bytes / hemolith.pages.PAGE)')]),

    # Making a database.
    ("making a database deletes somebody's log0", 'odd: making', '', [(OPEN, '    for name in ["log0", "log1"] { if exists("$folder/$name")? { fail Error.AlreadyThere } }\n', '')]),
    ("the same, when there's an empty data.new beside it", 'odd: making', '', [(OPEN, 'if !all.any({ b => b != 0 }) { return false }', 'if !all.any({ b => b != 0 }) { return true }')]),
    ("makes the log's files before data.new says whose they are", 'odd: a crash', '', [(OPEN, "    // From here on, `check_free` can tell that the log's files are ours.\n    std.sys.Fs.sync(data, .Stable) catch { e => fail disk_error(e) }\n", '')]),
    ("opening doesn't make sure of the data file's name", 'odd: a database that', '', [(OPEN, '        std.sys.Fs.sync_dir_os(std.path.OsPath.from_str(folder)) catch { e => fail disk_error(e) }\n', '')]),
    ("leaves files behind when it won't make a database", 'odd: making', '', [(OPEN, '    if !exists("$folder/lock")? { check_free(folder)? }\n', '')]),
    ("making a database takes somebody's data.new", 'odd: making', '', [(OPEN, 'read_header(file) catch { e => fail not_ours(e) }', 'read_header(file) catch { _ => return true }')]),
    ("making a database gives up on its own data.new", 'odd: a crash', '', [(OPEN, 'was_left(folder)? { return }', 'was_left(folder)? { fail Error.AlreadyThere }')]),
    ("making a database replaces a real one that's called data.new", 'odd: making', '', [(OPEN, '(root.generation > 1 || root.number > 0)', 'root.generation == 0')]),
    ("won't make a database in a special folder", 'odd: the folders', '', [(OPEN, ' && e.kind != .Invalid)', ')')]),
    ("doesn't flush the folders above a new one", 'odd: the folders', '', [(OPEN, '    for (up, there) in above {\n', '    for (up, there) in above {\n        if there || !there { break }\n')]),
    ("only flushes the folder right above", 'odd: the folders', '', [(OPEN, '        if up == "." { break }\n', '        if up != "" { break }\n')]),
    ("doesn't say so if a folder above can't be flushed", 'odd: the folders', '', [(OPEN, 'if !there || (e.kind != .Denied && e.kind != .Invalid) { fail disk_error(e) }', '{ let _ = (there, e) }')]),

    # Being shared.
    ("two can open it at once", 'odd: only', '', [(OPEN, '    std.sys.Fs.lock(lock, .ExclusiveNonBlocking) catch', '    if false { std.sys.Fs.lock(lock, .ExclusiveNonBlocking)? } catch')]),
    ("uses another database's write", 'odd: a write', '', [(WRITE, '    if store != s.store.id { fail Error.OtherDatabase }\n    if time', '    let _ = store\n    if time')]),
    ('two at once can write to the data file', 'threads: whoever runs', '', [(TIDY, '    s.store.file_turn.acquire(1)\n    defer s.store.file_turn.release(1)\n    let _ = s.write_waiting()?\n', '    let _ = s.write_waiting()?\n')]),
    ("never waits for a tidy-up that can't keep up", 'threads: writes', '0:4', [(TIDY, '{ limit.saturating_mul(2) } else { limit }) { s.tidy()? }', '{ std.u64.MAX } else { limit }) { s.tidy()? }')]),
    ("the full check doesn't hold what it reads", 'threads: a full check', '', [
        ('hemolith/store/check.blood', '        let _ = d.space.hold(d.saved.number)\n', ''), ('hemolith/store/check.blood', '    store.with_desk { mut d => let _ = d.space.release(root.number) }\n', '')]),
    ("a tidy-up doesn't give the file's turn back", 'ordinary:', '', [(TIDY, '    let store = s.store\n    defer store.file_turn.release(1)\n    let Tidy', '    let store = s.store\n    let Tidy')]),
    ("never tries a disk that was full again", 'full: a disk', '', [(TIDY, '    s.store.with_desk { mut d => d.no_room_for = std.u64.MAX; d.refusals = 0 }\n    if s.log is .Some(log) { log.try_again() }\n', '')]),
    ("only tries again for the data file, and not for the log", 'full: a disk', '', [(TIDY, '    if s.log is .Some(log) { log.try_again() }\n', '')]),
    ("only tries again for the log, and not for the data file", 'full: a disk', '', [(TIDY, 'd.no_room_for = std.u64.MAX; d.refusals = 0 }\n    if s.log', 'd.refusals = 0 }\n    if s.log')]),
    ("tries a full disk again for every write", 'full: a disk', '', [(TIDY, 'd.refusals += 1; d.refusals >= TRY_EVERY', 'd.refusals += 1; d.refusals >= 1')]),
    ("tries a full disk again at every upkeep", 'full: a disk', '', [(TIDY, 'if looks % LOOK_EVERY == 0 {', 'if looks > 0 {')]),
    ("a tidy-up with nothing to save forgets that the disk may have room", 'full: a disk', '', [(TIDY, 'else { s.look_for_room(); return }', 'else { return }')]),
    ("a tidy-up can't finish while a write waits for it", 'threads: a write that runs', '', [(TIDY, '    leave_note(store, log)?\n', '    store.turn.acquire(1)\n    store.turn.release(1)\n    leave_note(store, log)?\n')]),
    ("never flushes until the end of a tidy-up", 'ordinary: a big', '', [(TIDY, '    if due {\n', '    if due && false {\n')]),
    ("carries on after a flush in the middle of a tidy-up fails", 'errors: each', '', [(TIDY, '        if (try s.flush()).is_err() { fail Error.Stopped }\n', '        let _ = try std.sys.Fs.sync(s.data, .Stable)\n')]),
    ("giving up a load keeps its pages", 'ordinary: after a write', '', [(LOAD, 'if store == s.store.id { s.store.with_desk', 'if store != s.store.id { s.store.with_desk')]),
    ("a snapshot of what a write started from doesn't wait", 'threads: a snapshot', '', [(LOAD, '    s.wait_for(w.base.logged)?\n', '')]),
    ("lets a write have the store's own time", 'ordinary: after a write', '', [(WRITE, 'if time == NO_TIME {', 'if time == NO_TIME && false {')]),
    ("doesn't flush a root with new sizes", 'damage: a log file that has', '', [(TIDY, 'let _ = write_root(store, slots, next, false)?', 'place_root(store, hemolith.pages.next_slot(slots), next)?')]),
    ("doesn't move on when the log is full and can't grow", 'full: a full disk', '', [(WRITE, 'if e != Error.DiskFull || !s.tidy_in_turn()? { fail e }; append_once', 'fail e; append_once')]),
    ("keeps the space that a file took before it couldn't grow", 'full: a file that', '', [(TIDY, 'let cut = try std.sys.Fs.truncate(s.data, have * hemolith.pages.PAGE)', 'let cut: Result<(), std.sys.IoError> = .Ok(())')]),
    ("carries on when it can't give that space back", 'full: a file that', '', [(TIDY, 'if !is_full(e.kind) || cut.is_err() {', 'let _ = cut\n        if !is_full(e.kind) {')]),
    ("a load writes to the file while somebody else has it", 'threads: a load', '', [(LOAD, '    store.file_turn.acquire(1)\n    defer store.file_turn.release(1)\n', '')]),
    ("a write that's refused late keeps its pages", 'full: a write that', '', [(WRITE, '    } catch { e => { undo(store, sealed); if', '    } catch { e => { if')]),
    ("a structure change that's refused late keeps its pages", 'full: a write that', '', [(WRITE, 'if placed is .Err(e) { undo(s.store, sealed); s.count', 'if placed is .Err(e) { s.count')]),
    ("a write that's refused early keeps the tree it loaded", 'ordinary: after a write', '', [(WRITE, 'room)) is .Err(e) { s.drop_pages(move inner); fail e }', 'room)) is .Err(e) { fail e }')]),
    ("a structure change that's refused early keeps the tree it loaded", 'ordinary: after a write', '', [(WRITE, '.Ordinary)) is .Err(e) { s.drop_pages(move inner); s.count', '.Ordinary)) is .Err(e) { s.count')]),
    ("a write with a bad time keeps the tree it loaded", 'ordinary: after a write', '', [(WRITE, 'if time == NO_TIME { s.drop_pages(move inner); ', 'if time == NO_TIME { ')]),
    ("starts a write after the database has stopped", 'errors: nothing', '', [(WRITE, 'if s.store.is_stopped() { s.store.turn.release(1); fail Error.Stopped }\n', '')]),
    ("reads after the database has stopped", 'errors: nothing', '', [(SESSION, 'if v.stopped { Option<State>.None } else {', 'if v.stopped && false { Option<State>.None } else {')]),
    ("saves a write after the database has stopped", 'errors: nothing', '', [
        (WRITE, 'if s.store.is_stopped() || s.log.is_none() {', 'if s.log.is_none() {'), (WRITE, STOPPED_IN_ROOM, ''), (WRITE, STOPPED_IN_WAIT, '    if (try log.wait')]),
    ("saves the size that a log file has now, even if it's still growing", 'damage: a log file that is still', '', [(TIDY, 'save_again(store, next, false) catch', 'save_again(store, Known { sizes: log_sizes(store.folder)?, ..next }, false) catch')]),
    ("a flush doesn't notice that the one before it failed", 'threads: a tidy-up doesn', '', [
        (TIDY, "    // Whoever flushed last may have lost some of this caller's pages.\n    if s.is_stopped() { fail Error.Stopped }\n", ''), (TIDY, STOPPED_IN_ROOT, '')]),
    ("a tidy-up puts the old size of a log file back", 'damage: a log file that has', '', [(TIDY, 'sizes: larger(d.known.sizes, log_sizes)', 'sizes: log_sizes')]),
    ("a tidy-up's root has the same number as one with new sizes", 'damage: a log file that grows', '', [
        (TIDY, '    if mark.number != state.logged { fail Error.BadRoot }\n', '    if mark.number != state.logged { fail Error.BadRoot }\n    let before = store.with_desk { mut d => d.saved.generation }\n'), (TIDY, '    let generation = saved.generation + 1\n', '    let generation = before + 1\n')]),
    ("a write waits for a whole tidy-up because the log's file grew", 'damage: a log file that grows', '', [
        (TIDY, '    store.flush_turn.acquire(1)\n    defer store.flush_turn.release(1)\n    if store', '    store.file_turn.acquire(1)\n    defer store.file_turn.release(1)\n    store.flush_turn.acquire(1)\n    defer store.flush_turn.release(1)\n    if store')]),
    ("starts a write without its turn", 'ordinary: a write that', '', [(WRITE, 'acquire_timeout(1, wait)', 'acquire_timeout(1, wait) || true')]),
    ("waits for a turn that will never come", 'errors: nothing', '', [(WRITE, 'if s.store.is_stopped() { if got {', 'if got && s.store.is_stopped() { if got {')]),
    ("keeps a turn that it can't use", 'errors: nothing', '', [(WRITE, 'if s.store.is_stopped() { if got { s.store.turn.release(1) }; fail Error.Stopped }', 'if s.store.is_stopped() { fail Error.Stopped }')]),
    ("looks at the wrong log file's size during a tidy-up", 'damage: a log file that has', '', [(TIDY, 'd.log_file = 1 - d.log_file; ', '')]),
    ("a load takes pages before it knows there's room", 'full: a load', '', [(LOAD, LOOK_AHEAD, '')]),
    ("the same, and the root counts pages that aren't there", 'full: the file is never', '', [
        (LOAD, LOOK_AHEAD, ''), (STORE, 'std.num.min(d.space.pages(), d.room)', 'd.space.pages()')]),
    # What the root says about the log.
    ("the root names a record before its flush has worked", 'power: any', '', [(WRITE, LOG_WAIT + TELL, TELL + LOG_WAIT)]),
    ("readers see a save before the root knows about its log file", 'wiped: nobody', '', [(WRITE, TELL + PUBLISH, PUBLISH + TELL)]),
    ("the root never says that there's something in the log", 'wiped: a log', '', [(TIDY, 'if logged >= d.first && d.known.reached < d.first { logged } else { d.known.reached }', 'd.known.reached')]),
    ("the root only says so about the first log file", 'wiped: a log', '', [(TIDY, 'd.log_file = 1 - d.log_file; d.first = switched.covers() + 1', 'd.log_file = 1 - d.log_file')]),
    ("a tidy-up's root forgets it again", 'wiped: a log', '', [(TIDY, 'reached: std.num.max(d.known.reached, mark.number)', 'reached: mark.number')]),
    ("closing doesn't say where the log ends", 'wiped: after', '', [(STORE, 'if !core.is_stopped() { core.tell_end() ?? {} }', '')]),
    ("opening doesn't look at where the log has to end", 'wiped:', '', [(OPEN, 'if opening.last() < saved {', 'if opening.last() < saved && false {')]),
    ("opening doesn't make sure how long the log's files are", 'errors: a log file', '', [(OPEN, '    settle_sizes(core, log.used())?\n', '')]),
    ("opening looks at the wrong log file's size", 'damage: a log file', '', [(OPEN, 'd.log_file = mark.generation % 2; ', '')]),
    ("saves an older root again when the newest is damaged", 'damage: to the newest root, while', '', [(TIDY, 'root } && root.generation == known)', 'root } && root.generation <= known)')]),

    # After it has stopped, and what the second review found.
    ("a tidy-up with nothing to do says that a stopped database is fine", 'errors: a tidy-up says', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    if state.number', '    if state.number')]),
    ("a load writes after the database has stopped", 'errors: whatever', '', [(LOAD, '    if store.is_stopped() { fail Error.Stopped }\n', '')]),
    ("pages go to the file after the database has stopped", 'errors: whatever', '', [
        (TIDY, '    if s.store.is_stopped() { fail Error.Stopped }\n    let waiting', '    let waiting'), (TIDY, STOPPED_IN_BATCH, '')]),
    ("a root is saved again after the database has stopped", 'errors: whatever', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    // Somebody', '    // Somebody'), (TIDY, STOPPED_IN_ROOT, '')]),
    ("the data file grows after the database has stopped", 'errors: whatever', '', [(TIDY, '        if s.is_stopped() { fail Error.Stopped }\n        let .Err(e) = (try write_zeros', '        let .Err(e) = (try write_zeros')]),
    ("makes several changes again in one write", 'full: whatever', '', [
        (OPEN, '    let Write { inner, .. } = apply_one<E>(s, record, base, apply)?\n', """    let w = apply_one<E>(s, record, base, apply)?
    let last = record.number
    for _ in 0u64..3 {
        let next: Option<Option<hemolith.log.Record>> = try opening.next()
        match next {
            .Some(.Some(r)) => { if r.time != NO_TIME { let Write { inner, base, most, store } = move w; w = apply_more<E>(s, Write { inner: move inner, base, most, store }, r, apply)? }; last = r.number },
            _ => break,
        }
    }
    let Write { inner, .. } = move w
"""), (OPEN, 'priv fn drop_write(', '''priv fn apply_more<E>(s: Session, move w: Write, record: hemolith.log.Record, apply: (mut Write, Session, hemolith.log.Record) -> () from { apply } fails E) -> Write needs { std.sys.Fs } fails { E } {
    errdefer drop_write(move w)
    apply(mut w, s, record)?
    move w
}

priv fn drop_write('''), (OPEN, 'logged: record.number, names', 'logged: last, names'), (OPEN, 's.store.publish(record.number)', 's.store.publish(last)')]),
    ("a load doesn't count the pages of a long value", 'full: a load makes', '', [(LOAD, 'let need = bytes / (hemolith.pages.PAGE - 256) + TALL', 'let _ = bytes\n    let need = TALL')]),
    ("the root says that one save more is certain", 'power: any', '', [(TIDY, 'd.known.reached < d.first { logged }', 'd.known.reached < d.first { logged + 1 }')]),
    ("two loads count on the same room", 'full: two loads', '', [(TIDY, 'd.space.free() + d.promised + spare', 'd.space.free() + spare')]),
    ("giving up a load doesn't give back its room", 'full: two loads', '', [(LOAD, 'loader.abandon(mut d.space); d.promised -= ready }', 'loader.abandon(mut d.space); let _ = ready }')]),
    ("finishing a load doesn't give back its room", 'odd: a load', '', [(LOAD, '        d.promised -= ready\n        match', '        let _ = ready\n        match')]),
    ("a value that's too long makes the file grow", 'odd: a load', '', [(LOAD, LOOK_AHEAD, LOOK_AHEAD.replace(' && value.len <= hemolith.pages.MAX_VALUE', ''))]),
    ("a key that's too long makes the file grow", 'odd: a load', '', [(LOAD, LOOK_AHEAD, LOOK_AHEAD.replace('key.len <= hemolith.pages.MAX_KEY && ', ''))]),
    ("the root counts the pages of a write that was refused", 'full: a root never', '', [(TIDY, PAGES_LENGTH, PAGES_LENGTH.replace('d.length()', 'd.space.pages()'))]),
    ("the root counts pages that came after the flush", 'full: a root doesn', '', [(TIDY, PAGES_LENGTH, ''), (TIDY, '    let generation = saved.generation + 1\n', PAGES_LENGTH + '    let generation = saved.generation + 1\n')]),
    ("expects to find a page that has been replaced", 'threads: a session', '', [(TIDY, 'let waits = match', 'let waits = true || match')]),
    ("writes pages that nobody needs any more", 'ordinary: a tidy-up', '', [(TIDY, '        for page in freed { forget_page(s.store, mut d, page) }\n', '        let _ = freed\n')]),
    ("doesn't count a refused structure change", 'full: refusals', '', [(WRITE, 's.drop_pages(move inner); s.count_refusal(e); fail e }', 's.drop_pages(move inner); fail e }')]),
    ("doesn't count a refused load", 'full: refusals', '', [(LOAD, 'is .Err(e) { s.count_refusal(e); fail e }', 'is .Err(e) { fail e }')]),
    ("a full disk is just an error when it makes a database", 'full: making', '', [(STORE, 'if is_full(e.kind) { .DiskFull } else { .Disk { kind: e.kind } }', '.Disk { kind: e.kind }')]),
    # What the third review and the kill runs found.
    ("leaves the older page waiting when its number is used again", 'threads: a page', '', [(WRITE, '    s.store.with_desk { mut d => for p in sealed.pages { forget_page(s.store, mut d, p.at.page) } }\n', '')]),
    ("a save that was waiting writes to the log after the database has stopped", 'errors: a save', '', [(WRITE, STOPPED_IN_WAIT, '    if (try log.wait')]),
    ("closing writes after the database has stopped", 'errors: a save', '', [(STORE, 'if !core.is_stopped() { core', 'if true { core'), (TIDY, STOPPED_IN_ROOT, '')]),
    ("a save goes in the log after the database has stopped", 'threads: a save', '', [(WRITE, STOPPED_IN_ROOM, '')]),
    ("a full disk is just an error for the first root", 'full: making', '', [(OPEN, 'root) catch { e => fail new_file_error(e) }', 'root) catch { e => fail page_error(e) }')]),
    ("a tidy-up doesn't say that its note stopped the log", 'errors: a note', '', [(TIDY, '    leave_note(store, log)?\n', '    log.note() ?? {}\n')]),
    ("a structure change doesn't say that its note stopped the log", 'errors: a note', '', [(TIDY, '    leave_note(store, log) ?? {}\n', '    log.note() ?? {}\n')]),
    ("a tidy-up starts on another piece after the database has stopped", 'threads: a tidy-up', '', [(TIDY, STOPPED_IN_BATCH, '')]),
    ("a tidy-up writes its list of pages after the database has stopped", 'threads: a tidy-up', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    let placed', '    let placed')]),
    ("a root forgets that a log file had grown", 'damage: no root', '', [(TIDY, 'Known { sizes: larger(d.known.sizes, d.log_sizes), reached }', 'Known { sizes: d.log_sizes, reached }')]),
    ("counts part of a block as part of a log file", 'damage: a log file that loses', '', [(OPEN, '    size / LOG_BLOCK * LOG_BLOCK\n', '    size\n')]),
    ("only ever makes the data file longer by a whole step", 'full: opening', '', [(TIDY, 'step * step, want] {', 'step * step] {')]),
    ("makes changes again without the space that's kept back", 'full: deletes', '', [(OPEN, 's.store.spare_after(.Frees)', 's.store.spare_after(.Ordinary)')]),
    ("every save flushes the data file", 'ordinary: saves', '', [(TIDY, 'if logged >= d.first && d.known.reached < d.first { logged }', 'if logged > d.known.reached { logged }')]),
    ("gives its turn back as soon as it has it", 'ordinary: a write that', '', [(WRITE, 'if got { .Some(s.begin_in_turn()) }', 'if got { s.store.turn.release(1); .Some(s.begin_in_turn()) }')]),
    ("saves the last root again without a new number", 'wiped:', '', [(TIDY, 'with_desk({ mut d => d.saved.generation }) + 1, opening)?', 'with_desk({ mut d => d.saved.generation }), opening)?')]),
    ("the same, for the start of the data file", 'full: making', '', [(OPEN, '[0u8; 16]) catch { e => fail new_file_error(e) }', '[0u8; 16]) catch { e => fail page_error(e) }')]),
    # What the last review found.
    ("a root is written after the database has stopped", 'threads: nothing', '', [(TIDY, STOPPED_IN_ROOT, '')]),
    ("a note is written after the database has stopped", 'threads: nothing', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    log.note()', '    log.note()')]),
    ("a structure change writes to the log after the database has stopped", 'threads: nothing', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    let number = log', '    let number = log')]),
    ("a tidy-up flushes a burst while somebody else is flushing", 'threads: nobody', '', [
        (TIDY, '    if due {\n        s.flush_turn.acquire(1)\n        defer s.flush_turn.release(1)\n', '    if due {\n')]),
    ("says a save is safe without knowing how long the log's file is", 'errors: a save', '', [(WRITE, '    if looked.is_err() { store.stop(); fail Error.Stopped }\n', '    let _ = looked\n')]),
    ("closing tells the root about a save that hasn't been flushed", 'wiped: closing', '', [(TIDY, '    let logged = s.shown.with { mut v => v.state.logged }\n', '    let logged = s.with_desk { mut d => d.newest.logged }\n')]),
]

# These leave a caller waiting for ever, so a test that never ends is what noticing them looks like.
WAITS = {"a tidy-up doesn't give the file's turn back", "a tidy-up can't finish while a write waits for it", "keeps a turn that it can't use"}


def copy_workspace(root, to):
    for name in ('workspace.blood', 'package.lock'):
        shutil.copy(os.path.join(root, name), to)
    shutil.copytree(os.path.join(root, 'hemolith'), os.path.join(to, 'hemolith'), ignore=shutil.ignore_patterns('.blood'))


def try_one(root, parent, patches, tests, seeds):
    """Runs these tests with these patches. Gives back which failed, which hung, and what went wrong if it couldn't."""
    copy = tempfile.mkdtemp(prefix='mistake-', dir=parent)
    try:
        copy_workspace(root, copy)
        for file, old, new in patches:
            path = os.path.join(copy, file)
            code = open(path).read()
            if code.count(old) != 1:
                return [], [], f'the patch no longer fits {file}: {old[:60]!r} is there {code.count(old)} times'
            open(path, 'w').write(code.replace(old, new))
        # It stops at the first test that fails. One is enough.
        run = subprocess.run(['blood', 'test', 'hemolith/store', '--release', '-x', '-k', tests] + (['--seeds', seeds] if seeds else []),
                             cwd=copy, capture_output=True, text=True,
                             env={**os.environ, 'BLOOD_JOBS': str(JOBS), 'NO_COLOR': '1', 'BLOOD_NO_VERDICT_CACHE': '1', 'BLOOD_TEST_TIMEOUT_MS': str(TIMEOUT * 1000)})
        text = run.stdout + run.stderr
        total = re.search(r'executed=(\d+) passed=(\d+) failed=(\d+) skipped=\d+ refused=(\d+)', text)
        if not total or int(total[4]) or not int(total[1]):
            return [], [], "it doesn't compile:\n" + text[-1500:]
        failed, hung = [], []
        for test, how in re.findall(r'^hemolith\.store\.(.+?) \(depth[^\n]*\n  (?!pass)(\w+)', text, re.M):
            (hung if how == 'timeout' else failed).append(test)
        if len(failed) + len(hung) != int(total[3]):
            return [], [], f'{total[3]} tests failed, and this script only found the names of {len(failed) + len(hung)}:\n' + text[-1500:]
        return failed, hung, ''
    finally:
        shutil.rmtree(copy)


def main():
    parent, *rest = sys.argv[1:]
    # One copy at the start, so that every mistake goes into the same code even if somebody edits it meanwhile.
    root = tempfile.mkdtemp(prefix='code-', dir=parent)
    copy_workspace(os.getcwd(), root)
    start = time.time()
    chosen = [m for m in MISTAKES if not rest or any(text in m[0] for text in rest)]
    bad = 0
    print('| Planted mistake | Noticed | By |\n| --- | --- | --- |', flush=True)
    with concurrent.futures.ThreadPoolExecutor(SIDE_BY_SIDE) as pool:
        jobs = [(name, tests, pool.submit(try_one, root, parent, patches, tests, seeds)) for name, tests, seeds, patches in chosen]
        for name, tests, job in jobs:
            failed, hung, wrong = job.result()
            if wrong:
                print(f'BAD: {name}: {wrong}', flush=True)
                bad += 1
            elif failed or (hung and name in WAITS):
                print(f'| {name} | {"Yes" if failed else "Hung"} | {(failed + hung)[0]} |', flush=True)
            else:
                print(f'BAD: {name}: {tests!r} missed it, hung {hung}', flush=True)
                bad += 1
    shutil.rmtree(root)
    print(f'{len(chosen)} mistakes, {bad} bad, {time.time() - start:.0f} s')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
