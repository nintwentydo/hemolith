"""Times the log on real disks: saves by many callers at once, a save against a plain write and flush, notes, and opening.

Build the program first, from the workspace root:
    blood build hemolith.log_check.main --release -o ./log_check
Run: python3 hemolith/log/checks/timing.py ./log_check FOLDER...   (one folder on each disk to test)

Every save is a 100-byte record. The ways take turns, so other work slows them all alike, and each number is the middle of the
rounds. Nothing here makes a file bigger, which holds saves up while it runs.
"""
import os
import shutil
import statistics
import subprocess
import sys
import tempfile

CALLERS = (1, 2, 4, 8, 16, 32, 64)
ROUNDS = 3
MILLIS = 1000
MB = 1_000_000


def run(program, parent, *args, before=()):
    folder = tempfile.mkdtemp(prefix='timing-', dir=parent)
    try:
        if before:
            subprocess.run([program, before[0], folder, *map(str, before[1:])], check=True)
            # So that opening has to read the disk, not memory.
            for name in ('log0', 'log1'):
                fd = os.open(f'{folder}/{name}', os.O_RDONLY)
                os.fsync(fd)
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                os.close(fd)
        first = subprocess.run([program, args[0], folder, *map(str, args[1:])], check=True, capture_output=True, text=True).stdout
        again = subprocess.run([program, args[0], folder], check=True, capture_output=True, text=True).stdout if before else ''
        return [int(x) for x in first.split()], [int(x) for x in again.split()]
    finally:
        shutil.rmtree(folder)


def middle(rows):
    return [statistics.median(column) for column in zip(*rows)]


def main():
    program = os.path.abspath(sys.argv[1])
    for i, folder in enumerate(sys.argv[2:]):
        ways = {f'{n} caller{"s" * (n > 1)}': ('save', n, MILLIS, 0) for n in CALLERS}
        ways['1 caller, with a note after each save'] = ('save', 1, MILLIS, 1)
        ways['16 callers, with a note after each save'] = ('save', 16, MILLIS, 1)
        ways['a plain 4 KB write and flush'] = ('plain', MILLIS)
        rows = {name: [] for name in ways}
        for _ in range(ROUNDS):
            for name, args in ways.items():
                count, elapsed, typical, slow = run(program, folder, *args)[0]
                rows[name].append((count * 1e9 / elapsed, typical / 1000, slow / 1000))
        print(f'disk {i + 1}')
        for name in ways:
            each, typical, slow = middle(rows[name])
            print(f'  {name:42} {each:8.0f} a second, {typical:7.0f} µs each, {slow:7.0f} µs for the slowest 1 in 100')
        for size in (100, 10_000):
            got = [run(program, folder, 'read', before=('fill', 100 * MB, size)) for _ in range(ROUNDS)]
            for name, at in (('from the disk', 0), ('from memory', 1)):
                count, opened, read = middle([g[at] for g in got])
                print(f'  100 MB of {size}-byte records {name}: {opened / 1e6:.0f} ms to check, {read / 1e6:.0f} ms to hand over')


if __name__ == '__main__':
    main()
