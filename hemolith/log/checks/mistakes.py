"""Plants one mistake at a time in a copy of the log, and shows which tests notice.

Run from the workspace root: python3 hemolith/log/checks/mistakes.py FOLDER [TEXT]   (FOLDER is for the copies, TEXT picks mistakes by name)

It fails if a mistake goes unnoticed, if a patch no longer fits the code, or if a patched copy doesn't compile. A test that never
ends counts as noticing, after TIMEOUT seconds. The models have their own planted mistakes, because they only share the design.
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
FLUSH = 'if !t.records.is_empty() { flush(fd, t.resized)? }'
WRITE = 'if note || !t.records.is_empty() { put(fd, t.header.index * BLOCK, build_blocks(t.header, t.records.view_of()).view_of())? }'


def rewrite_block_before(safe_blocks):
    """Changes what the block before this turn's says is safe, and its last few bytes if they're spare, and writes it again."""
    return ('let old = std.bytes.Bytes.new(); let _ = std.sys.Fs.read_at(fd, (t.header.index - 1) * BLOCK, BLOCK, mut old)?; '
            f'old.put_u64_le(32, {safe_blocks}); if std.bytes.load_u32_le(old.view_of(), 12).to_u64() < ROOM - 4 {{ old.put_u32_le(BLOCK - 4, 77) }}; let sum = std.hash.crc32(old.view_range(4, BLOCK)); old.put_u32_le(0, sum); '
            'put(fd, (t.header.index - 1) * BLOCK, old.view_of())?')


# What it does wrong, then (file, code, code to put there instead) for each place. The numbers are from the trial before this.
MISTAKES = [
    ('1. says "saved" without a flush', [(LOG, FLUSH, '')]),
    ("3. doesn't check that a block is whole", [(BLOCK, '    if std.bytes.load_u32_le(block, 0) != std.hash.crc32(block[4..BLOCK]) { return .NotWhole }\n', '')]),
    ("4. ignores a block's generation", [
        (OPEN, 'if h.generation != generation { w.ended = true; continue }', ''),
        (OPEN, 'h.generation == generation && makes_sense', 'makes_sense')]),
    ('5. after a crash, starts the same generation again', [(OPEN, 'let generation = old.generation + 2', 'let generation = old.generation')]),
    ('7. keeps every generation in one file', [
        (LOG, '{ if generation % 2 == 0 { f.log0 } else { f.log1 } }', '{ if generation > 0 { f.log0 } else { f.log1 } }'),
        (OPEN, 'h.index == index && h.generation % 2 == file &&', 'h.index == index &&')]),
    ('11. saves a record as two halves', [
        (LOG, '{ add(log, time, bytes, log.options.kept_back)? }', '{ if bytes.len > 1 { let _ = add(log, time, bytes[0..bytes.len / 2], log.options.kept_back)? }; add(log, time, bytes[bytes.len / 2..bytes.len], log.options.kept_back)? }')]),
    ('11. hands over a record that was cut short', [
        (OPEN, 'else { o.done = true }', 'else { o.done = true; if o.joiner.left > 0 { o.joiner.last += 1; return .Some(Record { number: o.joiner.last, time: o.joiner.time, bytes: std.bytes.Bytes.into_vec(std.mem.take(mut o.joiner.bytes)) }) } }')]),
    ('12. tries a failed flush again', [(LOG, FLUSH, 'if !t.records.is_empty() { if !(try { flush(fd, t.resized)?; true } catch { _ => false }) { flush(fd, t.resized)? } }')]),
    ('15. takes damage in the middle for the end', [
        (OPEN, 'if !fits || first.safe_blocks > first.found || (cut && first.safe_blocks > joiner.began_in) {', 'if !fits {'),
        (OPEN, '(b.0 != last || b.1 > first.found || cut)', '(b.0 != last)'),
        (OPEN, 'if second.safe_blocks > second.found || (!between_records(after) && second.safe_blocks > after.began_in) { fail damaged_at(second) }', '')]),
    ('16. says a note is safe before a flush covers it', [(LOG, 'index: s.next_block, safe_blocks: s.safe_blocks,', 'index: s.next_block, safe_blocks: s.next_block,')]),
    ("16. a note doesn't wait for the running flush", [
        (LOG, 'if s.busy || !s.pending.is_empty() || nothing_new ||', 'if'),
        (LOG, 'index: s.next_block, safe_blocks: s.safe_blocks,', 'index: s.next_block, safe_blocks: if kind == .Note { s.next_block } else { s.safe_blocks },')]),
    ("17. names a root that isn't safe yet", [(LOG, 'base: s.base, root: s.root }', 'base: s.base, root: s.generation }')]),
    ('a waiter is told by the flush before its own', [(LOG, 's.safe = t.last', 's.safe = s.last')]),
    ("doesn't check for a stop after a flush", [
        (LOG, 'if !s.stopped && !note {', 'if !note {'),
        (LOG, 'let step = log.state.with { mut s => if s.stopped {', 'let step = log.state.with { mut s => if s.stopped && s.safe < s.last {')]),
    ('counts a failed flush as saved', [(LOG, 'if failed.is_some() { stop(log, failed) }\n    log.state.with { mut s =>\n        // Something', 'log.state.with { mut s =>\n        // Something')]),
    ('a note goes into the last block of records', [
        (LOG, WRITE, 'if note && t.header.index > 0 { ' + rewrite_block_before('t.header.index') + ' } else ' + WRITE),
        (LOG, "            // `safe_blocks` doesn't count it until a flush covers it.\n            s.next_block += 1\n", ''),
        (OPEN, 'h.safe_blocks <= index\n', 'h.safe_blocks <= index + 1\n')]),
    ('a flush rewrites the block before it', [(LOG, WRITE, WRITE + '\n        if !note && !t.records.is_empty() && t.header.index > 0 { ' + rewrite_block_before('t.header.index - 1') + ' }')]),
    ("the next leader isn't woken", [(LOG, 'open_gate(log.state.with { mut s => s.busy = false; s.now.share() })', 'std.sync.Shared.release(log.state.with { mut s => s.busy = false; s.now.share() })')]),
    ('nobody leads after the first turn', [(LOG, '    s.busy = true\n    s.led = false\n', '    s.busy = true\n')]),
    ('a stop wakes only some of the callers', [(LOG, '    open_gate(move now)\n    open_gate(move next)\n', '    open_gate(move now)\n    std.sync.Shared.release(move next)\n')]),
    ("growing a file isn't flushed", [(LOG, '        at += count\n    }\n    std.sys.Fs.sync(fd, .Stable)?\n', '        at += count\n    }\n')]),
    ('a file that failed to grow is used anyway', [(LOG, 'fill(fd, size, want)?\n        Option<std.sys.IoError>.None\n    } catch { e => .Some(e) }', 'fill(fd, size, want)?\n        Option<std.sys.IoError>.None\n    } catch { _ => .None }')]),
    ("uses the old file again when the new root isn't safe", [(LOG, 'errdefer stop(log, .None)', 'errdefer log.state.with { mut s => s.root = mark.generation; s.switching = false }')]),
    ('a refused record leaves bytes behind', [(LOG, '{ fail Error.DiskFull }', '{ log.state.with { mut s => push_record(mut s.pending, s.last + 1, 0, [1]) }; fail Error.DiskFull }')]),
    ("a switch doesn't flush the old file", [(LOG, FLUSH, 'if !t.records.is_empty() && !t.switched { flush(fd, t.resized)? }')]),
    ('starts writing before the new root is safe', [
        (OPEN, '    make_safe(Mark { generation, number: last })?\n\n', ''),
        (OPEN, '    flush(fd, true)?\n', '    flush(fd, true)?\n    make_safe(Mark { generation, number: last })?\n')]),
]


def try_one(root, parent, patches):
    """Runs the tests with these patches. Gives back the tests that noticed, or what went wrong."""
    copy = tempfile.mkdtemp(prefix='mistake-', dir=parent)
    try:
        for name in ('workspace.blood', 'package.lock'):
            shutil.copy(os.path.join(root, name), copy)
        shutil.copytree(os.path.join(root, 'hemolith'), os.path.join(copy, 'hemolith'), ignore=shutil.ignore_patterns('.blood'))
        for file, old, new in patches:
            path = os.path.join(copy, file)
            code = open(path).read()
            if code.count(old) != 1:
                return None, f'the patch no longer fits {file}: {old[:60]!r} is there {code.count(old)} times'
            open(path, 'w').write(code.replace(old, new))
        failed = []
        # The threads tests stop at the first that fails, because there a mistake can leave every one of them waiting for ever.
        for groups, more in ((GROUPS[:-1], []), (GROUPS[-1:], ['-x'])):
            picks = [x for g in groups for x in ('-k', g + ':')]
            run = subprocess.run(['blood', 'test', 'hemolith/log', '--release', '--timeout', str(TIMEOUT), *more, *picks],
                                 cwd=copy, capture_output=True, text=True, env={**os.environ, 'BLOOD_JOBS': str(JOBS), 'NO_COLOR': '1'})
            text = run.stdout + run.stderr
            total = re.search(r'executed=(\d+) passed=(\d+) failed=(\d+) skipped=\d+ refused=(\d+)', text)
            if not total or int(total[4]) or not int(total[1]):
                return None, "it doesn't compile:\n" + text[-1500:]
            names = re.findall(r'^hemolith\.log\.(.+?) \(depth[^\n]*\n  (?!pass)', text, re.M)
            if len(names) != int(total[3]):
                return None, f'{total[3]} tests failed, and this script only found the names of {len(names)}:\n' + text[-1500:]
            failed += names
        return failed, ''
    finally:
        shutil.rmtree(copy)


def main():
    parent, text = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ''
    root = os.getcwd()
    start = time.time()
    chosen = [('nothing', [])] + [m for m in MISTAKES if text in m[0]]
    bad = 0
    with concurrent.futures.ThreadPoolExecutor(SIDE_BY_SIDE) as pool:
        jobs = [(name, pool.submit(try_one, root, parent, patches)) for name, patches in chosen]
        print('| Planted mistake | ' + ' | '.join(g.capitalize() for g in GROUPS) + ' |\n|' + ' --- |' * (len(GROUPS) + 1), flush=True)
        for name, job in jobs:
            noticed, wrong = job.result()
            if wrong:
                print(f'BAD: {name}: {wrong}', flush=True)
                bad += 1
                continue
            marks = ['Yes' if any(t.startswith(g + ':') for t in noticed) else '' for g in GROUPS]
            print(f'| {name} | ' + ' | '.join(marks) + ' |', flush=True)
            # With nothing planted, every test has to pass.
            if bool(noticed) != (name != 'nothing'):
                print(f'BAD: {name}: {noticed or "nobody noticed"}', flush=True)
                bad += 1
    print(f'{len(chosen) - 1} mistakes, {bad} bad, {time.time() - start:.0f} s')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
