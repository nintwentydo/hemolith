"""Times the ways a log could put one save on the disk, to pick how hemolith/log does it.

Run: python3 flush_timing.py FOLDER...   (one folder on each disk to test)

Each save is one write at the next free 4 KB block, then one flush. The ways take turns, so other work slows them all alike.
Blood's file service can't open a file for direct writes, so those are here only to show what we'd gain.
"""
import mmap
import os
import statistics
import sys
import time

BLOCK = 4096
ROOM = 32 << 20
SAVES = 60
ROUNDS = 5


def zeros(fd):
    for at in range(0, ROOM, 1 << 20):
        os.pwrite(fd, bytes(1 << 20), at)
    os.fsync(fd)


def grown(fd):
    os.fsync(fd)


def reserved(fd):
    os.posix_fallocate(fd, 0, ROOM)
    os.fsync(fd)


# name: (how the file is made ready, extra open flags, how to flush)
WAYS = {
    'growing, fsync': (grown, 0, os.fsync),
    'growing, fdatasync': (grown, 0, os.fdatasync),
    'reserved, fsync': (reserved, 0, os.fsync),
    'reserved, fdatasync': (reserved, 0, os.fdatasync),
    'zero-filled, fsync': (zeros, 0, os.fsync),
    'zero-filled, fdatasync': (zeros, 0, os.fdatasync),
    'zero-filled, direct, fdatasync': (zeros, os.O_DIRECT, os.fdatasync),
    'zero-filled, direct, O_DSYNC': (zeros, os.O_DIRECT | os.O_DSYNC, None),
}


def time_saves(folder, way, size):
    ready, flags, flush = WAYS[way]
    path = os.path.join(folder, 'flush-timing.bin')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    ready(fd)
    os.close(fd)
    fd = os.open(path, os.O_RDWR | flags)
    page = mmap.mmap(-1, size)  # direct writes need memory that starts on a page
    page.write(os.urandom(size))
    took = []
    for i in range(SAVES):
        start = time.perf_counter()
        os.pwrite(fd, page, i * size)
        if flush:
            flush(fd)
        took.append(time.perf_counter() - start)
    os.close(fd)
    os.unlink(path)
    return took


def main():
    for folder in sys.argv[1:]:
        for size in (BLOCK, 16 * BLOCK, 128 * BLOCK):
            took = {way: [] for way in WAYS}
            for _ in range(ROUNDS):
                for way in WAYS:
                    took[way] += time_saves(folder, way, min(size, ROOM // SAVES // BLOCK * BLOCK))
            print(f'{folder}, {size // 1024} KB a save')
            for way, times in took.items():
                times.sort()
                print(f'  {way:32} median {statistics.median(times) * 1e6:6.0f} µs   99% under {times[int(len(times) * .99)] * 1e6:6.0f} µs')


main()
