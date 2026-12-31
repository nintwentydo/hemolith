"""Kills a real program that's using the store, at random moments, then checks its files with a reader that isn't written in Blood.

Build the program first, from the workspace root:
    blood build hemolith.store_check.main --release -o ./store_check
Run: python3 hemolith/store/checks/kill.py ./store_check KILLS FOLDER...   (100 kills or more, and one empty folder on each disk to test)

After each kill it works out what the database holds from the bytes of the data file and the log, and compares that with everything
the program had told anyone, with what that many writes should have made, and with what the store itself shows afterwards. It also
checks that the data file's own list of pages in use is exactly the pages its trees use.

Before all that, it checks that the program reads the root slots straight from the disk.

A kill only stops the program. Linux still holds anything that wasn't flushed, so this doesn't test a power cut.
"""
import concurrent.futures
import importlib.util
import os
import random
import resource
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import zlib

PAGE = 8192
# The start of the file has this many places, one for the header and one for each root slot.
PLACES = 8
# How much higher the numbers of the roots are after each opening.
OPENING = 2 ** 32
KEEPS, TURNS = 300, 16
# Trees with a number from here on have been dropped, and what's left of them goes a part at a time.
DROPPED = 2 ** 63
NO_TIME = -2 ** 63
CALLERS = 6
SIDE_BY_SIDE = 4
FEWEST = 100

# The log has a reader of its own, which isn't written in Blood either.
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location('log_kill', os.path.join(os.path.dirname(os.path.abspath(__file__)), '../../log/checks/kill.py'))
log_kill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(log_kill)


def stir(n):
    x = (n % 2147483647 * 48271 + 11) % 2147483647
    return (x * 48271 + 11) % 2147483647


