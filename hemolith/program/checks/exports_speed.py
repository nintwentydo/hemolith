#!/usr/bin/env python3
"""Times exports and loads, and shows whether the memory they take grows with the database.

    python3 hemolith/program/checks/exports_speed.py --program HEMOLITH [--rows 250000 1000000] [--timed "taskset -c 24-31"]

Python writes the export itself, line by line, so this also shows that another program can make one that Hemolith takes. `--timed` goes in
front of each command that's timed.
"""

import argparse
import filecmp
import hashlib
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from real import ANY_DISK, Real

STRUCTURE = """create table Place (name text unique, x int);
create table Parcel (code text unique, note text, cost decimal(2), weight float optional, made timestamp, start references Place inverse leaving,
  stop references Place inverse arriving, check (cost >= 0), from start to stop); create index on Parcel (made)"""
WORDS = "the parcel was left beside the old gate because nobody heard the bell and it had started to rain".split()


def write_export(program, folder, count, rng):
    """An export with this many parcels. The structure comes from a real export, and Python makes all the rest."""
    with Real(program) as server:
        server.start()
        server.client().ask(STRUCTURE)
        server.stop()
        server.command("export", server.data, "shop", folder)

    def an_id(n):
        text = f"{(1_600_000_000_000 + n // 7) << 80 | 7 << 76 | (n % 7) << 64 | 2 << 62 | rng.getrandbits(62):032x}"
        return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))

    about = json.loads((folder / "export.json").read_text())
    places = [an_id(n) for n in range(10_000)]
    rows = {
        "Place": ({"id": mine, "name": f"place {n}", "x": n} for n, mine in enumerate(places)),
        "Parcel": ({"id": an_id(10_000 + n), "code": f"P{rng.getrandbits(40):010x}{n}", "note": " ".join(rng.choices(WORDS, k=15)), "cost": f"{rng.randrange(10**6) / 100:.2f}",
                    "weight": rng.randrange(1000) + 0.5 if n % 3 else None, "made": f"2026-{n % 12 + 1:02}-{n % 28 + 1:02}T{n % 24:02}:00:00Z", "start": rng.choice(places), "stop": rng.choice(places)}
                   for n in range(count)),
    }
    text = (folder / "export.json").read_text()
    for t in about["tables"]:
        lines, size, sums = 0, 0, hashlib.sha256()
        with open(folder / t["file"], "wb") as f:
            for row in rows[t["table"]]:
                line = json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
                f.write(line)
                sums.update(line)
                lines, size = lines + 1, size + len(line)
        old = f'"file": "{t["file"]}", "rows": 0, "bytes": 0, "sha256": "{t["sha256"]}"'
        assert old in text
        text = text.replace(old, f'"file": "{t["file"]}", "rows": {lines}, "bytes": {size}, "sha256": "{sums.hexdigest()}"')
    start = text[:text.rindex('  "sha256"')]
    (folder / "export.json").write_text(f'{start}  "sha256": "{hashlib.sha256(start.encode()).hexdigest()}"\n}}\n')
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())


def timed(front, what, count, size, words):
    # Bash does the timing, so that waiting for a lock in `front` doesn't count.
    process = subprocess.Popen([*front, "bash", "-c", 'TIMEFORMAT=%R; time "$@"', "bash", *map(str, words)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    said = process.stderr.read()
    _, status, used = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    if process.returncode:
        sys.exit(f"{what} failed: {said}")
    took = float(said.split()[-1])
    print(f"{what:12} {count:>9,} rows  {took:6.1f} s  {count / took:>9,.0f} rows/s  {size / took / 1e6:6.1f} MB/s  {used.ru_maxrss / 1024:6.0f} MB of memory", flush=True)


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program", required=True)
    options.add_argument("--rows", type=int, nargs="+", default=[250_000, 1_000_000])
    options.add_argument("--timed", default="")
    given = options.parse_args()
    program, front = Path(given.program).resolve(), shlex.split(given.timed)
    with tempfile.TemporaryDirectory(prefix="hemolith-speed-", dir=os.environ.get("CHECK_FOLDER")) as base:
        base = Path(base)
        for count in given.rows:
            export, data, second = base / "export", base / "data", base / "second"
            size = write_export(program, export, count, random.Random(count))
            timed(front, "load", count, size, (program, "load", data, "shop", export, ANY_DISK))
            timed(front, "export", count, size, (program, "export", data, "shop", second))
            for name in sorted(p.relative_to(export) for p in export.rglob("*.jsonl")):
                # In pieces, because Linux counts this program's own peak of memory for each command it starts.
                if not filecmp.cmp(export / name, second / name, shallow=False):
                    sys.exit(f"{name} is different when it comes back")
            timed(front, "quick-check", count, size, (program, "quick-check", export))
            timed(front, "full-check", count, size, (program, "full-check", export))
            timed(front, "check", count, size, (program, "check", data))
            for folder in (export, data, second):
                shutil.rmtree(folder)


if __name__ == "__main__":
    main()
