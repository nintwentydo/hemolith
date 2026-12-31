#!/usr/bin/env python3
"""Compares Hemolith's trees with SQLite.

Makes a long random list of changes and questions, works out every answer with SQLite, runs the same list through
`pagescheck`, and compares line by line. Old states are kept as copies of the SQLite tables.

    blood build hemolith/pagescheck --release -o SOME_FOLDER/pagescheck
    python3 hemolith/pagescheck/compare.py SOME_FOLDER/pagescheck EMPTY_FOLDER [--seeds 8] [--first 0] [--writes 60]
"""

import argparse
import os
import random
import sqlite3
import subprocess
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor

MAX_KEY = 1024
MAX_VALUE = 1024 * 1024 + 128 * 1024
TREES = [0, 1, 7, 2**64 - 1]
# Lengths near every limit: what fits in a leaf, what fits one page, two pages, and the most there can be.
EDGES = [0, 1, 7, 8, 9, 2015, 2016, 2017, 2031, 2032, 2033, 8175, 8176, 8177, 16351, 16352, 16353]


def value(seed, length):
    out = bytearray()
    i = 0
    while len(out) < length:
        out += b"%d.%d," % (seed, i)
        i += 1
    return bytes(out[:length])


def add(total, key, val):
    n, crc = total
    return n + 1, zlib.crc32(crc.to_bytes(4, "little") + len(key).to_bytes(4, "little") + key + val)


def hexed(b):
    return b.hex() if b else "-"


