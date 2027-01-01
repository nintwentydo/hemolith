"""Plants one mistake at a time in a copy of the log, and checks that the tests meant to notice it do.

Run from the workspace root: python3 hemolith/log/checks/mistakes.py FOLDER [--all] [TEXT]
FOLDER is for the copies, and TEXT picks mistakes by name.

Each mistake names the group of tests that has to notice it, and only that group runs. `--all` runs every group for every mistake and
shows which others notice too. It fails if a mistake's own group misses it, if a patch no longer fits the code, or if a patched copy
doesn't compile.

"Hung" means a test was still going after TIMEOUT seconds. A busy machine can do that too, so it only counts for the mistakes that
leave somebody waiting for ever, which are in WAITS. The models have their own planted mistakes, because they only share the design.
"""
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

GROUPS = ('ordinary', 'power', 'errors', 'damage', 'threads')
SIDE_BY_SIDE = 7
JOBS = 3
# The slowest test takes about 7 seconds by itself.
TIMEOUT = 25

LOG, OPEN, BLOCK, RECORDS = (f'hemolith/log/{name}.blood' for name in ('log', 'open', 'block', 'records'))
LETS_GO = '    open_gate(log.state.with { mut s => result(mut s); s.busy = false; s.now.share() })\n'
FLUSH = 'if !t.records.is_empty() { flush(fd)? }'
WRITE = 'if note || !t.records.is_empty() { put(fd, t.header.index * BLOCK, build_blocks(t.header, t.records.view_of()).view_of())? }'
GROWN = '        std.sys.Fs.sync(fd, .Stable)?\n        Option<std.sys.IoError>.None\n    } catch { e => .Some(e) }'


def rewrite_block_before(safe_blocks):
    """Changes what the block before this turn's says is safe, and its last few bytes if they're spare, and writes it again."""
    return ('let old = std.bytes.Bytes.new(); let _ = std.sys.Fs.read_at(fd, (t.header.index - 1) * BLOCK, BLOCK, mut old)?; '
            f'old.put_u64_le(32, {safe_blocks}); if std.bytes.load_u32_le(old.view_of(), 12).to_u64() < ROOM - 4 {{ old.put_u32_le(BLOCK - 4, 77) }}; let sum = std.hash.crc32(old.view_range(4, BLOCK)); old.put_u32_le(0, sum); '
            'put(fd, (t.header.index - 1) * BLOCK, old.view_of())?')


