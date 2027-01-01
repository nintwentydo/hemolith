"""Plants one mistake at a time in a copy of the store, and checks that the tests meant to notice it do.

Run from the workspace root: python3 hemolith/store/checks/mistakes.py FOLDER [TEXT...]
FOLDER is for the copies, and each TEXT picks mistakes by name.

Each mistake names the tests that have to notice it, and only those run. With `pages/` in front, they're tests of the pages. The script fails if they miss it, if a patch no longer fits
the code, or if a patched copy doesn't compile. Mistakes in how the store uses the log or the pages are sometimes easiest to plant in
those packages, but apart from those with `pages/` it's the store's own tests that have to notice.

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

STORE, TIDY, WRITE, OPEN, SESSION, LOAD, ROOTS, DROP = (f'hemolith/store/{name}.blood' for name in ('store', 'tidy', 'write', 'open', 'session', 'load', 'roots', 'drop'))
CACHE = 'hemolith/cache/changes.blood'
LOG, LOG_OPEN, LOG_BLOCK, LOG_RECORDS = (f'hemolith/log/{name}.blood' for name in ('log', 'open', 'block', 'records'))
PAGES_FILE, PAGES_READER, PAGES_WRITE, PAGES_RUN, PAGES_VIEW, PAGES_DROP, PAGES_SPACE = (f'hemolith/pages/{name}.blood' for name in ('file', 'reader', 'write', 'run', 'view', 'drop', 'space'))

# The first flush in save_root is for the pages, and the second is for the root.
FLUSH = '    store.flush()?\n'
MAP = '    let map = write_map(store, store.with_desk({ mut d => d.saved.map }), changes)?\n'
PAGES_LENGTH = '    let pages = store.with_desk { mut d => d.length() }\n'
PAGES_FLUSH = PAGES_LENGTH + '    store.flush_turn.acquire(1)\n    defer store.flush_turn.release(1)\n' + FLUSH
DATA_FLUSH = 'std.sys.Fs.sync(s.data, .Stable) catch {'
ROOT_FLUSH = '    std.sys.Fs.sync(s.data, .Stable) catch { e => fail Error.Disk { kind: e.kind } }\n'
RELEASE = '        let _ = d.space.release(last.number)\n'
LOG_WAIT = '    if (try log.wait(logged)).is_err() { s.store.stop(); fail Error.Stopped }\n'
TELL = '    s.tell_root(logged)?\n'
PUBLISH = '    s.store.publish(logged)\n'
# The store looks again closer to the disk, so a mistake that skips the first look has to skip these too.
STOPPED_IN_WAIT = '    if s.store.is_stopped() { fail Error.Stopped }\n    if (try log.wait'
STOPPED_IN_ROOM = '    // The database may have stopped while this write was making room.\n    if s.store.is_stopped() { fail Error.Stopped }\n'
STOPPED_IN_BATCH = "        // Somebody else's flush may have failed since the last batch.\n        if s.store.is_stopped() { fail Error.Stopped }\n"
STOPPED_IN_ROOT = '        // It may have stopped since the last flush, and then nothing more is written.\n        if s.is_stopped() { fail Error.Stopped }\n'
LOOK_AHEAD = '    if key.len <= hemolith.pages.MAX_KEY && value.len <= hemolith.pages.MAX_VALUE { l.look_ahead(s, value.len)? }\n'
# Keeping writes and tidy-ups in step.
SQUEEZE_TURN = '    if !s.store.file_turn.try_acquire(1) { let _ = s.store.never.acquire_timeout(1, std.time.millis(1)); return true }\n    defer s.store.file_turn.release(1)\n'
HELD_BACK_LOG = 'used > room + last_quarter(limit, patience)'
HELD_BACK_MEMORY = 'd.unwritten.len() > s.store.most_unwritten * 15 / 16 + s.store.most_unwritten * patience / 1024 / 32'
OURS = '        } else {\n            is_used(sp, n) || loaded.has(n)\n'
GOES_BY_SAFE = '        } else if number - 1 == sp.newest {\n            sp.live.has(n) || loaded.has(n)\n        } else {\n            sp.busy.has(n)\n'
PUBLISHES, FORGETS = (f'pub fn Space.{name}(mut sp: Space, s: Sealed) {{\n' for name in ('publish', 'forget'))
LOG_FLUSH = 'if !t.records.is_empty() { flush(fd)? }'

# What it does wrong, the tests that have to notice and the seeds they get if it isn't the usual eight, then (file, code, code to put there instead) for each
# place. Those with a number are the ones from the log trial.
MISTAKES = [
    ('1. says "saved" without a flush', 'power: any', '', [(WRITE, '    s.wait_for(done?)?\n', '    let _ = done?\n')]),
    ('1. the same, with several writers', 'threads: the power', '0:4', [(WRITE, '    s.wait_for(done?)?\n', '    let _ = done?\n')]),
    ('2. shows a change before the flush', 'threads: a refusal', '', [
        (WRITE, 'names: sealed.names }, move sealed, move unused)\n    if has_dropped', 'names: sealed.names }, move sealed, move unused)\n    store.publish(logged)\n    if has_dropped'), (WRITE, '    if seen { return }\n', '    let _ = seen\n')]),
    ("3. doesn't check that a root is whole", 'damage: to the newest', '', [(PAGES_FILE, '    if std.bytes.load_u32_le(b, PAGE - 4) != checksum(b.view_of()[..PAGE - 4]) { return .Damaged }\n', '')]),
    ("3. doesn't check that a block of the log is whole", 'damage:', '', [(LOG_BLOCK, '    if std.bytes.load_u32_le(block, 0) != std.hash.crc32(block[4..BLOCK]) { return .NotWhole }\n', '')]),
    ("3. doesn't check that a page is whole", 'damage: in any', '', [(PAGES_READER, '    if checksum(bytes) != at.sum { fail Error.Damaged { page: at.page, what: .Checksum } }\n', '')]),
    ("4. ignores a root's number", 'ordinary:', '', [(ROOTS, '(best.is_none() || root.generation > highest)', 'best.is_none()')]),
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
    ('10. keeps one root', 'power: any', '0:16', [(ROOTS, '    let first = r.newest_but(.None)\n', '    if !(r.slots[0] is .Failed) { return .Some(0) }\n    let first = r.newest_but(.None)\n')]),
    ('11. saves a write as two halves', 'power: any', '', [
        (WRITE, 'fn append_once(s: Session, log: hemolith.log.Log, time: i64, record: [u8], room: Room) -> u64 needs { std.sys.Fs } fails { Error } {\n',
                'fn append_once(s: Session, log: hemolith.log.Log, time: i64, record: [u8], room: Room) -> u64 needs { std.sys.Fs } fails { Error } {\n    if (try log.append(time, record[..record.len / 2])) is .Err(e) { fail log_error(e) }\n')]),
    ('12. tries a failed log flush again', 'errors: each', '', [(LOG, LOG_FLUSH, 'if !t.records.is_empty() { if !(try { flush(fd)?; true } catch { _ => false }) { flush(fd)? } }')]),
    ('12. tries a failed flush of the data file again', 'errors: each', '', [(TIDY, '    ' + DATA_FLUSH, '    if (try std.sys.Fs.sync(s.data, .Stable)).is_ok() { return }\n    ' + DATA_FLUSH)]),
    ("13. a tidy-up forgets what the last write did", 'power: any', '', [(TIDY, 'names: state.names, map, pages, mark', 'names: if last.number > 1 { last.names } else { state.names }, map, pages, mark')]),
    ('14. believes what Linux shows of the root slots', 'errors: a disk that stops', '', [(OPEN, 'let there = match (try hemolith.direct.Disk.read("$folder/data", at, hemolith.pages.PAGE)) {', 'let unasked: Result<Vec<u8>, std.sys.IoError> = .Err(std.sys.io(.Invalid, folder))\n    let there = match unasked {')]),
    ('15. takes damage in the middle of the log for the end', 'damage:', '', [
        (LOG_OPEN, 'if !fits || first.safe_blocks > first.found {', 'if !fits {'),
        (LOG_OPEN, '(b.0 != joiner.last || b.1 > first.found || !between_records(joiner))', '(b.0 != joiner.last)'),
        (LOG_OPEN, 'if second.safe_blocks > second.found { fail damaged_at(second) }', '')]),
    ('16. says a note is safe before a flush covers it', 'power: any', '0:16', [(LOG, 'index: s.next_block, safe_blocks: s.safe_blocks,', 'index: s.next_block, safe_blocks: s.next_block,')]),
    ("a log from another database is taken for its own", 'odd: a log from', '', [(LOG_OPEN, 'if h.database != database { fail', 'if false { fail'), (LOG_OPEN, 'if h.database != o.database { o.refused', 'if false { o.refused')]),
    ("takes another copy's log for the end of its own", 'copies: a log', '', [(LOG_OPEN, 'if is_from_other_copy(h, root) { fail Error.OtherCopy { file: generation % 2 } }', 'if is_from_other_copy(h, root) { w.ended = true; continue }')]),
    ("takes the log of another copy", 'copies: any', '0:2', [(LOG_OPEN, '&& h.opening != root.opening', '&& false')]),
    ("the root doesn't keep the number of the opening", 'copies: a log', '', [(TIDY, 's.mark.opening, ', '0, ')]),
    ("makes a database that has no ID", 'odd: a database', '', [(OPEN, 'let .Some(id) = options.id else { fail Error.NoId }', 'let id = options.id ?? std.Uuid.nil()')]),
    ("the log isn't told whose it is", 'odd: a log from', '', [(OPEN, 'hemolith.log.open(folder, file_id,', 'hemolith.log.open(folder, std.Uuid.nil(),')]),
    ("17. the log names a root that isn't safe yet", 'errors:', '', [(LOG, 'base: s.base, root: s.root,', 'base: s.base, root: s.generation,')]),
    # With this one, an opening on a disk that keeps failing never ends. So the tests in there run out of time.
    ('18. uses a slot again after its flush failed', 'roots.py', '', [(ROOTS, 'else { .Failed } }', 'else { .Free } }')]),
    ('19. lets writes in during a structure change', 'threads: everyone', '', [
        (WRITE, '    defer s.store.turn.release(1)\n    if (try s.ready_for(', '    s.store.turn.release(1)\n    if (try s.ready_for(')]),
    ("20. says a structure change is done too early", 'power: any', '0:16', [
        (ROOTS, ROOT_FLUSH, ''), (TIDY, 'let marked = mark_root(store, log) catch { _ => { store.stop(); fail Error.Stopped } }', 'let marked = state.logged')]),
    ('21. a refusal goes out before the flush under it', 'threads: a refusal', '', [(WRITE, '    s.wait_for(logged)?\n    answer\n', '    answer\n')]),
    # For this one, two threads have to meet. On a busy machine that has taken 15 tries, so it gets far more.
    ('21. the same, when the flush under it fails', 'threads: a write or flush', '0:100', [(WRITE, '    s.wait_for(logged)?\n    answer\n', '    answer\n')]),

    # A failed flush.
    ("carries on after a failed log flush", 'errors: each', '', [(WRITE, LOG_WAIT, '    if (try log.wait(logged)).is_err() { return }\n')]),
    # Nobody can read once the database has stopped, so a reader has to come in the moment before that.
    ("shows readers what a failed flush lost", 'threads: a write or flush', '0:100', [(WRITE, LOG_WAIT, '    if (try log.wait(logged)).is_err() { s.store.publish(logged); s.store.stop(); fail Error.Stopped }\n')]),
    ("a failed tidy-up doesn't stop the database", 'errors: each', '', [(TIDY, 'mark, log_sizes)? }\n    if done.is_none() { store.stop(); fail Error.Stopped }\n', 'mark, log_sizes)? }\n    if done.is_none() { return }\n')]),
    ("doesn't flush how long the data file is", 'power: a root never', '', [(TIDY, DATA_FLUSH, DATA_FLUSH.replace('.Stable', '.Ordered'))]),
    ("uses the pages of older roots before its own first root is safe", "damage: a root that can't be read for", '', [(OPEN, '        core.save_for_opening()?\n', '')]),
    ("doesn't flush what's waiting when it opens", 'errors: openings', '', [(OPEN, '        flush_first(folder, lock, data, is_proven)?\n', '')]),

    # Damage.
    ('one copy of each new root', 'damage: to the newest', '', [(TIDY, 'store.save_in_slots(saved.with_note(known), 2)?', 'store.save_in_slots(saved.with_note(known), 1)?')]),
    ('nothing in the log about a structure change', 'damage: to the newest', '', [(TIDY, 'let marked = mark_root(store, log) catch { _ => { store.stop(); fail Error.Stopped } }', 'let marked = state.logged')]),
    ("doesn't leave a note when things go quiet", 'damage: to the last', '', [(TIDY, '    leave_note(s.store, log)?\n', '    let _ = log\n')]),
    ("doesn't look at how long the log's files are", 'damage: a log file', '', [(OPEN, '        check_sizes(folder, found.known.sizes)?\n', '')]),
    ("doesn't save the size of a log file that grew", 'damage: a log file', '', [(TIDY, 'Known { sizes: larger(d.known.sizes, d.log_sizes), reached }', 'Known { sizes: d.known.sizes, reached }')]),
    ("believes how long a log file looks after a failed flush", 'errors: a failed', '', [(OPEN, 'mark, s.store.with_desk({ mut d => d.known.sizes }))?', 'mark, log_sizes(s.store.folder)?)?')]),
    ("the full check doesn't look at pages", 'damage: in any', '', [('hemolith/store/check.blood', '    problems\n}', '    let _ = problems\n    []\n}')]),

    # Room.
    ('keeps nothing back for deletes', 'full:', '', [(TIDY, '(if room == .Ordinary { s.options.kept_back / hemolith.pages.PAGE } else { 0 })', '0')]),
    ("doesn't check for room before a write goes in the log", 'full:', '', [(WRITE, '    s.room_for(pages + FEW, room)?\n', ''), (WRITE, '        store.make_room(highest(sealed), store.spare_after(room))?\n        put_pages(s, sealed, bytes)?\n        append', '        put_pages(s, sealed, bytes)?\n        append')]),
    ("doesn't tidy up when it runs out", 'full:', '', [(TIDY, 'if e != Error.DiskFull || !s.tidy_in_turn()? { fail e }', 'if e != Error.DiskFull || !s.tidy_in_turn()? || e == Error.DiskFull { fail e }')]),
    ('a refused write keeps its pages', 'full:', '', [(WRITE, 'e => { undo(store, sealed); if', 'e => { if')]),
    ("leaves an old page in memory when a tidy-up uses its number", 'threads: many', '0:16', [(TIDY, '    store.with_desk { mut d => for p in sealed.pages { hide_page(store, mut d, p.at.page) } }\n', '')]),
    ("leaves an old page in memory when a load uses its number", 'power: a day', '0:16', [(LOAD, '    store.with_desk { mut d => for p in out { hide_page(store, mut d, p.at.page) } }\n', '')]),
    ('a write as big as it likes', 'odd:', '', [(WRITE, '    if w.inner.pages() > w.most { fail', '    if false { fail')]),
    ('refuses its own old writes on opening', 'odd:', '', [(OPEN, 'let w = s.start(base, std.u64.MAX)', 'let w = s.start(base, s.store.options.write_bytes / hemolith.pages.PAGE)')]),

    # Being shared.
    ("two can open it at once", 'odd: only', '', [(OPEN, '    std.sys.Fs.lock(lock, .ExclusiveNonBlocking) catch', '    if false { std.sys.Fs.lock(lock, .ExclusiveNonBlocking)? } catch')]),
    ("uses another database's write", 'odd: a write', '', [(WRITE, '    if store != s.store.id { fail Error.OtherDatabase }\n    if time', '    let _ = store\n    if time')]),
    ('two at once can write to the data file', 'threads: whoever runs', '', [(TIDY, SQUEEZE_TURN, '')]),
    ("never waits for a tidy-up that can't keep up", 'threads: writes', '0:4', [(TIDY, f'{HELD_BACK_LOG} || {HELD_BACK_MEMORY}', f'false && ({HELD_BACK_LOG} || {HELD_BACK_MEMORY})')]),
    ("the full check doesn't hold what it reads", 'threads: a full check', '', [
        ('hemolith/store/check.blood', '        let _ = d.space.hold(d.saved.number)\n', ''), ('hemolith/store/check.blood', '    store.with_desk { mut d => let _ = d.space.release(root.number) }\n', '')]),
    ("a tidy-up doesn't give the file's turn back", 'ordinary:', '', [(TIDY, '    defer store.file_turn.release(1)\n    defer store.with_desk', '    defer store.with_desk')]),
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
    ("doesn't flush a root with new sizes", 'damage: a log file that has', '', [(ROOTS, 'let done = try s.save_in_slot(slot, root)', 'let done = if copies == 1 { try { hemolith.pages.write_slot(s.data, s.layout, slot, root) catch { e => fail page_error(e) } } } else { try s.save_in_slot(slot, root) }')]),
    ("doesn't move on when the log is full and can't grow", 'full: a full disk', '', [(WRITE, 'if e != Error.DiskFull || !s.tidy_in_turn()? { fail e }; append_once', 'fail e; append_once')]),
    ("keeps the space that a file took before it couldn't grow", 'full: a file that', '', [(TIDY, 'let cut = try std.sys.Fs.truncate(s.data, have * hemolith.pages.PAGE)', 'let cut: Result<(), std.sys.IoError> = .Ok(())')]),
    ("carries on when it can't give that space back", 'full: a file that', '', [(TIDY, 'if !is_full(e.kind) || cut.is_err() {', 'let _ = cut\n        if !is_full(e.kind) {')]),
    ("a load writes to the file while somebody else has it", 'threads: a load', '', [(LOAD, '    store.file_turn.acquire(1)\n    defer store.file_turn.release(1)\n', '')]),
    ("a write that's refused late keeps its pages", 'full: a write that', '', [(WRITE, '    } catch { e => { undo(store, sealed); if', '    } catch { e => { if')]),
    ("a structure change that's refused late keeps its pages", 'full: a write that', '', [(WRITE, 'if placed is .Err(e) { undo(s.store, sealed); s.count', 'if placed is .Err(e) { s.count')]),
    ("a write that's refused early keeps the tree it loaded", 'ordinary: after a write', '', [(WRITE, 'room)) is .Err(e) { s.drop_pages(move inner); fail e }', 'room)) is .Err(e) { fail e }')]),
    ("a structure change that's refused early keeps the tree it loaded", 'ordinary: after a write', '', [(WRITE, '.Ordinary)) is .Err(e) { s.drop_pages(move inner); s.count', '.Ordinary)) is .Err(e) { s.count')]),
    ("a write with a bad time keeps the tree it loaded", 'ordinary: after a write', '', [(WRITE, 'if time == NO_TIME { s.drop_pages(move inner); ', 'if time == NO_TIME { ')]),
    ("starts a write after the database has stopped", 'errors: nothing', '', [(WRITE, 'if s.store.is_stopped() { if got { s.store.turn.release(1) }; fail Error.Stopped }\n', '')]),
    ("reads after the database has stopped", 'errors: nothing', '', [(SESSION, 'if v.stopped { Option<State>.None } else {', 'if v.stopped && false { Option<State>.None } else {')]),
    ("saves a write after the database has stopped", 'errors: nothing', '', [
        (WRITE, 'if s.store.is_stopped() || s.log.is_none() {', 'if s.log.is_none() {'), (WRITE, STOPPED_IN_ROOM, ''), (WRITE, STOPPED_IN_WAIT, '    if (try log.wait')]),
    ("saves the size that a log file has now, even if it's still growing", 'damage: a log file that is still', '', [(TIDY, 'store.save_again(next) catch', 'store.save_again(Known { sizes: log_sizes(store.folder)?, ..next }) catch')]),
    ("a flush doesn't notice that the one before it failed", 'threads: a tidy-up doesn', '', [
        (TIDY, "    // Whoever flushed last may have lost some of this caller's pages.\n    if s.is_stopped() { fail Error.Stopped }\n", ''), (ROOTS, STOPPED_IN_ROOT, '')]),
    ("a tidy-up puts the old size of a log file back", 'damage: a log file that has', '', [(TIDY, 'sizes: larger(d.known.sizes, log_sizes)', 'sizes: log_sizes')]),
    ("a tidy-up's root has the same number as one with new sizes", 'damage: a log file that grows', '', [
        (TIDY, '    if mark.number != state.logged { fail Error.BadRoot }\n', '    if mark.number != state.logged { fail Error.BadRoot }\n    let before = store.with_desk { mut d => d.saved.generation }\n'), (TIDY, 'generation: last.generation + 1, names', 'generation: before + 1, names')]),
    ("a write waits for a whole tidy-up because the log's file grew", 'damage: a log file that grows', '', [
        (TIDY, '    store.flush_turn.acquire(1)\n    defer store.flush_turn.release(1)\n    if store', '    store.file_turn.acquire(1)\n    defer store.file_turn.release(1)\n    store.flush_turn.acquire(1)\n    defer store.flush_turn.release(1)\n    if store')]),
    ("starts a write without its turn", 'ordinary: a write that', '', [(WRITE, 'acquire_timeout(1, std.time.nanos(left))', 'acquire_timeout(1, std.time.nanos(left)) || true')]),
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

    # After it has stopped, and what the second review found.
    ("a tidy-up with nothing to do says that a stopped database is fine", 'errors: a tidy-up says', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    if state.number', '    if state.number')]),
    ("a load writes after the database has stopped", 'errors: whatever', '', [(LOAD, '    if store.is_stopped() { fail Error.Stopped }\n', '')]),
    ("pages go to the file after the database has stopped", 'errors: whatever', '', [
        (TIDY, '    if s.store.is_stopped() { fail Error.Stopped }\n    let waiting', '    let waiting'), (TIDY, STOPPED_IN_BATCH, '')]),
    ("a root is saved again after the database has stopped", 'errors: whatever', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    // Somebody', '    // Somebody'), (ROOTS, STOPPED_IN_ROOT, '')]),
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
    ("the root counts pages that came after the flush", 'full: a root doesn', '', [(TIDY, PAGES_LENGTH, ''), (TIDY, '    let saved = Saved { number: state.number,', PAGES_LENGTH + '    let saved = Saved { number: state.number,')]),
    ("expects to find a page that has been replaced", 'threads: a session', '', [(TIDY, 'let waits = match', 'let waits = true || match')]),
    ("writes pages that nobody needs any more", 'ordinary: a tidy-up', '', [(TIDY, '        for page in freed { forget_page(s.store, mut d, page) }\n', '        let _ = freed\n')]),
    ("doesn't count a refused structure change", 'full: refusals', '', [(WRITE, 's.drop_pages(move inner); s.count_refusal(e); fail e }', 's.drop_pages(move inner); fail e }')]),
    ("doesn't count a refused load", 'full: refusals', '', [(LOAD, 'is .Err(e) { s.count_refusal(e); fail e }', 'is .Err(e) { fail e }')]),
    ("a full disk is just an error when it makes a database", 'full: making', '', [(STORE, 'if is_full(e.kind) { .DiskFull } else { .Disk { kind: e.kind } }', '.Disk { kind: e.kind }')]),
    # What the third review and the kill runs found.
    ("leaves the older page waiting when its number is used again", 'threads: a page', '', [(WRITE, '    s.store.with_desk { mut d => for p in sealed.pages { forget_page(s.store, mut d, p.at.page) } }\n', '')]),
    ("a save that was waiting writes to the log after the database has stopped", 'errors: a save', '', [(WRITE, STOPPED_IN_WAIT, '    if (try log.wait')]),
    ("closing writes after the database has stopped", 'errors: a save', '', [(STORE, 'if !core.is_stopped() { core', 'if true { core'), (ROOTS, STOPPED_IN_ROOT, '')]),
    ("a save goes in the log after the database has stopped", 'threads: a save', '', [(WRITE, STOPPED_IN_ROOM, '')]),
    ("a full disk is just an error for the first root", 'full: making', '', [(OPEN, 'root) catch { e => fail write_error(e) }', 'root) catch { e => fail page_error(e) }')]),
    ("a tidy-up doesn't say that its note stopped the log", 'errors: a note', '', [(TIDY, '    leave_note(store, log)?\n', '    log.note() ?? {}\n')]),
    ("a structure change doesn't say that its note stopped the log", 'errors: a note', '', [(TIDY, '    leave_note(store, log) ?? {}\n', '    log.note() ?? {}\n')]),
    ("a tidy-up starts on another piece after the database has stopped", 'threads: a tidy-up', '', [(TIDY, STOPPED_IN_BATCH, '')]),
    ("a tidy-up writes its list of pages after the database has stopped", 'threads: a tidy-up', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    let placed', '    let placed')]),
    ("a root forgets that a log file had grown", 'damage: no root', '', [(TIDY, 'Known { sizes: larger(d.known.sizes, d.log_sizes), reached }', 'Known { sizes: d.log_sizes, reached }')]),
    ("counts part of a block as part of a log file", 'damage: a log file that loses', '', [(OPEN, '    size / LOG_BLOCK * LOG_BLOCK\n', '    size\n')]),
    ("only ever makes the data file longer by a whole step", 'full: opening', '', [(TIDY, 'step * step, want] {', 'step * step] {')]),
    ("makes changes again without the space that's kept back", 'full: deletes', '', [(OPEN, 's.store.spare_after(.Frees)', 's.store.spare_after(.Ordinary)')]),
    ("every save flushes the data file", 'ordinary: saves', '', [(TIDY, 'if logged >= d.first && d.known.reached < d.first { logged }', 'if logged > d.known.reached { logged }')]),
    ("gives its turn back as soon as it has it", 'ordinary: a write that', '', [(WRITE, '? { .Some(s.begin_in_turn()) }', '? { s.store.turn.release(1); .Some(s.begin_in_turn()) }')]),
    ("saves the last root again without a new number", 'wiped:', '', [(TIDY, 's.save_last(Saved { generation: last.generation + 1, ..last }, known, 1)?', 's.save_last(last, known, 1)?')]),
    ("opens a data file from another database", 'odd: a data file', '', [(OPEN, 'if own != file_id {', 'if own != file_id && false {')]),
    ("a data file doesn't get its ID", 'odd: a data file', '', [(OPEN, 'hemolith.pages.create_file(data, id_bytes(id),', 'hemolith.pages.create_file(data, id_bytes(std.Uuid.nil()),')]),
    ("the same, for the start of the data file", 'full: making', '', [(OPEN, 'id_bytes(id), layout) catch { e => fail write_error(e) }', 'id_bytes(id), layout) catch { e => fail page_error(e) }')]),
    # Reading values a page at a time. The rest of that call's mistakes are in the pages package.
    ("a tree takes how many and how much the other way round", 'ordinary: values read', '', [(SESSION, 't.root, from, most, full, mut into', 't.root, from, full, most, mut into')]),
    ("a write takes how many and how much the other way round", 'ordinary: values read', '', [(WRITE, 'i.part_onto(tree, from, limit, full,', 'i.part_onto(tree, from, full, limit,')]),
    ("a write reads values from the tree after the right one", 'ordinary: values read', '', [(WRITE, 'i.part_onto(tree, from,', 'i.part_onto(tree + 1, from,')]),
    ("a write always reads values from the start", 'ordinary: values read', '', [(WRITE, 'i.part_onto(tree, from,', 'i.part_onto(tree, [],')]),
    ("a write that refuses to read leaves what it read before", 'ordinary: values read', '', [(WRITE, '    out.clear()\n    check_reader(w, s)?\n', '    check_reader(w, s)?\n')]),
    # What the last review found.
    ("a root is written after the database has stopped", 'threads: nothing', '', [(ROOTS, STOPPED_IN_ROOT, '')]),
    ("a note is written after the database has stopped", 'threads: nothing', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    log.note()', '    log.note()')]),
    ("a structure change writes to the log after the database has stopped", 'threads: nothing', '', [(TIDY, '    if store.is_stopped() { fail Error.Stopped }\n    let number = log', '    let number = log')]),
    ("a tidy-up skips its flush because somebody else is flushing", "threads: a tidy-up doesn't count", '', [(TIDY, PAGES_FLUSH, PAGES_LENGTH + '''    let busy = !store.flush_turn.try_acquire(1)
    if busy { store.flush_turn.acquire(1) }
    defer store.flush_turn.release(1)
    if !busy { store.flush()? }
''')]),
    ("a tidy-up flushes a burst while somebody else is flushing", 'threads: nobody', '', [
        (TIDY, '    if due {\n        s.flush_turn.acquire(1)\n        defer s.flush_turn.release(1)\n', '    if due {\n')]),
    ("asks the disk how long the log's file is after a save", 'errors: a save', '', [
        (TIDY, 'fn Core.look_at_sizes(s: Core, log: hemolith.log.Log) {', 'fn Core.look_at_sizes(s: Core, log: hemolith.log.Log) needs { std.sys.Fs } {'),
        (TIDY, '    let sizes = log.sizes()\n    s.with_desk', '    let sizes = log_sizes(s.folder) ?? { s.stop(); return }\n    s.with_desk')]),
    ("closing tells the root about a save that hasn't been flushed", 'wiped: closing', '', [(TIDY, '    let logged = s.shown.with { mut v => v.state.logged }\n', '    let logged = s.with_desk { mut d => d.newest.logged }\n')]),
    ("puts the wrong page's bytes in memory", 'power: a day', '', [(WRITE, 'put_page(s, p.at, bytes[i])?', 'put_page(s, p.at, bytes[i / 2])?')]),
    ('keeps memory once every write is safe', 'memory: the next write', '', [(STORE, '        spare_memory(s, mut d)\n    }\n}\n\n/// Makes the newest', '        Vec.new<Vec<u8>>()\n    }\n}\n\n/// Makes the newest')]),
    ('the same, in a made-up day', 'power: a day', '', [(STORE, '        spare_memory(s, mut d)\n    }\n}\n\n/// Makes the newest', '        Vec.new<Vec<u8>>()\n    }\n}\n\n/// Makes the newest')]),
    ('keeps as much memory as the biggest write used', "memory: there's never", '', [(STORE, 'let most = std.num.min(waiting, std.num.min(MOST_KEPT, s.options.write_bytes / hemolith.pages.PAGE))', 'let most = waiting')]),
    ("loses the memory that a write didn't need", 'memory: the next write', '', [(WRITE, '    unused.append_move(move bytes)\n', '    unused.clear()\n    unused.append_move(move bytes)\n')]),
    ('never uses the memory again', 'memory: the next write', '', [(PAGES_WRITE, 'w.memory.try_pop() ?? Vec.with_capacity<u8>(PAGE)', 'Vec.with_capacity<u8>(PAGE)')]),
    ('lays a page out over what was in the memory', 'memory: what was in it', '', [(PAGES_RUN, '    b.clear()\n    b.resize_u8(PAGE, 0)\n', '    b.resize_u8(PAGE, 0)\n'), (PAGES_WRITE, '    bytes.clear()\n    w.drafts.push(', '    w.drafts.push(')]),
    ('a write that fails late keeps its memory', 'memory: a write that fails', '', [
        (WRITE, '    } catch { e => { undo(store, sealed); if', '    } catch { e => { undo(store, sealed); store.with_desk { mut d => d.memory.push(Vec.filled<u8>(8192, 1)) }; if')]),
    ("puts a page in memory that isn't there", 'memory: a page whose bytes', '', [(CACHE, '    if !page.is_whole() { fail .NotWhole { page: at.page } }\n', '')]),
    ("reads a page that isn't there", 'memory: a page whose bytes', '', [(PAGES_VIEW, '{ p.words.len() == WORDS && len <= PAGE && at <= PAGE - len }', '{ len <= PAGE && at <= PAGE - len }')]),
    ("keeps a page that isn't there", 'memory: a page whose bytes', '', [(CACHE, '    if !page.is_whole() {\n', '    if false {\n')]),
    ('a quiet database keeps the empty list', 'memory: a write that needs hardly', '', [(STORE, 'if most == 0 { 0 } else { LONGEST_LIST }', 'LONGEST_LIST')]),
    ('makes the new list for used memory too long', "memory: there's never", '', [(STORE, 'Vec.with_capacity<Vec<u8>>(stays)', 'Vec.with_capacity<Vec<u8>>(waiting)')]),

    # The rule for the root slots. The README says why each part of it has to be there. `roots.py` is the script beside this one.
    ("a slot that couldn't be read is written over at once", 'roots: which', '', [(ROOTS, '    between < NEW_OPENING || (', '    true || (')]),
    ("a slot that couldn't be read is never written over", 'roots.py', '', [(ROOTS, 'if r.slots[i] is .Unreadable { return .Some(i) }', 'if r.slots[i] is .Unreadable { continue }')]),
    ("doesn't see that a new opening's root is a copy", 'roots.py', '', [(ROOTS, '(between == NEW_OPENING && ', '(false && ')]),
    ("only leaves the newest root alone", 'roots: which', '', [(ROOTS, 'let second = r.newest_but(first)', 'let second = first')]),
    ("doesn't take the oldest root", 'roots.py', '', [(ROOTS, 'if root.generation < lowest {', 'if best.is_none() {')]),
    ("a new opening counts on by one", 'roots.py', '', [(TIDY, 'last.generation + NEW_OPENING,', 'last.generation + 1,')]),
    ("a new opening saves its first root in one slot", 'roots.py', '', [(TIDY, 'NEW_OPENING, ..last }, known, 2)?', 'NEW_OPENING, ..last }, known, 1)?')]),
    ("goes on after a slot has failed", 'roots.py', '', [(ROOTS, 'if !can_go_on { s.stop(); fail e }', 'let _ = can_go_on')]),
    ("doesn't try another slot while it opens", 'damage: a root slot', '', [(ROOTS, 'if !can_go_on { s.stop(); fail e }', 'let _ = can_go_on; s.stop(); fail e')]),
    ("numbers go up for ever", 'damage: a root with', '', [(ROOTS, 'if root.generation > hemolith.pages.MOST ||', 'if false ||')]),
    ("reads a slot only once", 'errors: a root slot', '', [(OPEN, '    let first = try from_disk(folder, data, at)\n', '    let first: Result<Vec<u8>, std.sys.IoError> = .Ok(from_disk(folder, data, at) catch { e => fail disk_error(e) })\n')]),
    ("goes on with two slots that can't be read", 'damage: two root slots', '', [(OPEN, 'if unreadable is .Some(_) { fail e }; ', '')]),
    ("doesn't look at every page when a slot can't be read", "damage: a root that can't be read isn", '', [(OPEN, 'if unreadable.is_some() && hemolith.pages', 'if false && hemolith.pages')]),
    ("gives up after one round of flushes that fails", 'errors: old trouble', '', [(OPEN, '    if !is_proven { fail e }\n    if flush_all(folder, lock, data, is_proven) is .Some(e) { fail e }\n', '    let _ = is_proven\n    fail e\n')]),
    ("a round of flushes ends at the first error", 'errors: old trouble', '', [(OPEN, 'is_full(e.kind)) { why = .Some(disk_error(e)) } }\n    }', 'is_full(e.kind)) { return .Some(disk_error(e)) } }\n    }')]),
    ("takes half a slot for a damaged one", 'damage: half a slot', '', [(OPEN, '    if there.len() < hemolith.pages.PAGE && at + there.len() < std.sys.Fs.size(data)? { fail std.sys.io(.UnexpectedEof, "$folder/data") }\n', '')]),
    ("a root whose flush fails doesn't stop a database that's in use", 'errors: a root whose', '', [(OPEN, '    core.with_desk { mut d => d.roots.can_go_on = false }\n', '')]),
    ("a full disk is just an error for a root", 'full: a disk that', '', [(ROOTS, '{ write_error(error) }', '{ page_error(error) }')]),
    ("opening doesn't flush the data file first", 'roots.py', '', [(OPEN, '    std.sys.Fs.sync(data, .Stable) catch { e => why = .Some(why ?? Error.Disk { kind: e.kind }) }\n', '')]),
    ("opening doesn't change anything before it flushes", 'roots.py', '', [(OPEN, 'let wrote = try std.sys.Fs.write_at(lock, 0, std.bytes.of_str(IN_LOCK))\n', 'let wrote: Result<u64, std.sys.IoError> = .Ok(0)\n')]),
    ("opening doesn't make sure of the data file's name", 'odd: a database that', '', [(OPEN, '    std.sys.Fs.sync_dir_os(std.path.OsPath.from_str(folder)) catch { e => why = .Some(why ?? disk_error(e)) }\n', '')]),
    ("goes on after a disk that nobody tested says that it's full", 'disks: a full disk', '', [(TIDY, 'if is_full(e.kind) && s.warning.is_some() {', 'if false && s.warning.is_some() {')]),
    ("the log takes a full disk's word when a note may be lost", 'disks: nothing is saved', '', [(LOG, 'if has_note { flush(fd)? }', 'if false && has_note { flush(fd)? }')]),
    ("nobody notices that an empty lock file couldn't be flushed", 'disks: no room', '', [(OPEN, 'if !(is_proven && was_empty && ', 'if !(was_empty && ')]),
    ("a lock file that lost its bytes keeps a full disk's database shut", 'full: a lock file', '', [(OPEN, 'if !(was_empty && is_full(e.kind)) {', 'if !(was_empty && !was_empty && is_full(e.kind)) {')]),
    ("keeps the pages of every root that it finds", "full: a root that the log doesn", '', [
        (OPEN, 'hemolith.pages.Space.open(reader, layout, root, [])', 'hemolith.pages.Space.open(reader, layout, root, older)'),
        (OPEN, '    let size = std.sys.Fs.size(data) catch { e => fail disk_error(e) }\n    let (space', """    let older: Vec<hemolith.pages.SavedRoot> = []
    for s in roots.slots { if s is .Has { root: r } && r.number != root.number { older.push(hemolith.pages.SavedRoot { extra: r.extra.clone(), ..r }) } }
    let size = std.sys.Fs.size(data) catch { e => fail disk_error(e) }
    let (space""")]),
    ("makes a database with its first root in one slot", 'odd: a new database', '', [(OPEN, 'for slot in 0u64..2 { hemolith.pages.write_slot', 'for slot in 0u64..1 { hemolith.pages.write_slot')]),

    # Which disks, and making a database.
    ("makes a database on any file system", 'disks: a database', '', [
        (OPEN, 'if !options.allow_unproven_disk && doubt_about(nearest(folder)?, "data.new")', 'if false && doubt_about(nearest(folder)?, "data.new")'), (OPEN, 'if !options.allow_unproven_disk && doubt_about(folder, "data.new")', 'if false && doubt_about(folder, "data.new")')]),
    ("only asks about the file system before there's a file", 'disks: a database', '', [(OPEN, 'if !options.allow_unproven_disk && doubt_about(folder, "data.new")', 'if false && doubt_about(folder, "data.new")')]),
    ("asks about the file system with a file that's nearly empty", 'disks: a database', '', [(OPEN, 'if !options.allow_unproven_disk && doubt_about(folder, "data.new")', 'if !options.allow_unproven_disk && doubt_about(folder, "lock")')]),
    ("leaves half a database on a disk that it refuses", 'disks: a database', '', [(OPEN, '        std.sys.Fs.remove("$folder/data.new") catch { e => fail disk_error(e) }\n        fail why\n', '        fail why\n')]),
    ("makes the folder before it asks about the file system", 'disks: a database', '', [(OPEN, 'if !options.allow_unproven_disk && doubt_about(nearest(folder)?, "data.new")', 'if false && doubt_about(nearest(folder)?, "data.new")')]),
    ("asks about the disk of a database that's there already", 'disks: a database', '', [(OPEN, 'if !exists("$folder/data")? { check_disk(folder, options)? }', 'check_disk(folder, options)?')]),
    ("doesn't warn about the file system", 'disks: a database', '', [(OPEN, 'warning: doubt, cache', 'warning: .None, cache')]),
    ("flushes a second time where nobody tested that", 'disks: a flush', '', [(OPEN, '    if !is_proven { fail e }\n', '')]),
    ("tries another slot where nobody tested that", 'disks: a flush', '', [(OPEN, 'Roots { slots, can_go_on: is_proven }', 'Roots { slots, can_go_on: is_proven || true }')]),
    ("goes by what Linux says about direct reads, without trying one", 'disks: a database', '', [('hemolith/store/disks.blood', ' && !refuses\n', ' && (refuses || true)\n')]),
    ("only asks about the disk of the data file", 'disks: each of', '', [('hemolith/store/disks.blood', '["data", "log0", "log1"]', '["data"]')]),
    ("doesn't ask about the disk of the folder itself", 'disks: each of', '', [('hemolith/store/disks.blood', 'if is_proven(kind) { .None }', 'if is_proven(kind) || true { .None }')]),
    ("takes a file system that nobody can ask about for a good one", 'disks: one that', '', [('hemolith/store/disks.blood', '?? hemolith.direct.About { kind: 0,', '?? hemolith.direct.About { kind: hemolith.direct.EXT4,')]),
    ("making a database deletes somebody's log0", 'odd: making', '', [(OPEN, 'if !is_ours { fail Error.AlreadyThere }', 'let _ = is_ours')]),
    ("the same, if it's beside a data.new that a power cut left", 'odd: making it again', '', [(OPEN, '{ is_likely_own(folder, name, id)? } else { false }', '{ let _ = id; true } else { false }')]),
    ("making a database writes over somebody's lock", 'odd: making', '', [(OPEN, '    if !is_our_lock(lock)? { fail Error.AlreadyThere }\n', '')]),
    ("a lock that a power cut left empty stops a new database", 'odd: a crash', '', [(OPEN, 'if there[i] != 0 && there[i]', 'if there[i]')]),
    ("leaves files behind when it won't make a database", 'odd: making', '', [(OPEN, '    if !exists("$folder/lock")? { check_free(folder)? }\n', '')]),
    ("making a database only looks at how long somebody's lock is", 'odd: a short lock', '', [(OPEN, '{ if there[i] != 0 && there[i] != ours[i] { return false } }', '{ if there[i] != 0 && there[i] != ours[i] && false { return false } }')]),
    ("making a database only looks at the first page of data.new", 'odd: a damaged database', '', [(OPEN, '        if all.any({ b => b != 0 }) { fail Error.AlreadyThere }\n', '        let _ = all\n')]),
    ("making a database doesn't look at how long data.new is", 'odd: a damaged database', '', [(OPEN, '    if size > layout.first() * hemolith.pages.PAGE { fail Error.AlreadyThere }\n', '')]),
    ("making a database gives up on its own data.new", 'odd: a crash', '', [(OPEN, '{ was_left(folder)? } else { .None }\n', '{ was_left(folder)? } else { .None }\n    if left.is_some() { fail Error.AlreadyThere }\n')]),
    ("won't make a database in a special folder", 'odd: the folders', '', [(OPEN, '.Denied | .Invalid | .NotPermitted)', '.Denied | .NotPermitted)')]),
    ("doesn't flush the folders above a new one", 'odd: the folders', '', [(OPEN, '    for (up, there) in above {\n', '    for (up, there) in above {\n        if there || !there { break }\n')]),
    ("only flushes the folder right above", 'odd: the folders', '', [(OPEN, '        if up == "." { break }\n', '        if up != "" { break }\n')]),
    ("doesn't say so if a folder above can't be flushed", 'odd: the folders', '', [(OPEN, 'if !(there && e.kind is .Denied | .Invalid | .NotPermitted) { fail disk_error(e) }', '{ let _ = (there, e) }')]),

    # Keeping writes and tidy-ups in step.
    ('a write that finds memory full writes out everything', 'pace: a write that finds', '', [(TIDY, 's.write_some(s.store.burst_pages())?', 's.write_some(std.u64.MAX)?')]),
    ('a write gives up once it has found memory full', "pace: a write that's bigger", '', [(WRITE, 'if !(s.squeeze()?) { tries += 1 }', '{ let _ = s.squeeze()?; tries += TRIES }')]),
    ("a write that's bigger than memory can't be made again when opening", 'pace: a large write', '', [(WRITE, 'if !(s.squeeze()?) { tries += 1 }', 'if s.log.is_none() || !(s.squeeze()?) { tries += 1 }')]),
    ("a page number that's used again before the next root counts as written", 'pace: a large write', '', [
        (STORE, "    written: u64,\n}\n\n/// A point on a line", "    written: u64,\n    in_file: Map<u32, bool>,\n}\n\n/// A point on a line"),
        (OPEN, 'tidied: 0, written: 0,', 'tidied: 0, written: 0, in_file: Map.new<u32, bool>(),'),
        (TIDY, "        for page in freed { forget_page(s.store, mut d, page) }\n", "        for page in freed { forget_page(s.store, mut d, page) }\n        let again = [page for page in d.unwritten.keys() if d.in_file.contains(page)]\n        for page in again { if d.unwritten.remove(page) is .Some(u) { let _ = s.store.cache.written(u.ticket) } }\n"),
        (TIDY, 'if s.store.cache.written(w.ticket) { let _ = d.unwritten.remove(w.at.page) }', 'if s.store.cache.written(w.ticket) { let _ = d.unwritten.remove(w.at.page) }; d.in_file.insert(w.at.page, true)'),
        (TIDY, '        d.tidied += 1\n', '        d.tidied += 1\n        d.in_file.clear()\n')]),
    ('a write gives up on memory while a tidy-up is making room', 'pace: a write that finds memory full while', '', [(TIDY, 'acquire_timeout(1, std.time.millis(1)); return true }', 'acquire_timeout(1, std.time.millis(1)); return false }')]),
    ('counts a page that finds memory full each time it asks', 'pace: a write that waits', '', [(WRITE, 'if !was_full { was_full = true; ', 'if true { ')]),
    ("whoever waits for room in memory doesn't look if the store has stopped", 'pace: a write that waits', '', [
        (TIDY, '    if s.store.is_stopped() { fail Error.Stopped }\n    if !s.store.file_turn.try_acquire(1) { let _', '    if s.store.is_stopped() || !s.store.file_turn.try_acquire(1) { let _')]),
    ("memory that's filling up doesn't make a tidy-up due", 'pace: memory', '', [(TIDY, 'd.unwritten.len() >= many || ', 'd.unwritten.len() > many * 1000 || ')]),
    ('waits for another tidy-up with the turn', 'pace: whoever wants', '', [
        (TIDY, '        s.store.turn.release(1)\n        s.store.file_turn.acquire(1)\n        s.store.file_turn.release(1)\n        s.store.turn.acquire(1)\n', '        s.store.file_turn.acquire(1)\n        s.store.file_turn.release(1)\n')]),
    ("writes don't keep in step with a tidy-up, and only stop at the end", 'pace: while a tidy-up', '', [(TIDY, 'if done >= whole { return top }', 'if done <= whole { return top }')]),
    ("writes aren't held back when memory is nearly full", 'pace: writes stop', '', [(TIDY, f' || {HELD_BACK_MEMORY}', '')]),
    ('new writes overtake whoever has waited longest', 'pace: while a tidy-up', '', [(TIDY, ' + last_quarter(limit, patience)', '')]),
    ('every write is held back once a tidy-up runs', 'pace: while a tidy-up', '', [(TIDY, 'used: s.step_limit() / 2 }', 'used: 0 * s.step_limit() }')]),
    ('everyone waits for most of a tidy-up after one large record', 'pace: after one large', '', [(WRITE, '    store.keep_in_step(log.used())\n', '')]),
    ("everyone waits for a tidy-up's last flushes after one large record", 'pace: after one large', '', [(TIDY, '    s.store.with_desk { mut d => d.pace.is_out = true }\n', '')]),
    ('a lone writer is held back with plenty of room', 'pace: a lone writer', '', [(TIDY, 'else { limit / 4 * 7 }', 'else { limit / 2 }')]),
    ('a delete is held back for as long as it takes', 'pace: a delete that asks', '', [(TIDY, 'is_behind && !nobody_comes', 'is_behind')]),
    ('each short wait starts its second again', 'pace: a delete that asks', '', [(WRITE, '    let left = wait\n', '    let left = wait\n    s.store.with_desk { mut d => d.pace.idle = 0 }\n')]),
    ("nobody counts a try that doesn't wait", 'pace: a write that never wants', '', [(WRITE, 'if slept < NAP { s.nap(NAP - slept) }; return false', 'return false')]),
    ('a tidy-up that never ends starts the second again', 'pace: only a tidy-up', '', [(WRITE, '        if !d.pace.is_running {\n', '        if d.pace.is_running { d.pace.idle = 0 } else {\n')]),
    ('nobody gets a second any more after the first time', 'pace: a delete that asks', '', [(TIDY, '    store.with_desk { mut d => d.pace.idle = 0 }\n', '')]),
    ('nobody tidies up once a keeper has come back and gone again', 'pace: only a tidy-up', '', [(TIDY, 'd.pace.is_overdue || d.pace.idle >= OVERDUE', 'd.pace.is_overdue')]),
    ('everyone waits for a second again after each tidy-up', 'pace: once nobody came', '', [(TIDY, '(p.idle >= OVERDUE || p.is_overdue) && !p.is_running', 'p.idle >= OVERDUE && !p.is_running')]),
    ('nobody hears that there is no keeper any more', 'pace: once nobody came', '', [(WRITE, 'if d.pace.idle >= OVERDUE { d.pace.is_overdue = true }', '')]),
    ("upkeep doesn't say that there's a keeper again", 'pace: once nobody came', '', [(TIDY, '    s.store.with_desk { mut d => d.pace.is_overdue = false }\n', '')]),
    ("writes that do the tidy-ups themselves don't keep in step", 'pace: writes that do', '', [(TIDY, '(p.idle >= OVERDUE || p.is_overdue) && !p.is_running', 'p.idle >= OVERDUE || p.is_overdue')]),
    ('everyone who waits counts the same second', 'pace: a second is a second', '', [(WRITE, '    if !counts { return }\n', '')]),
    ("a write waits for memory before a tidy-up is due", 'pace: a write never waits for memory', '', [(TIDY, 's.store.most_unwritten * 15 / 16', 's.store.most_unwritten / 16 * 15')]),
    ("doesn't count the zeros that a longer file needs", 'pace: a file that grows', '', [(TIDY, 'd.room = to; d.unflushed += to - have', 'd.room = to')]),
    ("counts pages that somebody else has flushed already", 'pace: a saved root', '', [(ROOTS, '    s.with_desk { mut d => d.unflushed = 0 }\n', '')]),
    # Dropping a tree. What's planted in the pages, their own tests have to notice.
    ("opening doesn't do the parts again", 'drop: opening needs', '', [(DROP, 'record.len() == 17 &&', 'record.len() == 18 &&')]),
    ("a part can't use the space that's kept back", 'drop: on a full disk, a drop', '', [(DROP, 'part_record(tree.name, most), .Frees)', 'part_record(tree.name, most), .Ordinary)')]),
    ('damage in a dropped tree stops the database', 'drop: a dropped tree with', '', [(DROP, '    n.close()\n', '    n.close()\n    if s.store.with_desk({ mut d => !d.damaged.is_empty() }) { fail Error.Stopped }\n')]),
    ('a part reads its pages from the disk while others wait', 'drop: a part has read', '', [(DROP, 'if next is .Some(tree) { w.drop_some(tree.name, most)? }', 'if next is .Some(tree) { w.drop_some(tree.name, 1)? }')]),
    ('does a part that somebody else has already done', 'drop: a part looks', '', [(DROP, 'tree.name)? == tree.root', 'tree.name)?.entries < std.u64.MAX')]),
    ("one read that fails is the end of a dropped tree's turn", "drop: if the disk can't read a page", '', [(DROP, 'if is_disk { d.unread.push(tree) }', 'if false { d.unread.push(tree) }')]),
    ("a tree that the disk can't read holds up those from before it", "drop: a page that the disk", '', [(DROP, 'if is_disk { n.close(); return .None }', 'if is_disk { left_out = true; break }')]),
    ("a bad disk is asked for a dropped tree's page all the time", "drop: if the disk can't read a page", '', [(DROP, 'd.rest = REST', 'd.rest = 1')]),
    ("a tree that's dropped now waits for one that can't be read", "drop: if the disk can't read a page", '', [(DROP, 'd.dropped = .Some(number); d.rest = 0', 'd.dropped = .Some(number)')]),
    ('damage in a dropped tree keeps the database from opening', 'drop: a dropped tree with', '', [(DROP, 'if !(e is .Page { error: .Damaged { .. } }) { fail e }', '{ fail e }')]),
    ("a page that can't be read now is taken for a damaged one", "drop: if the disk can't read a dropped", '', [(DROP, 'if !(e is .Page { error: .Damaged { .. } }) { fail e }', 'if !(e is .Page { .. }) { fail e }')]),
    ("a drop leaves nothing for the next write on a full disk", 'drop: on a full disk, the next', '', [(WRITE, ' else if has_dropped { s.clear_first() ?? {} }', '')]),
    ("whoever drops a tree does more than it has to", 'drop: a big tree', '', [(DROP, 'parts < MOST_PARTS && gone < enough && ', 'gone < std.num.max(enough, 1000) && ')]),
    ('dropped trees are still listed', 'drop: a big tree', '', [(SESSION, '.Some(end.view_of()), .Forwards)', '.None, .Forwards)')]),
    ('nobody hears that a tree was dropped', 'drop: a big tree', '', [(WRITE, '    if has_dropped { store.note_drop(base.number + 1) }\n    logged', '    let _ = has_dropped\n    logged')]),
    ('nobody hears that a load took the place of a tree', 'drop: a load', '', [(WRITE, '    if has_dropped { s.store.note_drop(base.number + 1) }\n', '    let _ = has_dropped\n')]),
    ("forgets a drop that readers can't see yet", "drop: a drop that isn't", '', [(DROP, 'if from <= number {', 'if from <= number + 1 {')]),
    ("nobody looks for dropped trees after opening", 'drop: a power cut', '', [(OPEN, 'dropped: .Some(0)', 'dropped: .None')]),
    ("parts never make a tidy-up due", 'drop: a tidy-up', '', [(TIDY, ' || d.cleared >= MANY_CLEARED', '')]),
    ("nobody counts what the parts let go of", 'drop: a tidy-up', '', [(DROP, 'd.cleared += pages', 'd.cleared += pages * 0')]),
    ("the count of what went never starts again", 'drop: a tidy-up', '', [(TIDY, '        d.cleared = 0\n', '')]),
    ("without a keeper, a dropped tree stays for ever", 'drop: if nobody', '', [(WRITE, 's.never_kept() { if s.log is .Some(log) { s.clear_dropped(log, std.u64.MAX, PART_WAIT) ?? {} } }', 'false {}')]),
    ("a write can use a dropped tree's number", "drop: a tree's number", '', [(WRITE, 'if tree >= hemolith.pages.DROPPED { fail Error.NotATree }', 'let _ = tree')]),
    ("a delete can use a dropped tree's number", "drop: a tree's number", '', [(WRITE, '-> bool needs { std.sys.Fs } fails { Error } {\n    check_size(w, s)?\n    check_tree(tree)?\n', '-> bool needs { std.sys.Fs } fails { Error } {\n    check_size(w, s)?\n')]),
    ("a save does the work of an upkeep that's only late", 'drop: if upkeep is only late', '', [(WRITE, 'if s.never_kept() {', 'if s.nobody_keeps() {')]),
    ("damage that shows when a part gets its page numbers stops the database", 'drop: a dropped tree with two', '', [(DROP, '        Error.Page { error } => { s.set_aside(tree, error); return .Changed },\n', '')]),
    ("damage that only shows when a part is done again keeps the database from opening", "drop: a part in the log that can't", '', [(DROP, '    seal_bytes(s.store, s.reader(), move parked)?\n}', '    seal_bytes(s.store, s.reader(), move parked) catch { _ => fail Error.Stopped }\n}')]),
    ("damage in a dropped tree holds up those from before it", 'drop: a damaged tree keeps', '', [(DROP, '        s.set_aside(tree, e)\n', '        s.set_aside(tree, e)\n        if !is_disk { break }\n')]),
    ("a tree waits because another one had its number", 'drop: a tree that went', '', [(PAGES_DROP, 'if !skip.contains(tree) {', 'if !skip.any({ t => t.name == name }) {')]),
    ("a tree that readers can't see yet waits for one that can't be read", 'drop: a page that the disk', '', [(DROP, 'if from <= number { if left_out', 'if from <= number || left_out { if left_out')]),
    ("a look ahead takes the memory that the next write needs", 'drop: a part takes', '', [(DROP, 'hemolith.pages.Write.begin(n.reader, names, number + 1)', 'hemolith.pages.Write.begin_with(n.reader, names, number + 1, s.store.with_desk { mut d => std.mem.take(mut d.memory) })')]),
    ("one call asks a bad disk about every tree", 'drop: a call to upkeep', '', [(DROP, 'if is_disk { n.close(); return .None }', '')]),
    ("a look only goes by what's on the list when it ends", 'drop: two looks', '', [(DROP, '        d.unread.clear()\n        if d.dropped', '        let left_out = left_out && !d.unread.is_empty()\n        d.unread.clear()\n        if d.dropped')]),
    ("a tidy-up stays due when there's nothing to do", 'drop: a tidy-up', '', [(TIDY, '        if d.newest.number == d.saved.number { d.cleared = 0 }\n', '')]),
    ("after a failed read, parts read from the disk while others wait", 'drop: after a read', '', [(DROP, '    s.seat.start_afresh()\n', '')]),
    ("a part is done to another tree when the database opens", 'drop: opening needs', '', [(DROP, 'do_part_again(s, base, std.bytes.load_u64_le(record, 9),', 'do_part_again(s, base, std.bytes.load_u64_le(record, 9) + 1,')]),
    ("a load can use a dropped tree's number", "drop: a tree's number", '', [(LOAD, '    if tree >= hemolith.pages.DROPPED { l.give_up(s); fail Error.NotATree }\n', '')]),
    ("a page of a dropped tree goes while an older state still needs it", 'pages/a dropped tree goes', '', [(PAGES_DROP, '    let_go(mut w, at, born)\n', '    let_go(mut w, at, w.number)\n')]),
    ("the pages of a dropped tree's long values stay in use", 'pages/a dropped tree goes', '', [(PAGES_DROP, '    for v in longs { let_go_value(mut w, v)? }\n', '')]),
    ("what's left of a dropped tree says it has more entries", 'pages/a dropped tree goes', '', [(PAGES_DROP, 'now.entries -= count', 'now.entries -= 1')]),
    ("what's left of a dropped tree keeps a top page over one other", 'pages/a dropped tree goes', '', [(PAGES_DROP, '    shorten(mut w, t)?\n', '')]),
    ('two trees dropped in one write get the same name', 'pages/trees that are', '', [(PAGES_DROP, 'w.next_dropped = name_after(w, name)?', 'w.next_dropped = name')]),
    ("a dropped tree gets the name of one that's still going", 'pages/trees that are', '', [(PAGES_DROP, 'else if next_to_go(w.s, w.trees[0].now, [])? is .Some(last) { name_after(w, last.name)? } else', 'else')]),
    ("nobody notices that a dropped tree has more pages than its root says", 'pages/a dropped tree with another', '', [(PAGES_DROP, 'if left.entries == 0 && left != EMPTY {', 'if left.entries == 0 && left != EMPTY && false {')]),
    ("nobody notices that a dropped tree has fewer pages than its root says", 'pages/a dropped tree with another', '', [(PAGES_DROP, '    if w.trees[t].now.entries > 0 { fail damaged(w.drafts', '    if w.trees[t].now.entries > 0 && false { fail damaged(w.drafts')]),
    ("takes pages from a tree that was never dropped", 'pages/a dropped tree goes', '', [(PAGES_DROP, '    if name < DROPPED { return }\n', '')]),
    ("takes pages from a tree in the write that drops it", 'pages/a dropped tree goes', '', [(PAGES_DROP, 'if w.trees[t].was.entries > 0 {', 'if w.trees[t].now.entries > 0 {')]),
    ("believes a dropped tree's page that says it's newer than the write", "pages/a page that says it's newer", '', [(PAGES_DROP, 'if !ok || born > w.number || count', 'if !ok || count')]),
    # Which pages a write may let go of.
    ("a write that isn't safe yet hides that a page has gone already", 'twice:', '', [(PAGES_SPACE, OURS, GOES_BY_SAFE)]),
    ("the same, for a part of a dropped tree", 'drop: opening never', '', [(PAGES_SPACE, OURS, GOES_BY_SAFE)]),
    ("the next write can let go of the same page again", 'pages/waiting: a write', '', [(PAGES_SPACE, ' && !sp.leaving.has(n)', '')]),
    ("the next write can't let go of what the last one made", 'pages/waiting: a write', '', [(PAGES_SPACE, ' || sp.coming.has(n)', '')]),
    ("the next write can't let go of what the last one loaded", 'pages/waiting: a write can let', '', [(PAGES_SPACE, '    sp.coming.add_all(s.loaded)\n', '')]),
    ("a write to the map counts as one to the trees", 'pages/waiting: the space', '', [(PAGES_SPACE, '    if s.number <= sp.newest { return }\n', '')]),
    ("a write that's published still counts as waiting", 'pages/waiting: the space', '', [(PAGES_SPACE, PUBLISHES + '    stop_waiting_for(mut sp, s)\n', PUBLISHES)]),
    ("a write that's forgotten still counts as waiting", 'pages/waiting: ', '', [(PAGES_SPACE, FORGETS + '    stop_waiting_for(mut sp, s)\n', FORGETS)]),
    ("what a published write let go of still counts as gone", 'pages/waiting: the space', '', [(PAGES_SPACE, '    for r in s.replaced { let _ = sp.leaving.remove(r.page.to_u64()) }\n', '')]),
    ("what a published write loaded still counts as waiting", 'pages/waiting: the space', '', [(PAGES_SPACE, '    for n in pages_in(s.loaded, .None) { let _ = sp.coming.remove(n) }\n', '')]),
    ('leaves those zeros for a save to flush', 'pace: a file that grows', '', [(TIDY, '>= 2 * s.store.burst_pages() {', '>= 2 * s.store.burst_pages() && false {')]),
]

# These leave a caller waiting for ever, so a test that never ends is what noticing them looks like.
WAITS = {"a tidy-up doesn't give the file's turn back", "a tidy-up can't finish while a write waits for it", "keeps a turn that it can't use",
         "whoever waits for room in memory doesn't look if the store has stopped", 'a lone writer is held back with plenty of room', 'a delete is held back for as long as it takes'}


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
        env = {**os.environ, 'BLOOD_JOBS': str(JOBS), 'NO_COLOR': '1', 'BLOOD_NO_VERDICT_CACHE': '1', 'BLOOD_TEST_TIMEOUT_MS': str(TIMEOUT * 1000)}
        names = [tests] if isinstance(tests, str) else tests
        if names == ['roots.py']:
            run = subprocess.run([sys.executable, 'hemolith/store/checks/roots.py', '--release'], cwd=copy, capture_output=True, text=True, env=env)
            found = re.search(r'^WRONG: (.*)', run.stderr, re.M)
            if (run.returncode != 0) != bool(found) or 'refused=0' not in run.stdout:
                return [], [], 'the script itself went wrong:\n' + (run.stdout + run.stderr)[-1500:]
            return ([f'roots.py: {found[1][:100]}'.replace('|', '/')] if found else []), [], ''
        # It stops at the first test that fails. One is enough.
        where = 'pages' if names[0].startswith('pages/') else 'store'
        names = [name.removeprefix('pages/') for name in names]
        run = subprocess.run(['blood', 'test', f'hemolith/{where}', '--release', '-x'] + [x for name in names for x in ('-k', name)] + (['--seeds', seeds] if seeds else []),
                             cwd=copy, capture_output=True, text=True, env=env)
        text = run.stdout + run.stderr
        total = re.search(r'executed=(\d+) passed=(\d+) failed=(\d+) skipped=\d+ refused=(\d+)', text)
        if not total or int(total[4]) or not int(total[1]):
            return [], [], "it doesn't compile:\n" + text[-1500:]
        failed, hung = [], []
        for test, how in re.findall(rf'^hemolith\.{where}\.(.+?) \(depth[^\n]*\n  (?!pass)(\w+)', text, re.M):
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
    if not chosen:
        sys.exit(f'no mistake has any of these in its name: {rest}')
    # A test that fails anyway would seem to notice everything.
    names = {tests for _, tests, _, _ in chosen}
    pages = {name for name in names if name.startswith('pages/')}
    for tests in filter(None, (sorted(names - pages - {'roots.py'}), sorted(pages), ['roots.py'] if 'roots.py' in names else [])):
        failed, hung, wrong = try_one(root, parent, [], tests, '')
        if failed or hung or wrong:
            sys.exit(f'With nothing planted, this went wrong already: {failed} {hung} {wrong}')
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
