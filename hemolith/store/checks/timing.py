"""Times the store on real disks.

Build both programs first, from the workspace root:
    blood build hemolith.store_check.main --release -o ./store_check
    blood build hemolith.log_check.main --release -o ./log_check
Run: python3 hemolith/store/checks/timing.py PART ./store_check ./log_check FOLDER...   (one folder on each disk to test)

PART is saves, turns, reads, opening or memory. Each takes a few minutes, and memory=64,16 only does 64 MB of memory with a 16 MB log. Every
row is 100 bytes. The ways take turns, so other work slows them all alike, and each number is the middle of the rounds.
"""
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROWS = 1_000_000


def ask(program, *args):
    r = subprocess.run([program, *map(str, args)], check=True, capture_output=True, text=True)
    return [int(x) for x in r.stdout.split()]


class Database:
    """One that's loaded with rows, and gone afterwards."""

    def __init__(self, program, parent, rows=ROWS):
        self.program, self.rows = program, rows
        self.folder = tempfile.mkdtemp(prefix='timing-', dir=parent)
        self.run('create')
        self.run('load', cache=256)

    def run(self, what, **numbers):
        return ask(self.program, what, self.folder + '/db', f'rows={self.rows}', *(f'{k}={v}' for k, v in numbers.items()))

    def forget(self):
        """So that opening has to read the disk, not memory."""
        for name in ('data', 'log0', 'log1'):
            fd = os.open(f'{self.folder}/db/{name}', os.O_RDONLY)
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        shutil.rmtree(self.folder)


def middle(rows):
    return [statistics.median(column) for column in zip(*rows)]


def saves(program, log, parent):
    ways = {}
    for what, name in (('save', 'one row'), ('order', 'an order')):
        for callers in (1, 8, 32):
            ways[f'{name}, {callers} caller{"s" * (callers > 1)}'] = dict(what=what, callers=callers, millis=2000)
    ways['100 rows, 1 caller'] = dict(what='save', callers=1, each=100, millis=2000)
    ways['100 rows, 8 callers'] = dict(what='save', callers=8, each=100, millis=2000)
    rows = {name: [] for name in ways}
    plain = {'the log by itself, 1 caller': [], 'a plain 4 KB write and flush': []}
    with Database(program, parent) as db:
        for _ in range(3):
            for name, way in ways.items():
                writes, changed, took, turn, slowest, *_ = db.run(**way, cache=256)
                rows[name].append((writes * 1e6 / took, changed * 1e6 / took, took * way['callers'] / writes, turn / writes, slowest / 1000))
            for name, args in zip(plain, (('save', 1, 1000, 0), ('plain', 1000))):
                folder = tempfile.mkdtemp(prefix='timing-', dir=parent)
                count, elapsed, *_ = ask(log, args[0], folder, *args[1:])
                plain[name].append((count * 1e9 / elapsed,))
                shutil.rmtree(folder)
    print('| What each write saves | Writes a second | Rows a second | One write, µs | Of that, making the changes | Slowest, ms |\n| --- | --- | --- | --- | --- | --- |')
    for name in ways:
        a, b, c, d, e = middle(rows[name])
        print(f'| {name} | {a:,.0f} | {b:,.0f} | {c:,.0f} | {d:,.0f} | {e:,.0f} |')
    for name in plain:
        print(f'{name}: {middle(plain[name])[0]:,.0f} a second')


def turns(program, _log, parent):
    """How long the unluckiest writer waits, because nobody has a place in a queue."""
    print('| Callers, one row each | Writes a second | Longest wait for a turn, ms | Slowest write, ms | Slowest plain flush meanwhile, ms |\n' + '| --- ' * 5 + '|')
    for callers in (1, 8, 64):
        with Database(program, parent) as db, Plain(db.folder) as plain:
            rows = [db.run('save', callers=callers, millis=8000, cache=256) for _ in range(3)]
        print(f'| {callers} | {statistics.median(r[0] * 1e6 / r[2] for r in rows):,.0f} | {max(r[8] for r in rows) / 1000:,.0f} | {max(r[4] for r in rows) / 1000:,.0f} | {max(plain.took) * 1000:,.0f} |', flush=True)