# What it does wrong, the group that has to notice, then (file, code, code to put there instead) for each place. The numbers are from
# the trial before this.
MISTAKES = [
    ('1. says "saved" without a flush', 'ordinary', [(LOG, FLUSH, '')]),
    ("3. doesn't check that a block is whole", 'damage', [(BLOCK, '    if std.bytes.load_u32_le(block, 0) != std.hash.crc32(block[4..BLOCK]) { return .NotWhole }\n', '')]),
    ("4. ignores a block's generation", 'damage', [
        (OPEN, 'if h.generation != generation { w.ended = true; continue }', ''),
        (OPEN, 'h.generation == generation && makes_sense', 'makes_sense')]),
    ('5. after a crash, starts the same generation again', 'power', [(OPEN, 'let generation = old.generation + 2', 'let generation = old.generation')]),
    ('7. keeps every generation in one file', 'ordinary', [
        (LOG, '{ if generation % 2 == 0 { f.log0 } else { f.log1 } }', '{ if generation > 0 { f.log0 } else { f.log1 } }'),
        (OPEN, 'h.index == index && h.generation % 2 == file &&', 'h.index == index &&')]),
    ('11. saves a record as two halves', 'ordinary', [
        (LOG, '{ add(log, time, bytes, log.options.kept_back)? }', '{ if bytes.len > 1 { let _ = add(log, time, bytes[0..bytes.len / 2], log.options.kept_back)? }; add(log, time, bytes[bytes.len / 2..bytes.len], log.options.kept_back)? }')]),
    ('11. hands over a record that was cut short', 'power', [
        (OPEN, 'else { o.done = true }', 'else { o.done = true; if o.joiner.left > 0 { o.joiner.last += 1; return .Some(Record { number: o.joiner.last, time: o.joiner.time, bytes: std.bytes.Bytes.into_vec(std.mem.take(mut o.joiner.bytes)) }) } }')]),
    ('12. tries a failed flush again', 'errors', [(LOG, FLUSH, 'if !t.records.is_empty() { if !(try { flush(fd)?; true } catch { _ => false }) { flush(fd)? } }')]),
    ('15. takes damage in the middle for the end', 'damage', [
        (OPEN, 'if !fits || first.safe_blocks > first.found {', 'if !fits {'),
        (OPEN, '(b.0 != joiner.last || b.1 > first.found || !between_records(joiner))', '(b.0 != joiner.last)'),
        (OPEN, 'if second.safe_blocks > second.found { fail damaged_at(second) }', '')]),
    ('16. says a note is safe before a flush covers it', 'power', [(LOG, 'index: s.next_block, safe_blocks: s.safe_blocks,', 'index: s.next_block, safe_blocks: s.next_block,')]),
    ("16. a note doesn't wait for the running flush", 'ordinary', [
        (LOG, 'if s.busy || !s.pending.is_empty() || nothing_new ||', 'if'),
        (LOG, 'index: s.next_block, safe_blocks: s.safe_blocks,', 'index: s.next_block, safe_blocks: if kind == .Note { s.next_block } else { s.safe_blocks },')]),
    ("17. names a root that isn't safe yet", 'power', [(LOG, 'base: s.base, root: s.root,', 'base: s.base, root: s.generation,')]),

    # Whose log it is.
    ("takes another database's blocks", 'damage', [(OPEN, "if h.database != database { fail", "if false { fail"), (OPEN, 'if h.database != o.database { o.refused', 'if false { o.refused')]),
    ("only looks at half of the database's ID", 'damage', [(OPEN, "if h.database != database { fail", "if h.database.hi != database.hi { fail")]),
    ("doesn't look whose a block is when it reads it again", 'damage', [(OPEN, 'if h.database != o.database { o.refused', 'if false { o.refused')]),
    ("calls another database's block damaged", 'damage', [
        (OPEN, 'if h.database != database { fail Error.OtherDatabase', 'if h.database != database && makes_sense(h, index, generation % 2, newest_root) { fail Error.OtherDatabase')]),
    ("doesn't put the ID in its blocks", 'ordinary', [(BLOCK, 'out.push_u64_be(first.database.hi)', 'out.push_u64_be(0)')]),

    # Which copy of the database it is.
    ("takes a wrong number for the end of the log", 'damage', [(OPEN, 'if is_from_other_copy(h, root) { fail Error.OtherCopy { file: generation % 2 } }', 'if is_from_other_copy(h, root) { w.ended = true; continue }')]),
    ("takes the blocks of another copy", 'damage', [(OPEN, '&& h.opening != root.opening', '&& false')]),
    ("doesn't look at the opening's number when it reads a block again", 'damage', [(OPEN, 'if is_from_other_copy(h, o.mark) { o.refused = .Some(Error.OtherCopy { file: generation % 2 }); return }', '')]),
    ("only looks at half of the opening's number", 'damage', [(OPEN, 'h.opening != root.opening', 'h.opening >> 32 != root.opening >> 32')]),
    ("only looks at the opening's number in the root's own generation", 'damage', [(OPEN, 'h.generation >= root.generation && h.opening', 'h.generation == root.generation && h.opening')]),
    ("refuses the old blocks of every earlier opening", 'power', [(OPEN, 'h.generation >= root.generation && h.opening', 'h.opening')]),
    ("gives each opening the same number", 'ordinary', [(OPEN, 'options.opening ?? another(old.opening)', 'options.opening ?? 5')]),
    ("doesn't use the number that the caller chose", 'ordinary', [(OPEN, 'options.opening ?? another(old.opening)', 'another(old.opening)')]),
    ("a switch forgets the opening's number", 'ordinary', [(LOG, 'number: s.last, opening: s.opening }', 'number: s.last }')]),
    ("doesn't put the opening's number in its blocks", 'ordinary', [(BLOCK, 'out.push_u64_le(first.opening)', 'out.push_u64_le(0)')]),

    # Waiting and turns.
    ('a waiter is told by the flush before its own', 'threads', [(LOG, 's.safe = t.last', 's.safe = s.last')]),
    ("doesn't check for a stop after a flush", 'ordinary', [
        (LOG, 'let step = log.state.with { mut s => if s.stopped {', 'let step = log.state.with { mut s => if s.stopped && s.safe < s.last {')]),
    ('counts a failed flush as saved', 'errors', [(LOG, '    if failed.is_some() { stop(log, failed) }\n', '')]),
    ('lets somebody else have a turn before it stops', 'threads', [
        (LOG, '    if failed.is_some() { stop(log, failed) }\n', ''),
        (LOG, LETS_GO, LETS_GO + '    if failed.is_some() { stop(log, failed) }\n')]),
    ("lets somebody else have a turn before it says what its own did", 'threads', [
        (LOG, LETS_GO, '    open_gate(log.state.with { mut s => s.busy = false; s.now.share() })\n    log.state.with { mut s => result(mut s) }\n')]),
    ("the next leader isn't woken", 'threads', [(LOG, LETS_GO, LETS_GO.replace('open_gate(', 'std.sync.Shared.release('))]),
    ('nobody leads after the first turn', 'threads', [(LOG, '    s.busy = true\n    s.led = false\n', '    s.busy = true\n')]),
    ('a stop wakes only some of the callers', 'threads', [(LOG, '    open_gate(move now)\n    open_gate(move next)\n', '    open_gate(move now)\n    std.sync.Shared.release(move next)\n')]),
    ("a leader who doesn't need the turn says nothing", 'threads', [(LOG, '    defer { if first { pass_on(log) } }\n', '')]),
    ("a leader who's refused says nothing", 'threads', [(LOG, '.Refuse { error } => fail error', '.Refuse { error } => { first = false; fail error }')]),
    ("a caller waits a turn too long", 'threads', [(LOG, 'number <= s.taken', 'number < s.taken')]),
    ('lets any amount wait in memory', 'ordinary', [(LOG, 'length > log.options.pending_limit && !s.pending.is_empty()', 'false')]),

    # Blocks.
    ('a note goes into the last block of records', 'power', [
        (LOG, WRITE, 'if note && t.header.index > 0 { ' + rewrite_block_before('t.header.index') + ' } else ' + WRITE),
        (LOG, "    // `safe_blocks` doesn't count it until a flush covers it.\n    s.next_block += 1\n", '')]),
    ('a flush rewrites the block before it', 'power', [(LOG, WRITE, WRITE + '\n        if !note && !t.records.is_empty() && t.header.index > 0 { ' + rewrite_block_before('t.header.index - 1') + ' }')]),
    ("the first records don't say the note before them is safe", 'ordinary', [(OPEN, 'next_block: 1, safe_blocks: 1,', 'next_block: 1, safe_blocks: 0,')]),
    ("counts a note as flushed", 'power', [(LOG, '        if !note {\n', '        if true {\n')]),
    ('writes a note while records are pending', 'ordinary', [(LOG, ' || !s.pending.is_empty() || nothing_new', ' || nothing_new')]),
    ("writes a note without taking its turn", 'threads', [(LOG, '    begin(mut s)\n    let header = next_header(s, .Note)\n', '    let header = next_header(s, .Note)\n')]),
    ('writes a note past the end of the file', 'ordinary', [(LOG, ' || s.next_block >= size_of(s)', '')]),
    ("says none of the file is used", 'ordinary', [(LOG, '(s.next_block + blocks_for(s.pending.len())) * BLOCK }', '0u64 }')]),

    # A full disk, and files that change size.
    ("growing a file isn't flushed", 'errors', [(LOG, GROWN, '        if full { std.sys.Fs.sync(fd, .Stable)? }\n' + GROWN.split('\n', 1)[1])]),
    ("growing a file doesn't flush its size", 'errors', [(LOG, GROWN, GROWN.replace('.Stable', '.Ordered'))]),
    ("getting a file's old size back isn't flushed", 'errors', [(LOG, GROWN, '        if !full { std.sys.Fs.sync(fd, .Stable)? }\n' + GROWN.split('\n', 1)[1])]),
    ("says the disk is full when the log has stopped", 'errors', [(LOG, '&& !is_stopped(log) { fail Error.DiskFull }', '{ fail Error.DiskFull }')]),
    ("opening doesn't flush the size of the root's file", 'errors', [(OPEN, 'std.sys.Fs.sync(files.log1, .Stable)?', 'std.sys.Fs.sync(files.log1, .Ordered)?')]),
    ("opening doesn't flush the size of the other file", 'errors', [(OPEN, 'std.sys.Fs.sync(files.log0, .Stable)?', 'std.sys.Fs.sync(files.log0, .Ordered)?')]),
    ('flushes the Linux way everywhere', 'ordinary', [(LOG, '{ if linux { .Ordered } else { .Stable } }', '{ if linux { .Ordered } else { .Ordered } }')]),
    ('a flush that says the disk is full only refuses the record', 'errors', [
        (LOG, 'let wrote = try write_zeros(fd, size, want)', 'let wrote = try { write_zeros(fd, size, want)?; std.sys.Fs.sync(fd, .Stable)? }')]),
    ('a quota that runs out stops the log', 'errors', [(LOG, '(code == std.os.ENOSPC || code == EDQUOT)', 'code == std.os.ENOSPC')]),
    ("has the wrong number for Linux's quota error", 'errors', [(LOG, '{ 122 } else { 69 }', '{ 69 } else { 122 }')]),
    ('takes any error while growing for a full disk', 'errors', [(LOG, 'e.kind is .Other { code } && (code == std.os.ENOSPC || code == EDQUOT)', 'e.kind is .Other { .. }')]),
    ('tries to grow again on every append', 'errors', [(LOG, 'if bigger >= s.no_room_for { .Refuse { error: .DiskFull } }\n            else if', 'if')]),
    ("doesn't try to grow again after a switch", 'errors', [(LOG, '            s.no_room_for = std.u64.MAX\n', '')]),
    ('a file that failed to grow is used anyway', 'errors', [(LOG, GROWN, GROWN.replace('e => .Some(e)', '_ => .None'))]),
    ('a refused record leaves bytes behind', 'errors', [(LOG, '{ fail Error.DiskFull }', '{ log.state.with { mut s => push_record(mut s.pending, s.last + 1, 0, [1]) }; fail Error.DiskFull }')]),

    # Switching and starting.
    ("uses the old file again when the new root isn't safe", 'ordinary', [(LOG, 'errdefer stop(log, .None)', 'errdefer log.state.with { mut s => s.root = mark.generation; s.switching = false }')]),
    ("grows after a note that nobody flushed", 'errors', [(LOG, 'if has_note { flush(fd)? }', 'if false && has_note { flush(fd)? }')]),
    ("flushes before it grows even if there's no note", 'errors', [(LOG, 'has_note: s.next_block > s.safe_blocks }', 'has_note: true }')]),
    ("a switch doesn't flush the old file", 'power', [(LOG, FLUSH, 'if !t.records.is_empty() && !t.switched { flush(fd)? }')]),
    ("finishes another log's switch", 'ordinary', [(LOG, 'if from != log.id { stop(log, .None) }', 'let _ = from')]),
    ('starts writing before the new root is safe', 'ordinary', [
        (OPEN, '    make_safe(Mark { generation, number: last, opening })?\n\n', ''),
        (OPEN, '    std.sys.Fs.sync(files.log1, .Stable)?\n', '    std.sys.Fs.sync(files.log1, .Stable)?\n    make_safe(Mark { generation, number: last, opening })?\n')]),

    # What opening checks.
    ('always says the newest root is proven', 'ordinary', [(OPEN, '-> bool { o.root_proven }', '-> bool { true }')]),
    ('never says the newest root is proven', 'ordinary', [(OPEN, '-> bool { o.root_proven }', '-> bool { false }')]),
    ("only looks for the newest root in one of the files", 'damage', [(OPEN, 'mark.generation + 1, mark, mut after, mut root_proven)?', 'mark.generation + 1, mark, mut after, mut ignored)?'), (OPEN, '    let after = new_joiner(joiner.last, false)\n', '    let after = new_joiner(joiner.last, false)\n    let ignored = false\n')]),
    ("says that the last record is the last one in the first file", 'ordinary', [(OPEN, 'root_proven, last: after.last,', 'root_proven, last: joiner.last,')]),
    ('makes the first root before the files', 'power', [
        (OPEN, '    make_safe(Mark { generation: 1, number: 0 })?\n', ''),
        (OPEN, '    for name in ["log0", "log1"] {\n', '    make_safe(Mark { generation: 1, number: 0 })?\n    for name in ["log0", "log1"] {\n')]),
    ("doesn't check the magic number", 'damage', [(BLOCK, '    if std.bytes.load_u32_le(block, 4) != MAGIC { return .NotWhole }\n', '')]),
    ("doesn't check a block's place", 'damage', [(OPEN, 'h.index == index && ', '')]),
    ("takes a generation that can't have begun", 'damage', [(OPEN, ' && h.generation <= newest_root + 1', '')]),
    ("takes a newer root than the caller's", 'damage', [(OPEN, ' && h.root <= newest_root', '')]),
    ("takes a root from after the block was written", 'damage', [(OPEN, ' && h.root <= h.generation', '')]),
    ('blocks can differ about what came before', 'damage', [(OPEN, 'if w.before is .Some(b) && b != before { fail Error.Damaged { file: generation % 2, block: index } }', '')]),
    ("doesn't notice records missing between the two generations", 'damage', [(OPEN, '(b.0 != joiner.last || b.1', '(b.1')]),
    ("the first generation can start anywhere", 'damage', [(OPEN, '.Some(b) => b.0 == mark.number, .None', '.Some(_) => true, .None')]),
    ('the second can start partway through a record', 'damage', [(OPEN, ' || b.1 > first.found || !between_records(joiner))', ' || b.1 > first.found)')]),
    ('takes a note partway through a record', 'damage', [(RECORDS, 'records.len == ROOM || between_records(j)', 'records.len == ROOM || records.len == 0 || between_records(j)')]),
    ('takes a batch that stops partway through a record', 'damage', [(RECORDS, 'records.len == ROOM || between_records(j)', 'true')]),
    ("doesn't check the generation when it reads again", 'damage', [(OPEN, 'h.generation == generation && makes_sense(h, o.at, generation % 2, o.mark.generation) && join', 'makes_sense(h, o.at, generation % 2, o.mark.generation) && join')]),
    ("doesn't check that a block makes sense when it reads again", 'damage', [(OPEN, 'h.generation == generation && makes_sense(h, o.at, generation % 2, o.mark.generation) && join', 'h.generation == generation && join')]),
    ('takes the same record number twice', 'damage', [(RECORDS, 'number != j.last + 1', 'number > j.last + 1')]),
    ('takes a block of no kind for records', 'damage', [(BLOCK, 'if kind == 1 { Kind.Records }', 'if kind <= 1 { Kind.Records }')]),
    ('hands over more records after refusing a block', 'damage', [(OPEN, '        if o.refused is .Some(e) { fail e }\n        if o.joiner.ready.pop_front() is .Some(r) { return .Some(r) }\n', '        if o.joiner.ready.pop_front() is .Some(r) { return .Some(r) }\n        if o.refused is .Some(e) { fail e }\n')]),
]

