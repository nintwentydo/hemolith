"""Pulls the plug on a server that has been killed: takes away what it had written and not flushed. See plug.c.

It works on the bytes in files. It doesn't undo a file that was made, renamed or made longer. The tests in hemolith/engine and
hemolith/store cover those, on a disk that isn't real.
"""

import collections
import os
import struct
import subprocess
from pathlib import Path

HEAD = struct.Struct("<IIQQ")
SECTOR = 512


def build(into):
    made = Path(into) / "plug.so"
    subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-o", made, Path(__file__).with_name("plug.c"), "-ldl"], check=True)
    return made


def unflushed(journal):
    """For each file, its writes since the last flush that worked, as (offset, old bytes), oldest first."""
    writes, kept = collections.defaultdict(list), collections.Counter()
    with open(journal, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        while (at := f.tell()) + HEAD.size <= size:
            kind, path_len, offset, length = HEAD.unpack(f.read(HEAD.size))
            if f.tell() + path_len + (length if kind == 1 else 0) > size:
                break  # The kill struck while this was being noted, so the write it's about never began.
            path = f.read(path_len).decode()
            if kind == 1:
                writes[path].append((at, offset, f.tell(), length))
                f.seek(length, 1)
            else:
                kept[path] = max(kept[path], offset)
        found = {}
        for path, all_writes in writes.items():
            left = []
            for at, offset, data, length in all_writes:
                if at >= kept[path]:
                    f.seek(data)
                    left.append((offset, f.read(length)))
            if left:
                found[path] = left
        return found


def pull(journal, rng):
    """Takes away all of what wasn't flushed, or none, or any mix of it, a sector at a time. Gives back how many sectors went."""
    how = rng.choice(("all", "none", "some", "some"))
    gone = 0
    for path, writes in unflushed(journal).items():
        if how == "none" or not os.path.exists(path):
            continue
        before = {}
        for offset, old in reversed(writes):
            for start in range(offset - offset % SECTOR, offset + len(old), SECTOR):
                a, b = max(start, offset), min(start + SECTOR, offset + len(old))
                before.setdefault(start, []).append((a, old[a - offset:b - offset]))
        with open(path, "r+b") as f:
            for start, pieces in before.items():
                if how == "some" and rng.random() < 0.5:
                    continue
                gone += 1
                for a, old in pieces:
                    f.seek(a)
                    f.write(old)
    return gone