def reads(program, _log, parent):
    with Database(program, parent) as db:
        print('| Readers | Memory | Rows read a second, alone | With 1 writer | With 8 writers |\n| --- | --- | --- | --- | --- |')
        for cache in (256, 32):
            for readers in (1, 4, 8):
                numbers = []
                for writers in (0, 1, 8):
                    got = [db.run('read', readers=readers, callers=writers, cache=cache, millis=1000) for _ in range(3)]
                    numbers.append(statistics.median(r[0] * 1e6 / r[2] for r in got))
                print(f'| {readers} | {cache} MB | ' + ' | '.join(f'{n:,.0f}' for n in numbers) + ' |')
        start, without, during, after, *changed = db.run('long', callers=8, each=20, log=16, cache=256, millis=8000)
        mb = [x * 8192 / 1e6 for x in (start, without, during, after)]
        print(f'File in MB: {mb[0]:.0f} at the start, {mb[1]:.0f} after changing {changed[0]:,} rows, {mb[2]:.0f} after {changed[1]:,} more with a snapshot open, {mb[3]:.0f} after {changed[2]:,} more once it was closed')
        took, problems = db.run('check', cache=256)
        print(f'A full check of {db.rows:,} rows: {took / 1000:,.0f} ms, {problems} problems')
        print(f'One upkeep with nothing to do: {db.run("idle")[0]} ns')


def opening(program, _log, parent):
    print('| In the log | Rows to change again | Opening, ms | Opening again, ms |\n| --- | --- | --- | --- |')
    for log in (4, 16, 64):
        for each in (1, 100):
            if each == 1 and log > 4:
                continue
            with Database(program, parent) as db:
                changed, used = db.run('fill', log=log, each=each, cache=256)
                db.forget()
                first = db.run('open', log=log, cache=256)[0]
                db.forget()
                again = db.run('open', log=log, cache=256)[0]
                print(f'| {used / 1e6:.0f} MB, {each} to a write | {changed:,} | {first / 1000:,.0f} | {again / 1000:,.0f} |', flush=True)


class Plain(threading.Thread):
    """Ten plain writes and flushes a second while something else runs, to tell a slow store from a slow disk."""

    def __init__(self, folder):
        super().__init__()
        self.path, self.done, self.took = folder + '/plain', threading.Event(), []

    def run(self):
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY)
        while not self.done.wait(0.1):
            start = time.monotonic()
            os.pwrite(fd, b'x' * 4096, 0)
            os.fdatasync(fd)
            self.took.append(time.monotonic() - start)
        os.close(fd)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.join()


def memory(program, _log, parent, only=''):
    """Rows all over a table of 4 million, until the log has filled up a few times. ONLY is one memory size and log limit, as in 64,16."""
    print('| Memory | Log limit | Rows changed | Rows a second | Pages written for each row | Tidy-ups | Slowest write, ms | Slowest plain flush meanwhile, ms |\n' + '| --- ' * 8 + '|')
    for cache in (64, 256, 1024):
        for log in (16, 64, 256):
            if only and only != f'{cache},{log}':
                continue
            with Database(program, parent, rows=4_000_000) as db, Plain(db.folder) as plain:
                changes = log * 1_000_000 // 108 * (5 if log == 16 else 3)
                writes, changed, took, _, slowest, written, tidied, waiting, _ = db.run('save', callers=8, each=100, cache=cache, log=log, millis=200_000, changes=changes)
                print(f'| {cache} MB | {log} MB | {changed:,} | {changed * 1e6 / took:,.0f} | {(written + waiting) / changed:.2f} | {tidied} | {slowest / 1000:,.0f} | {max(plain.took) * 1000:,.0f} |', flush=True)


def main():
    part, program, log, *folders = sys.argv[1:]
    part, _, only = part.partition('=')
    for i, folder in enumerate(folders):
        print(f'\nDisk {i + 1}', flush=True)
        globals()[part](os.path.abspath(program), os.path.abspath(log), folder, *([only] if only else []))


if __name__ == '__main__':
    main()