# These leave a caller waiting for ever, so a test that never ends is what noticing them looks like.
WAITS = {"the next leader isn't woken", 'nobody leads after the first turn', 'a stop wakes only some of the callers', "a leader who doesn't need the turn says nothing", "a leader who's refused says nothing"}


def copy_workspace(root, to):
    for name in ('workspace.blood', 'package.lock'):
        shutil.copy(os.path.join(root, name), to)
    shutil.copytree(os.path.join(root, 'hemolith'), os.path.join(to, 'hemolith'), ignore=shutil.ignore_patterns('.blood'))


def try_one(root, parent, patches, groups):
    """Runs these groups with these patches. Gives back the tests that failed, the ones that hung, and what went wrong if it couldn't."""
    copy = tempfile.mkdtemp(prefix='mistake-', dir=parent)
    try:
        copy_workspace(root, copy)
        for file, old, new in patches:
            path = os.path.join(copy, file)
            code = open(path).read()
            if code.count(old) != 1:
                return [], [], f'the patch no longer fits {file}: {old[:60]!r} is there {code.count(old)} times'
            open(path, 'w').write(code.replace(old, new))
        failed, hung = [], []
        for group in groups:
            # Each group stops at the first test that fails. One is enough, and a mistake can leave every one of them waiting for ever.
            run = subprocess.run(['blood', 'test', 'hemolith/log', '--release', '--timeout', str(TIMEOUT), '-x', '-k', group + ':'],
                                 cwd=copy, capture_output=True, text=True, env={**os.environ, 'BLOOD_JOBS': str(JOBS), 'NO_COLOR': '1', 'BLOOD_NO_VERDICT_CACHE': '1'})
            text = run.stdout + run.stderr
            total = re.search(r'executed=(\d+) passed=(\d+) failed=(\d+) skipped=\d+ refused=(\d+)', text)
            if not total or int(total[4]) or not int(total[1]):
                return [], [], "it doesn't compile:\n" + text[-1500:]
            found = re.findall(r'^hemolith\.log\.(.+?) \(depth[^\n]*\n  (?!pass)(\w+)', text, re.M)
            if len(found) != int(total[3]):
                return [], [], f'{total[3]} tests failed, and this script only found the names of {len(found)}:\n' + text[-1500:]
            for test, how in found:
                (hung if how == 'timeout' else failed).append(test)
        return failed, hung, ''
    finally:
        shutil.rmtree(copy)