def some_row(n):
    size = (12, 100, 300, 900, 3000, 9000, 30_000, 500)[stir(n) % 8]
    unit = bytes((n * 31 + i * (n % 7 + 1)) % 256 for i in range(251))
    return (struct.pack('<Q', n) + unit * (size // 251 + 1))[:size]


def key(n):
    return struct.pack('>Q', n)


def expected(count, there):
    """Everything that should be there after this many writes. Tree 4 is a copy of tree 1 from when the last load was, and tree 3 says when
    that was."""
    if count == 0:
        return {}
    recent = range(max(1, count - KEEPS + 1), count + 1)
    trees = {1: {key(n): some_row(n) for n in recent}, 2: {key(n % TURNS): some_row(n) for n in recent if n > count - TURNS}, 3: {b'n': struct.pack('<Q', count)}}
    if (3, b'c') in there:
        copied = struct.unpack('<Q', there[3, b'c'])[0]
        assert copied < count, 'the last load is newer than everything else'
        trees[3][b'c'] = struct.pack('<Q', copied)
        trees[4] = {key(n): some_row(n) for n in range(max(1, copied - KEEPS + 1), copied + 1)}
    return {(tree, k): v for tree, entries in trees.items() for k, v in entries.items()}


class DataFile:
    def __init__(self, path):
        self.raw = open(path, 'rb').read()
        self.used = set()
        assert self.raw[:8] == b'Hemolith' and self.raw[8:16] == struct.pack('<II', 3, PAGE), 'the file starts wrong'
        assert struct.unpack_from('<I', self.raw, 40)[0] == zlib.crc32(self.raw[:40]), 'the header is damaged'
        self.id = self.raw[16:32]
        self.slots, self.gap = struct.unpack_from('<II', self.raw, 32)
        assert self.slots < PLACES

    def page(self, ref):
        """A page that something points to. Each one can only be used once."""
        number, crc = ref & 0xFFFFFFFF, ref >> 32
        assert number >= PLACES * self.gap and number not in self.used, f'page {number} is used twice, or is not for trees'
        self.used.add(number)
        b = self.raw[number * PAGE:(number + 1) * PAGE]
        assert len(b) == PAGE and zlib.crc32(b) == crc, f'page {number} is damaged'
        return b

    def newest_root(self):
        best = None
        for slot in range(self.slots):
            at = (slot + 1) * self.gap * PAGE
            b = self.raw[at:at + PAGE]
            if len(b) < PAGE or struct.unpack_from('<I', b, PAGE - 4)[0] != zlib.crc32(b[:PAGE - 4]):
                continue
            magic, place, generation, number, pages = struct.unpack_from('<IIQQQ', b)
            assert magic == 0x31526D48 and place == slot, 'a root is in the wrong slot'
            size = struct.unpack_from('<H', b, 66)[0]
            version, log_generation, log_number, opening, log0, log1, reached = struct.unpack('<IQQQQQQ', b[68:68 + size])
            root = dict(generation=generation, number=number, pages=pages, names=b[32:49], map=b[49:66], log=(log_generation, log_number), opening=opening, sizes=(log0, log1), reached=reached)
            assert version == 3
            # Two copies of the same root say the same.
            assert best is None or generation != best['generation'] or root == best, 'two copies of a root are different'
            if best is None or generation > best['generation']:
                best = root
        assert best, 'there is no root'
        return best

    def tree(self, root):
        """Every entry of a tree, in order."""
        ref, entries, level = struct.unpack('<QQB', root)
        found = list(self.under(ref, level)) if entries else []
        assert len(found) == entries, 'a tree has the wrong number of entries'
        assert all(a[0] < b[0] for a, b in zip(found, found[1:])), 'a tree is out of order'
        return found

    def under(self, ref, level):
        b = self.page(ref)
        magic, its_level, layout, count, _born, prefix, x, y, z = struct.unpack_from('<IBBHQHHHH', b)
        assert magic == 0x31546D48 and its_level == level and count > 0, 'a page is the wrong kind'
        shared = b[24:24 + prefix]
        start = 24 + (prefix + 7) // 8 * 8
        for i in range(count):
            long = False
            if layout == 0:
                rest = b[start + i * x:start + (i + 1) * x]
                value = b[z + i * y:z + (i + 1) * y]
            else:
                at, length = struct.unpack_from('<HH', b, start + i * 8)
                size = struct.unpack_from('<H', b, at)[0]
                long, size = size >= 0x8000, size & 0x7FFF
                rest = b[at + 2:at + 2 + length]
                value = b[at + 2 + length:at + 2 + length + size]
            if level:
                below = list(self.under(struct.unpack('<Q', value)[0], level - 1))
                assert below[0][0] >= shared + rest, 'a branch has the wrong key'
                yield from below
            else:
                yield shared + rest, self.long(value) if long else value

    def long(self, value):
        size, ref, born = struct.unpack('<IQQ', value)
        each = PAGE - 16
        refs = [ref]
        if size > each:
            b = self.page(ref)
            n = (size + each - 1) // each
            assert struct.unpack_from('<IIQ', b) == (0x314C6D48, n, born), 'a list of pages is wrong'
            refs = struct.unpack_from(f'<{n}Q', b, 16)
        parts = []
        for r in refs:
            b, n = self.page(r), min(size, each)
            assert struct.unpack_from('<IIQ', b) == (0x31566D48, n, born), 'part of a long value is wrong'
            parts.append(b[16:16 + n])
            size -= n
        return b''.join(parts)


def read_database(folder):
    """What the newest root leads to, the root itself, the records after it, and how many entries are left of dropped trees."""
    data = DataFile(folder + '/data')
    root = data.newest_root()
    there, left = {}, 0
    for name, tree in data.tree(root['names']):
        number = struct.unpack('>Q', name)[0]
        for k, v in data.tree(tree):
            if number < DROPPED:
                there[number, k] = v
            else:
                left += 1
    # The list of pages in use doesn't have its own pages in it.
    named = set(data.used)
    listed = set()
    for name, bits in data.tree(root['map']):
        n = int.from_bytes(bits, 'little')
        first = struct.unpack('>Q', name)[0] * len(bits) * 8
        listed.update(first + i for i in range(len(bits) * 8) if n >> i & 1)
    assert listed == named, 'the list of pages in use is wrong'
    assert max(data.used | {0}) < root['pages'] <= len(data.raw) // PAGE, 'the root has the wrong length'

    for i in (0, 1):
        assert os.path.getsize(f'{folder}/log{i}') >= root['sizes'][i], 'a log file is shorter than the root says'
    generation, number = root['log']
    records, blocks = [], 0
    for g in (generation, generation + 1):
        raw, more, befores = log_kill.read_generation(folder, data.id, g, number, generation, root['opening'])
        assert g == generation or all(before <= blocks for before in befores), 'blocks are missing from the generation before'
        blocks += more
        at = 0
        while at + log_kill.RECORD.size <= len(raw):
            size, n, when = log_kill.RECORD.unpack_from(raw, at)
            end = at + log_kill.RECORD.size + size
            if end > len(raw):
                break
            number += 1
            assert n == number, 'a log record has the wrong number'
            if when != NO_TIME:
                records.append(raw[at + log_kill.RECORD.size:end])
            at = end
    # The root only names a record once it's safe. A program that opens this after a real power cut would refuse it otherwise.
    assert number >= root['reached'] >= root['log'][1], f'the root names record {root["reached"]}, and the log ends at {number}'
    return there, root, records, left


def shown(raw):
    there, at = {}, 0
    while at < len(raw):
        tree, size = struct.unpack_from('<QI', raw, at)
        k = raw[at + 12:at + 12 + size]
        at += 12 + size
        size = struct.unpack_from('<I', raw, at)[0]
        there[tree, k] = raw[at + 4:at + 4 + size]
        at += 4 + size
    return there


def count_of(there):
    return struct.unpack('<Q', there[3, b'n'])[0] if there else 0


def wait_until_open(said, p):
    """The first thing it says is that it has opened. If it takes a minute, something's wrong, and this gives up."""
    for _ in range(30_000):
        if os.path.getsize(said) or p.poll() is not None:
            return
        time.sleep(0.002)
    raise AssertionError('it was still opening after a minute')


def kill_again_and_again(program, parent, seed, kills):
    folder = tempfile.mkdtemp(prefix=f'kill-{seed}-', dir=parent)
    db = folder + '/db'
    rnd = random.Random(seed)
    subprocess.run([program, 'cramped', db], check=True)
    counts = dict(kills=0, writes=0, roots=0, replayed=0, unheard=0, before_open=0, dropping=0)
    last, generation, copied, loads = 0, 1, 0, set()
    for run in range(1, kills + 1):
        with open(folder + '/said', 'wb') as out, open(folder + '/errors', 'wb') as errors:
            p = subprocess.Popen([program, 'run', db, f'callers={CALLERS}'], stdout=out, stderr=errors)
            # Some die while they're still opening. The rest get their time once it has opened, or a busy computer would never let them
            # get as far as a load.
            if run % 5 == 0:
                time.sleep(rnd.uniform(0, 0.02))
            elif run % 5 == 1:
                time.sleep(rnd.uniform(0.02, 0.25))
            else:
                wait_until_open(folder + '/said', p)
                # A load takes a while on a busy disk, so some get longer.
                time.sleep(rnd.uniform(0, 1.5 if run % 5 == 2 else 0.25))
            early = p.poll()
            p.send_signal(signal.SIGKILL)
            p.wait()
        assert early is None, f'the program stopped by itself: {early} {open(folder + "/errors").read()}'
        assert not os.path.getsize(folder + '/errors'), open(folder + '/errors').read()
        lines = [x.split() for x in open(folder + '/said').read().split('\n')[:-1]]
        told = max([int(n) for _, n in lines] + [last])
        opened = [int(n) for what, n in lines if what == 'open']
        assert not opened or opened == [last], f'it opened with {opened} writes, and there were {last}'

        there, root, records, left = read_database(db)
        count = count_of(there)
        assert there == expected(count, there), 'the data file holds the wrong things'
        assert root['generation'] >= generation, 'the newest root is older than the one before the kill'
        assert not opened or root['generation'] >= generation + OPENING, "the numbers of a new opening don't start higher"
        newest_load = struct.unpack('<Q', there.get((3, b'c'), bytes(8)))[0]
        assert newest_load >= copied, 'the last load has gone, and an older one is back'
        for record in records:
            count += 1
            assert record == struct.pack('<Q', count) + some_row(count), f'the record of write {count} is wrong'
        assert count >= told, f'somebody was told about write {told}, and the files only have {count}'
        if run % 3 == 0 or run == kills:
            # Opening it moves everything into the data file, so this reader goes first.
            again = subprocess.run([program, 'show', db], capture_output=True)
            assert again.returncode == 0, f"it wouldn't open: {again.stderr.decode()}"
            now = shown(again.stdout)
            assert now == expected(count, now), 'the store shows the wrong things'
            loads.add(now.get((3, b'c')))

        counts['kills'] += 1
        counts['writes'] += count - last
        counts['roots'] += (root['generation'] - generation) % OPENING
        counts['replayed'] += len(records)
        counts['unheard'] += count > told
        counts['before_open'] += not opened
        counts['dropping'] += left > 0
        last, generation, copied = count, root['generation'], newest_load
    shutil.rmtree(folder)
    counts['loads'] = len(loads)
    return counts


def read_from_disk(program, folder):
    """How much the disk has to read when a database opens that Linux has in memory. That's only what the program reads straight from the disk."""
    db = f'{folder}/in_memory'
    subprocess.run([program, 'cramped', db], check=True, capture_output=True)
    for name in os.listdir(db):
        with open(f'{db}/{name}', 'rb') as f:
            f.read()
    before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_inblock
    subprocess.run([program, 'show', db], check=True, capture_output=True)
    read = (resource.getrusage(resource.RUSAGE_CHILDREN).ru_inblock - before) * 512
    shutil.rmtree(db)
    return read


def main():
    program, kills, folders = os.path.abspath(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]
    if kills < FEWEST:
        sys.exit(f"{kills} kills could all miss the moments that matter, such as one while a dropped tree is still going. Ask for {FEWEST} or more.")
    bad = False
    for folder in folders:
        assert os.listdir(folder) == [], f'{folder} has to be empty'
        # The store's tests bring their own way to read, so they can't tell what a program gets.
        kind = subprocess.run(['stat', '--file-system', '--format=%T', folder], check=True, capture_output=True, text=True).stdout.strip()
        if kind in ('ext2/ext3', 'xfs') and (read := read_from_disk(program, folder)) < 5 * PAGE:
            bad = True
            print(f"BAD: it opened a database and only read {read} bytes straight from the disk, so it didn't read all five root slots there.")
    with concurrent.futures.ProcessPoolExecutor(SIDE_BY_SIDE * len(folders)) as pool:
        jobs = {f: [pool.submit(kill_again_and_again, program, f, seed, kills // SIDE_BY_SIDE) for seed in range(SIDE_BY_SIDE)] for f in folders}
        for i, folder in enumerate(folders):
            total = {}
            for job in jobs[folder]:
                try:
                    for k, v in job.result().items():
                        total[k] = total.get(k, 0) + v
                except Exception as e:
                    bad = True
                    print(f'BAD on disk {i + 1}: {type(e).__name__}: {e}. Its files are still there.')
            # Otherwise it hardly looked at one. On a busy disk, one part of this may only get as far as a few.
            if total.get('kills', 0) >= FEWEST and total['loads'] <= 2 * SIDE_BY_SIDE:
                bad = True
                print(f'BAD on disk {i + 1}: there were hardly any loads.')
            if total.get('kills', 0) >= FEWEST and not total['dropping']:
                bad = True
                print(f'BAD on disk {i + 1}: no kill came while a dropped tree was still going.')
            print(f'disk {i + 1}: {total.get("kills", 0)} kills, {total.get("before_open", 0)} of them while opening, {total.get("writes", 0)} writes, '
                  f'{total.get("roots", 0)} new roots, {total.get("loads", 0)} different loads seen, {total.get("replayed", 0)} records after the newest root, {total.get("dropping", 0)} roots with a dropped tree that was still going, and {total.get("unheard", 0)} times a write had landed that nobody had heard about')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