class Maker:
    """Makes one list, with the answers SQLite gives."""

    def __init__(self, seed, writes):
        self.r = random.Random(seed)
        self.writes = writes
        self.shape = seed % 7
        # Entries of one size are laid out differently, so half of the runs with keys of one length have values of one too.
        self.sizes = self.r.choice(["same", "small", "mixed", "edges"] + ["same"] * (3 if self.shape == 6 else 0))
        self.same = self.r.choice([self.r.randrange(9), self.r.randrange(41)])
        self.key_length = self.r.randrange(41)
        self.order = self.r.choice(["big", "little"])
        self.lines, self.want, self.about = [], [], []
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        for t in range(len(TREES)):
            self.db.execute(f"create table now{t} (k blob primary key, v blob) without rowid")
        self.held = {}
        self.names = 0
        self.values = 0
        self.prefix = bytes(self.r.randrange(256) for _ in range(1000))
        # Only keys of 8 bytes can be read a page at a time. Row numbers are.
        self.numbered = self.shape == 1 or (self.shape == 6 and self.key_length == 8)

    def key(self):
        r, shape = self.r, self.shape
        if shape == 0:  # Like a link: two numbers.
            return r.randrange(400).to_bytes(8, "big") + r.randrange(2000).to_bytes(8, "big")
        if shape == 1:  # Row numbers, mostly added in order.
            self.values += 1
            n = self.values if r.random() < 0.7 else r.randrange(self.values + 1)
            return n.to_bytes(8, "big")
        if shape == 2:  # Long, and the same at the start.
            return self.prefix[: r.choice([1000, 1000, 500, 999])] + bytes(r.randrange(4) for _ in range(r.randrange(25)))
        if shape == 3:  # Text of all lengths.
            return "".join(r.choice("ab é") for _ in range(r.randrange(14))).encode()
        if shape == 4:  # Every length there is, with few different bytes.
            return bytes([r.randrange(2)]) * r.choice([0, 1, 2, 17, 500, 1023, 1024]) if r.random() < 0.5 else bytes(
                r.choice(b"\x00\x01\xff") for _ in range(r.randrange(1025)))
        if shape == 6:  # All of one length, and enough of them to fill pages even when they're tiny.
            return r.randrange(min(256**self.key_length, 6000)).to_bytes(self.key_length, self.order)
        # Two bytes, packed tightly, with the odd one of another length.
        return r.randrange(65536).to_bytes(2, "big") if r.random() < 0.98 else bytes(r.randrange(256) for _ in range(r.randrange(5)))

    def length(self):
        r = self.r
        if self.sizes == "same":
            return self.same
        if self.sizes == "small":
            return r.randrange(80)
        if self.sizes == "edges":
            return r.choice(EDGES) if r.random() < 0.5 else r.randrange(3000)
        x = r.random()
        return r.randrange(300) if x < 0.95 else r.randrange(30_000) if x < 0.998 else r.randrange(MAX_VALUE + 1)

    def say(self, line, want=None):
        self.lines.append(line)
        if want is not None:
            self.want.append(want)
            self.about.append(line[:300])

    def some_key(self, table):
        """Often one that's there."""
        if self.r.random() < 0.6:
            row = self.db.execute(f"select k from {table} where k >= ? limit 1", (self.key(),)).fetchone()
            if row:
                return row[0]
        return self.key()

    def question(self, table, tree, start, kinds):
        r, db = self.r, self.db
        kind = r.choice(kinds + ["places"] * (2 if self.numbered else 0))
        total = (0, 0)
        if kind == "count":
            n = db.execute(f"select count(*) from {table}").fetchone()[0]
            self.say(f"{start}count {tree} -", (n,))
        elif kind == "get":
            k = self.some_key(table)
            row = db.execute(f"select v from {table} where k = ?", (k,)).fetchone()
            self.say(f"{start}get {tree} {hexed(k)}", add(total, k, row[0]) if row else total)
        elif kind == "under":
            k = self.some_key(table)
            k = k[: r.choice([len(k), r.randrange(len(k) + 1), 8])]
            # An empty start matches everything. It needs its own query, because SQLite's substr of an empty blob is null.
            same = "substr(k, 1, ?) = ?" if k else "length(?) + length(?) >= 0"
            for key, val in db.execute(f"select k, v from {table} where {same} order by k", (len(k), k)):
                total = add(total, key, val)
            self.say(f"{start}under {tree} {hexed(k)}", total)
        elif kind == "places":
            k = b"" if r.random() < 0.3 else self.some_key(table)
            for key, val in db.execute(f"select k, v from {table} where k >= ? order by k", (k,)):
                total = add(total, key, val)
            most, full = r.choice([0, 1, r.randrange(2, 60), 256, 10**9]), r.choice([0, 1, 8192, r.randrange(30_000), 65_536, 10**9])
            self.say(f"{start}places {tree} {hexed(k)} {most} {full}", total)
        else:
            a = b"" if r.random() < 0.2 else self.some_key(table)
            b = None if r.random() < 0.2 else self.some_key(table)
            back = r.random() < 0.5
            sql = f"select k, v from {table} where k >= ?" + ("" if b is None else " and k < ?") + f" order by k {'desc' if back else 'asc'}"
            rest = f"{tree} {hexed(a)} {'*' if b is None else hexed(b)} {'back' if back else 'on'}"
            # The same range again, a part at a time. The answer is the first part, and then everything.
            most = r.choice([1, 2, r.randrange(1, 60), 1000])
            first = total
            for key, val in db.execute(sql, (a,) if b is None else (a, b)):
                total = add(total, key, val)
                if total[0] <= most:
                    first = total
            self.say(f"{start}range {rest}", total)
            self.say(f"{start}parts {rest} {most}", first + total)

    def write(self, growing):
        r, db = self.r, self.db
        self.say("write")
        db.execute("begin")
        kept = r.random() < 0.9
        for _ in range(r.choice([1, 30, 300, 1000] if self.shape == 6 else [1, 3, 30, 300])):
            t = r.choice([0, 0, 0, 1, 2, 3])
            tree, table = TREES[t], f"now{t}"
            x = r.random()
            if x < 0.02:
                self.say(f"put {tree} {hexed(bytes(MAX_KEY + 1))} 1 1", "key_too_long")
            elif x < 0.025:
                self.say(f"put {tree} {hexed(self.key())} 1 {MAX_VALUE + 1}", "value_too_long")
            elif x < 0.15:
                self.question(table, tree, "", ["get", "get", "get", "range"])
            elif x < (0.3 if growing else 0.8):
                k = self.some_key(table)
                n = db.execute(f"delete from {table} where k = ?", (k,)).rowcount
                self.say(f"del {tree} {hexed(k)}", (n,))
            else:
                k, length, seed = self.key(), self.length(), r.randrange(10**6)
                db.execute(f"insert or replace into {table} values (?, ?)", (k, value(seed, length)))
                self.say(f"put {tree} {hexed(k)} {seed} {length}", "ok")
        self.say("commit" if kept else "drop")
        db.execute("commit" if kept else "rollback")

    def hold(self):
        self.names += 1
        self.say(f"hold {self.names}")
        for t in range(len(TREES)):
            self.db.execute(f"create table old{self.names}_{t} (k blob primary key, v blob) without rowid")
            self.db.execute(f"insert into old{self.names}_{t} select * from now{t}")
        self.held[self.names] = True

    def release(self, name):
        self.say(f"release {name}")
        for t in range(len(TREES)):
            self.db.execute(f"drop table old{name}_{t}")
        del self.held[name]

    def make(self):
        r = self.r
        kinds = ["get", "get", "under", "under", "range", "count"]
        for i in range(self.writes):
            self.write(i % 40 < 25)
            for _ in range(6):
                t = r.randrange(len(TREES))
                self.question(f"now{t}", TREES[t], "", kinds)
            for name in self.held:
                t = r.randrange(len(TREES))
                self.question(f"old{name}_{t}", TREES[t], f"at {name} ", kinds)
            if r.random() < 0.15 and len(self.held) < 4:
                self.hold()
            if self.held and r.random() < 0.12:
                self.release(r.choice(list(self.held)))
            if r.random() < 0.15:
                self.say("save")
            if i % 5 == 4:
                self.say("check", "0 problems")
            if r.random() < 0.08:
                for name in list(self.held):
                    self.release(name)
                self.say("reopen")
        self.say("check", "0 problems")
        for t in range(len(TREES)):
            total = (0, 0)
            for key, val in self.db.execute(f"select k, v from now{t} order by k"):
                total = add(total, key, val)
            self.say(f"range {TREES[t]} - * on", total)