def in_group(tests, group):
    return [t for t in tests if t.startswith(group + ':')]


def main():
    everything = '--all' in sys.argv
    parent, *rest = [x for x in sys.argv[1:] if x != '--all']
    text = rest[0] if rest else ''
    # One copy at the start, so that every mistake goes into the same code even if somebody edits it meanwhile.
    root = tempfile.mkdtemp(prefix='code-', dir=parent)
    copy_workspace(os.getcwd(), root)
    start = time.time()
    chosen = [('nothing', '', [])] + [m for m in MISTAKES if text in m[0]]
    bad = 0
    with concurrent.futures.ThreadPoolExecutor(SIDE_BY_SIDE) as pool:
        jobs = [(name, own, pool.submit(try_one, root, parent, patches, GROUPS if everything or not own else [own])) for name, own, patches in chosen]
        columns = [g.capitalize() for g in GROUPS] if everything else ['Has to be noticed by', 'Noticed', 'First test that did']
        print('| Planted mistake | ' + ' | '.join(columns) + ' |\n|' + ' --- |' * (len(columns) + 1), flush=True)
        for name, own, job in jobs:
            failed, hung, wrong = job.result()
            if wrong:
                print(f'BAD: {name}: {wrong}', flush=True)
                bad += 1
                continue
            marks = {g: 'Yes' if in_group(failed, g) else 'Hung' if in_group(hung, g) else '' for g in GROUPS}
            if everything:
                print(f'| {name} | ' + ' | '.join(marks.values()) + ' |', flush=True)
            else:
                first = (in_group(failed, own) + in_group(hung, own) + [''])[0] if own else ''
                print(f'| {name} | {own} | {marks[own] if own else ""} | {first} |', flush=True)
            # With nothing planted, every test has to pass.
            fine = not failed and not hung if not own else marks[own] == 'Yes' or (marks[own] == 'Hung' and name in WAITS)
            if not fine:
                print(f'BAD: {name}: failed {failed}, hung {hung}', flush=True)
                bad += 1
    shutil.rmtree(root)
    print(f'{len(chosen) - 1} mistakes, {bad} bad, {time.time() - start:.0f} s')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
