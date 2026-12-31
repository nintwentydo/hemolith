"""Kills a real program that's using the log, at random moments, then checks its files with a reader that shares no code with it.

Build the program first, from the workspace root:
    blood build hemolith.log_check.main --release -o ./log_check
Run: python3 hemolith/log/checks/kill.py ./log_check KILLS FOLDER...   (one empty folder on each disk to test)

After each kill it works out every record from the bytes on the disk, and compares them with what the program had said was saved,
with what each record should hold, and with what the log itself hands back.

A kill only stops the program. Linux still holds anything that wasn't flushed, so this doesn't test a power cut.
"""
import concurrent.futures
import os
import random
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import zlib

BLOCK, HEADER = 4096, 88
# The checksum, then the magic number, version, kind and bytes used, then generation, index, safe blocks, the blocks in the
# generation before, base, root, the ID of the database and the number of the opening.
HEAD = struct.Struct('<IIHHI6Q16sQ')
# The one in log_check/main.blood.
DATABASE = bytes(range(1, 17))
RECORD = struct.Struct('<IQq')
SAVERS = 6
SIDE_BY_SIDE = 4


def stir(n):
    x = (n % 2147483647 * 48271 + 11) % 2147483647
    return (x * 48271 + 11) % 2147483647


def made_up(run, number):
    """The record that this run of the program should have given this number."""
    pick = stir(run * 1000003 + number)
    if pick % 400 == 0:
        size = 1_000_000 + stir(pick) % 3_000_000
    else:
        size = {0: 1, 1: BLOCK - HEADER - 20, 2: BLOCK - HEADER - 19, 3: 1 + pick % 60_000}.get(pick % 16, 1 + pick % 600)
    unit = bytes((pick + i * (pick // 256 % 256) + i * i) % 256 for i in range(251))
    return stir(pick + 1) - 1_000_000_000, (unit * (size // 251 + 1))[:size]


def read_root(folder):
    raw = open(folder + '/root', 'rb').read()
    best = None
    for at in (0, BLOCK):
        piece = raw[at:at + 40]
        if len(piece) == 40 and struct.unpack_from('<I', piece)[0] == zlib.crc32(piece[4:]):
            root = struct.unpack('<QQQQI', piece[4:])
            best = max(best or root, root)
    return best


def read_generation(folder, database, generation, base, newest_root, opening):
    """The bytes of every record in one generation, up to the first block that isn't part of it, and how many blocks there are.

    `base` is the number of the last record before it. Every whole block has to be from this database, whichever generation it's from. From the
    newest root's generation on, it also has to be from the opening that saved that root."""
    raw = open(f'{folder}/log{generation % 2}', 'rb').read()
    joined, blocks, safe, befores = bytearray(), 0, 0, set()
    for at in range(0, len(raw), BLOCK):
        block = raw[at:at + BLOCK]
        if len(block) < BLOCK:
            break
        crc, magic, version, kind, used, gen, index, safe_blocks, before, base_here, root, its, its_opening = HEAD.unpack_from(block)
        if crc != zlib.crc32(block[4:]):
            break
        assert (magic, version, index, its) == (0x474C4D48, 2, at // BLOCK, database), 'a block has the wrong header'
        assert gen < newest_root or its_opening == opening, 'a block goes with another copy of this database'
        if gen != generation:
            break
        assert (kind == 1 and 0 < used <= BLOCK - HEADER) or (kind == 2 and used == 0), 'a block is an unknown kind'
        assert base_here == base, 'a block has the wrong record before its generation'
        assert root <= min(generation, newest_root), 'a block names a root that was never safe'
        assert safe <= safe_blocks <= index, 'a block has the wrong count of safe blocks'
        safe = safe_blocks
        befores.add(before)
        joined += block[HEADER:HEADER + used]
        blocks += 1
    assert len(befores) <= 1, 'two blocks disagree about the generation before'
    return bytes(joined), blocks, befores


def read_records(folder):
    """The root, and every whole record after it."""
    root = read_root(folder)
    _, generation, number, opening, _ = root
    records, blocks = [], 0
    for g in (generation, generation + 1):
        raw, more, befores = read_generation(folder, DATABASE, g, number, generation, opening)
        # The second one began when this many blocks of the first were flushed.
        assert g == generation or all(before <= blocks for before in befores), 'blocks are missing from the generation before'
        blocks += more
        at = 0
        while at + RECORD.size <= len(raw):
            size, n, when = RECORD.unpack_from(raw, at)
            end = at + RECORD.size + size
            if end > len(raw):
                break
            number += 1
            assert n == number, 'a record has the wrong number'
            records.append((n, when, raw[at + RECORD.size:end]))
            at = end
    return root, records, blocks


def shown(raw):
    """What the log handed back, from the program's output."""
    records, at = [], 0
    while at < len(raw):
        n, when, size = struct.unpack_from('<QqI', raw, at)
        records.append((n, when, raw[at + 20:at + 20 + size]))
        at += 20 + size
    return records


def kill_again_and_again(program, parent, seed, kills):
    folder = tempfile.mkdtemp(prefix=f'kill-{seed}-', dir=parent)
    rnd = random.Random(seed)
    subprocess.run([program, 'create', folder], check=True)
    counts = dict(kills=0, records=0, bytes=0, switches=0, unheard=0, big=0, before_open=0)
    last, digests = 0, [0]
    generation = 1
    for run in range(1, kills + 1):
        with open(folder + '/said', 'wb') as out, open(folder + '/errors', 'wb') as errors:
            p = subprocess.Popen([program, 'run', folder, str(run), str(SAVERS)], stdout=out, stderr=errors)
            # Some of them die while they're still opening.
            time.sleep(rnd.uniform(0, 0.02) if run % 5 == 0 else rnd.uniform(0.02, 0.25))
            early = p.poll()
            p.send_signal(signal.SIGKILL)
            p.wait()
        assert early is None, f'the program stopped by itself: {early} {open(folder + "/errors").read()}'
        assert not os.path.getsize(folder + '/errors'), open(folder + '/errors').read()
        lines = open(folder + '/said').read().split('\n')[:-1]
        said = [int(x.split()[1]) for x in lines if x.startswith('saved ')]
        opened = [int(x.split()[1]) for x in lines if x.startswith('open ')]
        assert not opened or opened == [last], f'it opened at {opened}, and {last} was the last record there was'

        root, records, _ = read_records(folder)
        newest = records[-1][0] if records else root[2]
        assert newest >= max(said + [last]), f'{max(said + [last])} was saved, and the newest on the disk is {newest}'
        # Everything this run wrote, whether a root covers it by now or not.
        for n in range(last + 1, newest + 1):
            when, body = made_up(run, n)
            digests.append(zlib.crc32(struct.pack('<IQq', digests[-1], n, when) + body))
            counts['bytes'] += len(body)
            counts['big'] += len(body) > 900_000
        assert root[4] == digests[root[2]], 'the root covers the wrong records'
        for n, when, body in records:
            digest = zlib.crc32(struct.pack('<IQq', digests[n - 1], n, when) + body)
            assert digest == digests[n], f'record {n} is wrong'
        again = subprocess.run([program, 'show', folder], capture_output=True)
        assert again.returncode == 0, f'the log would not open: {again.stderr.decode()}'
        assert shown(again.stdout) == records, 'the log and this reader disagree'

        counts['kills'] += 1
        counts['records'] += newest - last
        counts['switches'] += root[1] - generation
        counts['unheard'] += newest > max(said + [last])
        counts['before_open'] += not opened
        last, generation = newest, root[1]
    shutil.rmtree(folder)
    return counts


def main():
    program, kills, folders = os.path.abspath(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]
    bad = False
    for folder in folders:
        assert os.listdir(folder) == [], f'{folder} has to be empty'
    with concurrent.futures.ProcessPoolExecutor(SIDE_BY_SIDE * len(folders)) as pool:
        jobs = {f: [pool.submit(kill_again_and_again, program, f, seed, kills // SIDE_BY_SIDE) for seed in range(SIDE_BY_SIDE)] for f in folders}
        for i, folder in enumerate(folders):
            total, start = {}, time.time()
            for job in jobs[folder]:
                try:
                    for k, v in job.result().items():
                        total[k] = total.get(k, 0) + v
                except Exception as e:
                    bad = True
                    print(f'BAD on disk {i + 1}: {type(e).__name__}: {e}. Its files are still there.')
            print(f'disk {i + 1}: {total.get("kills", 0)} kills, {total.get("before_open", 0)} of them while opening, '
                  f'{total.get("records", 0)} records ({total.get("big", 0)} of 1 MB or more, {total.get("bytes", 0) / 1e6:.0f} MB in all), '
                  f'{total.get("switches", 0)} generations, and {total.get("unheard", 0)} times a record had landed that nobody had heard about')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