def run(program, folder, seed, writes):
    m = Maker(seed, writes)
    m.make()
    script, data = os.path.join(folder, f"{seed}.txt"), os.path.join(folder, f"{seed}.data")
    with open(script, "w") as f:
        f.write("\n".join(m.lines) + "\n")
    done = subprocess.run([program, script, data], capture_output=True, text=True)
    got = done.stdout.splitlines()
    sizes = f"{m.sizes} {m.same}" if m.sizes == "same" else m.sizes
    name = f"seed {seed} (keys {m.shape}{f' of {m.key_length}' if m.shape == 6 else ''}, values {sizes})"
    if done.returncode != 0:
        return f"{name}: exit {done.returncode}: {done.stderr[-600:]}"
    for i, want in enumerate(m.want):
        if want not in ("ok", "key_too_long", "value_too_long", "0 problems"):
            want = " ".join(str(x) for x in want)
        have = got[i] if i < len(got) else "nothing"
        # A count comes with the tree's height, which SQLite has no say in.
        if "count " in m.about[i]:
            have = have.split(" ")[0]
        if have != want:
            return f"{name}: answer {i}, to `{m.about[i]}`: got {have}, and SQLite says {want}. {done.stderr[-600:]}"
    if len(got) != len(m.want):
        return f"{name}: {len(got)} answers to {len(m.want)} questions"
    os.remove(script)
    os.remove(data)
    return len(got)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("program")
    p.add_argument("folder")
    p.add_argument("--seeds", type=int, default=12)
    p.add_argument("--first", type=int, default=0)
    p.add_argument("--writes", type=int, default=60)
    p.add_argument("--jobs", type=int, default=6)
    a = p.parse_args()
    os.makedirs(a.folder, exist_ok=True)
    answers, bad = 0, 0
    with ThreadPoolExecutor(a.jobs) as pool:
        for got in pool.map(lambda s: run(a.program, a.folder, s, a.writes), range(a.first, a.first + a.seeds)):
            if isinstance(got, str):
                bad += 1
                print(got)
            else:
                answers += got
    print(f"{a.seeds - bad} of {a.seeds} runs agree with SQLite, over {answers} answers")
    sys.exit(1 if bad else 0)


main()
