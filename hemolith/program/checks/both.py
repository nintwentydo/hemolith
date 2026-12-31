#!/usr/bin/env python3
"""Makes two disks fail at the same time under the real server, then starts it on healthy ones and checks everything it promised.

    python3 hemolith/program/checks/both.py [--program HEMOLITH] [--tables-check TABLES_CHECK] [--only WORDS] [--split WORDS]
                                            [--every N] [--endings N] [--at-once N] [--seed N] [--one NUMBER] [--keep FOLDER]

The disks are pretend. disks.c sits between the server and Linux, and says which file is on which. There are two ways to split:

  log | data            a database's log0 and log1 are links to files on another disk, and its data file stays
  users | databases     the server's own small database is on one disk, and the other databases are on the other

A third disk never fails. It has a database called `other`, and that one has to carry on whatever happens.

  power     The power goes at any step, and each disk loses its own part of what it hadn't flushed: all, none or some.
  flush     A flush fails on one disk, and the server is killed or the power goes a few steps later.
  lied      One disk said that its last few flushes worked, and lost them when the power went. The other kept everything.
  full      One disk is full from any step on, or both are. Later there's room again. Or it's killed first, and has to open while full.
  hangs     A write, a flush or an open doesn't return until later. Or the server is killed or stopped meanwhile.
  again     It's killed, or the power goes, once or twice more at any step of opening again, after a power cut, a failed flush or a full disk.
  together  Both disks fail within a few steps of each other.

After each, this is what has to be true:

  - The server opens. Only after a disk lied may it refuse, and then it says why.
  - Every write that was answered as saved is there, whole, once. So is everything that anyone was shown. Nothing refused is there.
  - A write with `maybe_done` is there once or not at all, and sending it again with its ID settles it. That mark is only for when nobody
    can know. A full disk refuses before anything reaches the log, so there it's always wrong.
  - The files pass a full check: every page, link and index, by `hemolith/tables-check`, and every page and log block by
    `hemolith/store/checks/kill.py`, which isn't written in Blood.
  - Meanwhile `other` and `/health` answered, and nobody waited much longer than their time limit.

Six things are known to be wrong, and don't fail this. It prints them after KNOWN, for as long as they're true:

  - A write that's being saved waits for a hanging disk without end.
  - Enough of those stop every other database.
  - While one database's disk hangs, the server can't start at all.
  - Removing a database leaves a log that's on another disk.
  - A write that was still waiting for its turn when the disk failed or hung gets `maybe_done`, though it surely wasn't saved.
  - After being killed seven times in a row at one moment of opening, a server refuses to start or to open a database, and blames the disk.

`--every 1` tries every step. `--one` runs one case again, with the number that a problem came with. CHECK_FOLDER says where the files go.
That can be in memory, because what a power cut takes comes from disks.c and not from a real disk. Count on 700 MB there for each case at once.
"""

import argparse
import collections
import contextlib
import copy
import http.client
import importlib.util
import json
import mmap
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path

import plug
from real import WORKSPACE, Incomplete, Real, Refused, build, uuid7

sys.path.insert(0, str(WORKSPACE / "hemolith/tables-check"))
from talk import Crashed, Program  # noqa: E402

SLACK = 2.0        # seconds past its time limit that an answer may come, because this machine can stand still for a moment
GONE = (ConnectionError, http.client.HTTPException, Incomplete, TimeoutError, OSError)
FAILED = 8  # the one kind in the journal that plug.py doesn't know
NONE, FAIL, LOSE, DEAD, FULL, HANG = range(6)
FAULTS = ("nothing", "a failed flush", "a failed flush that loses what was in memory", "a dead disk", "a full disk", "a hanging disk")
HANG_WRITE, HANG_FLUSH, HANG_OPEN = 1, 2, 4
WRITES = (plug.WRITE, plug.ZEROS)  # over something, and over nothing but zeros
PAGE = 4096
HOWS = ("all", "none", "some")

SPLITS = {
    "log | data": {"names": ("the log's disk", "the data file's disk"), "paths": ((), ("far",), ("data/databases/1",))},
    "users | databases": {"names": ("the users' disk", "the databases' disk"), "paths": (("data/databases/2",), ("data/users",), ("data/databases",))},
}

STRUCTURE = """
create table Counter (name text unique, total int);
create table Entry (writer int, number int, part int, amount int, pad text, counter references Counter inverse entries);
insert into Counter set name = 'all', total = 0
"""
ADD = """
update Counter set total = total + $amount where name = 'all';
insert into Entry set writer = $w, number = $n, part = 1, amount = $amount, pad = $pad, counter = one(Counter where name = 'all');
insert into Entry set writer = $w, number = $n, part = 2, amount = 0, pad = $pad, counter = one(Counter where name = 'all')
"""


class Bad(Exception):
    """Something that must never happen."""


def need(is_right, what):
    if not is_right:
        raise Bad(what)


# The disks

class Fields:
    """Some fields of `struct control` in disks.c, by name. They're all u64s, apart from one time."""

    def __init__(self, memory, at, names):
        self.__dict__.update(memory=memory, places={name: at + 8 * i for i, name in enumerate(names)})

    def __getattr__(self, name):
        return struct.unpack_from("<d" if name == "last_hit" else "<Q", self.memory, self.places[name])[0]

    def __setattr__(self, name, value):
        struct.pack_into("<Q", self.memory, self.places[name], value)


class Disks:
    CONTROL = ("stop_at", "stop_after", "stop_both", "stop_disk", "stop_disk_at", "step", "stopped_kind", "stopped_disk")
    DISK = ("fault", "start", "times", "room", "hangs", "only_root", "steps", "flushes", "struck", "hits", "hanging", "log_writes", "last_hit")

    def __init__(self, path, split):
        texts = 8 * (len(self.CONTROL) + 3 * len(self.DISK))
        path.write_bytes(bytes(texts + 3 * 16 * 240))
        with open(path, "r+b") as f:
            self.memory = mmap.mmap(f.fileno(), 0)
        self.all = Fields(self.memory, 0, self.CONTROL)
        self.disks = [Fields(self.memory, 8 * (len(self.CONTROL) + i * len(self.DISK)), self.DISK) for i in range(3)]
        self.paths = SPLITS[split]["paths"]
        for d, names in enumerate(self.paths):
            for i, name in enumerate(names):
                struct.pack_into("240s", self.memory, texts + (d * 16 + i) * 240, name.encode())

    def __getitem__(self, i):
        return self.disks[i]

    def break_it(self, i, fault, start=0, times=1, room=0, hangs=0, only_root=0):
        """From this step on. The kind of fault goes in last, because the server looks at that first."""
        d = self.disks[i]
        d.start, d.times, d.room, d.hangs, d.only_root = start, times, room, hangs, only_root
        d.fault = fault

    def mend(self):
        for d in self.disks:
            d.fault = NONE

    def forget(self):
        """Before another start. What a fault did before doesn't count for the next one."""
        self.all.stop_at = self.all.stop_after = self.all.stop_both = self.all.stop_disk = 0
        for d in self.disks:
            d.struck = d.hits = d.hanging = 0

    def struck(self, *kinds):
        """Whether a fault of these kinds has done anything yet. What's mended since still counts."""
        return any(d.struck and (not kinds or d.fault in kinds) for d in self.disks)

    def of(self, name):
        """The same as `disk_of` in disks.c."""
        for d, names in enumerate(self.paths):
            if any(name == n or name.startswith(n + "/") for n in names):
                return d
        return 0


class Unsafe:
    """What of one file might not be on its disk."""

    def __init__(self, path):
        self.path, self.pages, self.sizes, self.at_least = path, collections.defaultdict(list), [], 0


def read_unsafe(journal, root, disks, lies):
    """Follows the journal from its start, and gives back what a power cut could take: parts of files, and names in folders.

    plug.py thinks that a good flush saves everything before it. After a failed one that isn't so. Linux marks what it couldn't write
    as clean, and never writes it again unless somebody changes that page again. So a later flush looks fine and saves nothing of it.

    `lies` has the last few flushes of a disk that were never done."""
    found, ids, names, kept_names, next_id = {}, {}, collections.defaultdict(list), collections.Counter(), 0
    good = collections.Counter()
    never = 1 << 62
    with open(journal, "rb") as f:
        for at, kind, path, offset, rest, length, _ in list(plug.records(f)):
            if path not in ids:
                next_id += 1
                ids[path], found[next_id] = next_id, Unsafe(path)
            file = ids[path]
            u = found[file]
            if kind in WRITES:
                f.seek(rest)
                size = length if kind == plug.WRITE else struct.unpack("<Q", f.read(8))[0]
                for page in range(offset // PAGE, (offset + size - 1) // PAGE + 1):
                    # Changing any of a page makes Linux write all of it.
                    for change in u.pages[page]:
                        change[1] = at
                    start, end = max(offset, page * PAGE), min(offset + size, (page + 1) * PAGE)
                    u.pages[page].append([at, at, start, end, rest + start - offset if kind == plug.WRITE else None])
            elif kind == plug.SIZE:
                u.sizes.append([at, at, offset])
                if length:  # It was cut short, and what was past the end is never written.
                    f.seek(rest)
                    to = struct.unpack("<Q", f.read(8))[0]
                    u.at_least = min(u.at_least, to)
                    for page in [p for p in u.pages if p * PAGE >= to]:
                        del u.pages[page]
            elif kind == plug.FLUSH and at not in lies:
                kept_names[path] = max(kept_names[path], offset)
                good[file] = max(good[file], offset)
                for changes in u.pages.values():
                    for change in changes:
                        if change[1] < offset:
                            u.at_least = max(u.at_least, change[3])
                    changes[:] = [change for change in changes if change[1] >= offset]
                u.sizes = [size for size in u.sizes if size[1] >= offset]
            elif kind == FAILED:
                f.seek(rest)
                if struct.unpack("<Q", f.read(8))[0]:
                    # What's there now came from the disk.
                    for changes in u.pages.values():
                        changes[:] = [change for change in changes if change[0] < good[file]]
                for change in [*u.sizes, *(change for changes in u.pages.values() for change in changes)]:
                    if change[1] < offset:
                        change[1] = never
            elif kind in (plug.MADE, plug.RENAMED, plug.REMOVED):
                f.seek(rest)
                text = f.read(length).decode()
                names[os.path.dirname(path)].append(plug.Change(at, kind, path, 0, text, file))
                if kind != plug.MADE:
                    ids.pop(path)
                    u.path = text or None
                    if kind == plug.RENAMED:
                        ids[text] = file
    return found.values(), {folder: [c for c in changes if c.at >= kept_names[folder]] for folder, changes in names.items()}


def lie(journal, root, disks, disk, count):
    """Where in the journal the last `count` flushes of a disk are, of those that had something to do."""
    flushes, changed = [], set()
    with open(journal, "rb") as f:
        for at, kind, path, *_ in plug.records(f):
            if disks.of(os.path.relpath(path, root)) != disk:
                continue
            if kind == plug.FLUSH:
                if path in changed:
                    flushes.append(at)
                changed.discard(path)
            else:
                changed |= {path, os.path.dirname(path)}
    return set(flushes[-count:])


def cut_power(journal, root, disks, hows, rng, lies=()):
    """Each disk loses all, none or some of what isn't safe. Gives back how many sectors and names went on each."""
    gone = [0, 0, 0]
    files, names = read_unsafe(journal, root, disks, lies)
    with open(journal, "rb") as j:
        for u in files:
            if not u.path or not os.path.exists(u.path):
                continue
            # The path of a removed file is where it's kept, and what matters is where it was.
            disk = disks.of(os.path.relpath(u.path, root))
            how = hows[disk]
            if how == "none" or not (u.sizes or any(u.pages.values())):
                continue
            sizes = [size[2] for size in u.sizes]
            with open(u.path, "r+b") as f:
                now = os.fstat(f.fileno()).st_size
                put = []  # what goes back in the file, with where. Pieces that follow each other are written together, or this takes most of the time.
                for changes in u.pages.values():
                    sectors = collections.defaultdict(list)
                    for _, _, start, end, data in changes:
                        for at in range(start - start % plug.SECTOR, end, plug.SECTOR):
                            a, b = max(at, start), min(at + plug.SECTOR, end)
                            sectors[at].append((a, b, None if data is None else data + a - start))
                    for versions in sectors.values():
                        # Linux can have written the page at any moment, so any version could be the one that got there.
                        first = 0 if how == "all" else rng.choice([len(versions), rng.randrange(len(versions))])
                        gone[disk] += first < len(versions)
                        for a, b, data in reversed(versions[first:]):
                            if data is not None:
                                j.seek(data)
                            piece = bytes(b - a) if data is None else j.read(b - a)
                            if put and put[-1][0] + len(put[-1][1]) == a:
                                put[-1][1].extend(piece)
                            else:
                                put.append((a, bytearray(piece)))
                for at, pieces in put:
                    os.pwrite(f.fileno(), pieces, at)
                size = max(sizes[0] if how == "all" and sizes else rng.choice([now, *sizes]), u.at_least)
                f.truncate(size)
                gone[disk] += size != now
    undone = []
    for folder, changes in names.items():
        disk = disks.of(os.path.relpath(folder, root))
        chosen = changes if hows[disk] == "all" else [] if hows[disk] == "none" else changes[rng.randrange(len(changes) + 1):]
        gone[disk] += len(chosen)
        undone += chosen
    for change in sorted(undone, key=lambda c: -c.at):
        plug.undo_name(change)
    return gone


# What the clients know

class Writer:
    """Someone who adds and deletes rows, and everything they know about it. Only they change these rows."""

    def __init__(self, database, number, rng):
        self.database, self.number, self.rng = database, number, rng
        self.could = {}      # number of a write: the set of what could be true, out of there and not there
        self.amounts = {}
        self.unsettled = {}  # number: the body of a write with an ID that hasn't had an answer
        self.replies = {}    # number: the body and its first reply
        self.shown = set()   # what somebody has seen
        self.doomed = set()  # what this has tried to delete
        self.events = []     # every change that was answered as saved, in order: a number, and whether it was added
        self.next = 1

    def body(self, query, parameters, **more):
        return json.dumps({"database": self.database, "query": query, "parameters": parameters, **more})

    def add(self, client, size, judge, has_id, **more):
        n, self.next = self.next, self.next + 1
        self.amounts[n] = self.rng.randint(1, 100)
        given = {"w": self.number, "n": n, "amount": self.amounts[n], "pad": self.rng.choice("xyz") * size}
        body = self.body(ADD, given, **more, **({"write_id": uuid7()} if has_id else {}))
        self.could[n] = {True, False}
        if has_id:
            self.unsettled[n] = body
        went, reply = judge(client, body, self.database)
        if went == "yes":
            self.could[n] = {True}
            self.events.append((n, True))
            if has_id:
                self.replies[n] = body, reply
                del self.unsettled[n]
        elif went == "no":
            self.could[n] = {False}
            self.unsettled.pop(n, None)
        return went

    def delete(self, client, judge, **more):
        there = [n for n, could in self.could.items() if could == {True}]
        if not there:
            return "yes"
        n = self.rng.choice(there)
        self.doomed.add(n)
        self.replies.pop(n, None)
        self.could[n] = {True, False}
        went, _ = judge(client, self.body("update Counter set total = total - $amount where name = 'all'; delete from Entry where writer = $w and number = $n",
                                          {"w": self.number, "n": n, "amount": self.amounts[n]}, **more), self.database)
        if went == "yes":
            self.could[n] = {False}
            self.events.append((n, False))
        elif went == "no":
            self.could[n] = {True}
        return went

    def there(self, client):
        rows = client.ask("select number, part from Entry where writer = $w", {"w": self.number}, database=self.database)["rows"]
        return collections.Counter(map(tuple, rows))

    def look(self, client):
        for n in {n for n, _ in self.there(client)}:
            self.shown.add(n)

    def check(self, client):
        """Compares what's there with every answer so far. Gives back the saved writes that are gone, for whoever may forgive that."""
        there = self.there(client)
        for n in {n for n, _ in there} - self.could.keys():
            raise Bad(f"{self.database}, writer {self.number}: write {n} was never sent, and it's there")
        lost = []
        for n, could in self.could.items():
            parts = there[n, 1], there[n, 2]
            need(parts in ((0, 0), (1, 1)), f"{self.database}, writer {self.number}, write {n}: its two rows are there {parts} times")
            is_there = parts == (1, 1)
            if is_there not in could:
                need(not is_there, f"{self.database}, writer {self.number}, write {n} was refused or deleted, and it's there")
                lost.append(n)
        lost += [n for n in self.shown - self.doomed if not there[n, 1] and n not in lost]
        return lost

    def lost_at_the_end(self, client):
        """For a disk that lied. How many of the last saves are gone, if what's there is how it was at some earlier moment."""
        there, sure = self.there(client), {n for n, _ in self.events}
        need(all(there[n, 1] == there[n, 2] <= 1 for n, _ in there), f"{self.database}, writer {self.number}: there are half writes: {there}")
        there = {n for n, _ in there}
        need(there <= self.could.keys(), f"{self.database}, writer {self.number}: there are writes that nobody sent: {there - self.could.keys()}")
        wrong = {n for n in there - sure if True not in self.could[n]}
        need(not wrong, f"{self.database}, writer {self.number}: writes {wrong} were refused, and they're there")
        unsure = {n for n, could in self.could.items() if len(could) > 1}
        for gone in range(len(self.events) + 1):
            then = set()
            for n, is_added in self.events[:len(self.events) - gone]:
                then = then | {n} if is_added else then - {n}
            if then - unsure == (there & sure) - unsure:
                return gone
        raise Bad(f"{self.database}, writer {self.number}: there are writes {sorted(there)}, and it was never like that. In order: {self.events}")

    def settle(self, client, judge):
        """Sends everything again that has an ID. What had no answer has to be there once after that, and the rest gets its first reply."""
        for n, body in list(self.unsettled.items()):
            went, _ = judge(client, body, self.database)
            need(went == "yes", f"{self.database}, writer {self.number}, write {n}: sent again with its ID on a healthy disk, and it was {went}")
            self.could[n] = {True}
            del self.unsettled[n]
        for n, (body, first) in list(self.replies.items())[-3:]:
            went, reply = judge(client, body, self.database)
            need((went, reply) == ("yes", first), f"{self.database}, writer {self.number}, write {n}: first {first!r}, and now {went} {reply!r}")


def check_total(client, database):
    ((total, added, n),) = client.ask("select total, sum(amount from entries) as added, count(entries) as n from Counter", database=database)["rows"]
    need(total == (added or 0) and n % 2 == 0, f"{database}: the total is {total}, and its {n} rows add up to {added}")


class Names:
    """Someone who makes and removes roles and databases, and every state that the answers so far leave possible."""

    def __init__(self, roles, databases, rng):
        self.could, self.rng = {(frozenset(roles), frozenset(databases))}, rng
        self.ever = set(self.could)
        self.rows = {}   # what's in each database that was made here
        self.story = []

    def change(self, client, judge, action, name):
        place = 0 if "role" in action else 1
        makes = action.startswith("create")
        def after(state):
            new = set(state[place]) | {name} if makes else set(state[place]) - {name}
            return tuple(frozenset(new) if i == place else s for i, s in enumerate(state))
        would = {after(s) for s in self.could if (name in s[place]) != makes}
        body = json.dumps({"action": action, "database" if place else "role": name})
        # Until there's an answer, it could be either.
        before, self.could = self.could, self.could | would
        self.ever |= would
        went, code = judge(client, body, None)
        self.story.append(f"{action} {name}: {went} {code if went != 'yes' else ''}")
        if went == "yes":
            need(would, f"it said that this worked, and that can't be: {self.story[-8:]}")
            self.could = would
        elif went == "no" and code in ("name_taken", "unknown_role", "unknown_database"):
            self.could = {s for s in before if (name in s[place]) == makes}
            need(self.could, f"it said {code}, and that can't be: {self.story[-8:]}")
        elif went == "no":
            self.could = before
        return went

    def look(self, client):
        roles = frozenset(r["name"] for r in client.manage("list_roles")["roles"])
        databases = frozenset(client.manage("list_databases")["databases"])
        return roles, databases


# One case

class Case:
    """A server on pretend disks, from its first start to the last look at its files."""

    def __init__(self, kit, split, kind, number, rng, log_mb=1):
        self.kit, self.split, self.kind, self.rng, self.number = kit, split, kind, rng, number
        self.folder = Path(tempfile.mkdtemp(prefix=f"{kind}-{number}-", dir=kit.base))
        self.root, self.journal = self.folder / "disks", self.folder / "journal"
        template, passwords, self.roles = kit.templates["young" if kind == "full" and split == "users | databases" else split]
        copy_files(template, self.root)
        self.disks = Disks(self.folder / "control", split)
        self.server = Real(kit.program, there=(self.root, passwords), cache_mb=8, log_mb=log_mb)
        self.is_young = len(self.roles) == 200
        self.server.env = kit.env(self.folder)
        self.server.folder = self.folder  # for what it says, which isn't on any of the disks
        self.counts = collections.Counter()  # what the answers were
        self.found = collections.Counter()   # what happened, for the last lines
        self.story = []
        self.problems = []
        self.is_over = threading.Event()
        self.limit = 0       # in milliseconds, or 0 for the server's own
        self.forgives = None # which disk lied
        self.may_say_maybe = kind != "full"
        self.writers = [Writer("shop", 1, random.Random(rng.random())), Writer("shop", 2, random.Random(rng.random()))]
        self.others = Writer("other", 9, random.Random(rng.random()))
        self.names = Names(self.roles, ("shop", "other"), random.Random(rng.random()))
        self.longest = self.looks = self.cautious = 0
        self.back = [0, 0, 0]  # what a power cut gave back of each disk's room
        self.late = []       # answers that came long after their time limit, while a disk was hanging
        self.has_hung = self.is_fine = False

    def note(self, what):
        self.story.append(what)

    def problem(self, what):
        self.problems.append(what)
        self.is_over.set()

    # Asking

    def judge(self, client, body, database):
        """Sends a write, and says "yes" with the reply, "no" with the code, or "maybe". It also looks at whether `maybe_done` was right."""
        disks = self.disks
        before = disks[1].log_writes + disks[2].log_writes
        started = time.monotonic()
        try:
            status, got = client.post("/manage" if database is None else "/query", body)
        except GONE as e:
            client.close()
            if isinstance(e, TimeoutError) and self.server.alive():
                self.problem(f"no answer in {time.monotonic() - started:.0f} s: {e}")
            self.counts["no answer"] += 1
            return "maybe", None
        is_late = self.took(started, database)
        if got.endswith(b'"complete":true}'):
            self.counts["saved"] += 1
            return "yes", got
        error = json.loads(got)["error"]
        # A write that's being saved waits for the disk without end, and that's known. One that's still waiting for its turn mustn't.
        if is_late and error["code"] == "out_of_time":
            self.problem(f"a write with a limit of {self.limit} ms took {time.monotonic() - started:.1f} s to say {error}")
        self.counts[error["code"] + (", maybe" if error["maybe_done"] else "")] += 1
        if database == "other" and error["code"] != "stopping":
            self.problem(f"the database on the good disk said {error}")
        if not disks.struck() and not self.disks.all.stop_at and not self.disks.all.stop_both and error["code"] not in ("name_taken", "unknown_role", "unknown_database", "stopping"):
            self.problem(f"nothing had failed yet, and it said {error}")
        if error["maybe_done"]:
            if not self.may_say_maybe:
                self.problem(f"the disk was only full, and it said {error}")
            elif not disks.struck():
                self.problem(f"nothing had failed yet, and it said {error}")
            elif disks[1].log_writes + disks[2].log_writes == before:
                # A write that was still waiting for its turn when the disk failed or hung gets this too, though it surely wasn't saved.
                # That's known.
                if max(disks[1].last_hit, disks[2].last_hit) < started - 0.2 and not disks[1].hanging and not disks[2].hanging:
                    self.problem(f"nothing failed during this write, and nothing of it had reached the log, and it said {error}")
                self.cautious += 1
        return ("maybe" if error["maybe_done"] else "no"), error["code"]

    def took(self, started, database):
        took = time.monotonic() - started
        self.longest = max(self.longest, took)
        is_late = self.has_hung and database not in ("other", None) and self.limit and took > self.limit / 1000 + SLACK
        if is_late:
            self.late.append(took)
        # This machine can stand still for seconds. The disk hangs for less than this, so whoever waits for it is found too.
        if database == "other" and took > self.kit.patience:
            self.problem(f"the database on the good disk took {took:.1f} s to answer")
        return is_late

    # Work

    def run(self, sizes, until=20, tries=40):
        """A few clients at once, until each has done what it wanted or the server is gone."""
        self.is_over.clear()
        works = [(self.write, self.writers[0], sizes, tries), (self.write, self.writers[1], sizes, tries)] if self.split == "log | data" else [
            (self.write, self.writers[0], sizes, tries), (self.manage,)]
        beside = [threading.Thread(target=self.guard, args=(what,)) for what in (self.stand_by, self.watch)]
        threads = [threading.Thread(target=self.guard, args=work) for work in works]
        for t in beside + threads:
            t.start()
        for t in threads:
            t.join(until + 60)
        self.is_over.set()
        for t in beside:
            t.join(60)
        need(not any(t.is_alive() for t in beside + threads), "a client is still waiting after more than a minute")
        if self.problems:
            raise Bad(self.problems[0])

    def guard(self, what, *given):
        client = self.server.client()
        try:
            what(client, *given)
        except GONE:
            pass
        except Refused as e:
            if e.code not in ("stopping", "database_unavailable", "not_saved"):
                self.problem(f"{what.__name__}: {e}")
        except Bad as e:
            self.problem(str(e))
        except Exception:  # A check that crashes mustn't look like one that passed.
            self.problem(traceback.format_exc()[-900:])
        finally:
            client.close()

    def asks(self):
        return {"time_limit_ms": self.limit} if self.limit else {}

    def is_going(self):
        return self.server.alive() and not self.is_over.is_set()

    def write(self, client, writer, sizes, most):
        tries = 0
        for i, size in enumerate(sizes):
            while self.is_going() and tries < len(sizes) + most:
                tries += 1
                went = writer.delete(client, self.judge, **self.asks()) if size == 0 else writer.add(client, size, self.judge, i % 2 == 0, **self.asks())
                if went == "yes" or not self.is_going():
                    break
                time.sleep(0.02)

    def manage(self, client):
        """Each save writes all of the users or all of the list, so a few of these are enough for the small database to tidy up."""
        for i in range(5):
            for action, name in ((("create_role", f"role {i}"), ("create_database", f"new {i}"), ("remove_role", f"role {i}"), ("remove_database", f"new {i - 1}"))):
                if name == "new -1" or not self.is_going():
                    continue
                for n in range(10 if self.is_young else 0):
                    self.names.change(client, self.judge, "remove_role" if n % 2 else "create_role", "short")
                went = self.names.change(client, self.judge, action, name)
                if went == "yes" and action == "create_database":
                    rows = self.names.rows[name] = Writer(name, 3, random.Random(i))
                    if self.judge(client, rows.body(STRUCTURE, {}), name)[0] == "yes":
                        rows.has_tables = True
                        rows.add(client, 100, self.judge, True, **self.asks())
                if went != "yes":
                    time.sleep(0.02)

    def stand_by(self, client):
        """Uses the database on the good disk, which has to work all along, and asks whether the server is up."""
        plain = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=30)
        while self.is_going():
            started = time.monotonic()
            plain.request("GET", "/health")
            answer = plain.getresponse()
            got = answer.read()
            if answer.status != 200:
                self.problem(f"/health said {answer.status} {got}")
            went = self.others.add(client, 10, self.judge, False)
            if went == "yes":
                self.others.look(client)
                self.counts["the other database worked"] += 1
            self.took(started, "other")
            time.sleep(0.01)

    def watch(self, client):
        """Looks at what the others write, and remembers it."""
        while self.is_going():
            try:
                for writer in self.writers:
                    writer.look(client)
            except Refused as e:
                # If what was written is gone from memory, a reader can find the old page. It says so, and that's not a wrong answer.
                if e.code != "database_unavailable" and not (e.code == "damaged_page" and self.disks.struck(LOSE)):
                    raise
            time.sleep(0.01)

    # Ending, and starting again

    def kill(self):
        if self.server.alive():
            self.server.stop(signal.SIGKILL)
        self.note("killed")

    def cut(self, hows, lies=()):
        """The power goes. The server has ended already. A full disk gets back what files had grown by, if it lost that."""
        before = self.used()
        gone = cut_power(self.journal, self.root, self.disks, hows, self.rng, lies)
        self.back = [max(0, a - b) for a, b in zip(before, self.used())]
        for d, back in zip(self.disks.disks, self.back):
            d.room += back if d.fault == FULL else 0
        for f in self.folder.glob("journal*"):
            if self.kit.keep:
                f.rename(self.folder / f"before the power went, {len(self.story)}, {f.name}")
            else:
                f.unlink()
        self.note(f"the power went, and the disks lost {hows[1]} and {hows[2]} of what wasn't safe: {gone[1]} and {gone[2]} pieces")
        return gone

    def used(self):
        """How many bytes the files on each disk have."""
        used = [0, 0, 0]
        for folder, _, names in os.walk(self.root):
            for name in names:
                path = os.path.join(folder, name)
                used[self.disks.of(os.path.relpath(path, self.root))] += 0 if os.path.islink(path) else os.path.getsize(path)
        return used

    def end(self, hows):
        """`None` is only a kill. If a file system gave up, only a new start of the computer brings it back."""
        self.kill()
        is_dead = any(self.disks[i].fault == DEAD for i in (1, 2))
        self.disks.mend()
        if hows or is_dead:
            self.cut(hows or ("some",) * 3)

    def put_aside(self):
        """Keeps what the ending left, so that the power can go in more than one way."""
        (self.folder / "aside").mkdir()
        for f in (self.root, *self.folder.glob("journal*")):
            f.rename(self.folder / "aside" / f.name)
        self.aside = copy.deepcopy((self.writers, self.others, self.names)), list(self.story)

    def bring_back(self):
        shutil.rmtree(self.root, ignore_errors=True)
        for f in self.folder.glob("journal*"):
            f.unlink()
        for f in (self.folder / "aside").iterdir():
            copy_files(f, self.folder / f.name)
        (self.writers, self.others, self.names), self.story = copy.deepcopy(self.aside[0]), list(self.aside[1])

    def start(self):
        self.disks.forget()
        self.server.start()
        for d in self.disks.disks:
            d.steps = d.flushes = d.log_writes = 0

    def break_after(self, steps, i, fault, **how):
        self.disks.break_it(i, fault, start=self.disks.all.step + steps, **how)

    def start_and_stop_at(self, step, disk=0):
        """Starts it, to be killed `step` steps into opening, or that many steps on one disk. Gives back whether it got that far, because it
        can be open before that."""
        self.disks.forget()
        if disk:
            self.disks[disk].steps = 0
            self.disks.all.stop_disk, self.disks.all.stop_disk_at = disk, step
        else:
            self.disks.all.stop_at = (plug.steps(self.journal) if self.journal.exists() else 0) + step
        self.server.begin()
        until = time.monotonic() + 60
        while self.server.alive() and time.monotonic() < until and not self.server.find_port():
            time.sleep(0.003)
        if self.server.alive():
            self.kill()
            return False
        code = self.server.process.returncode
        need(code == -signal.SIGKILL, f"it ended with {code} while it was opening: {self.server.log()[-400:]}")
        self.note(f"started again, and killed at step {step} of opening" + (f" on {SPLITS[self.split]['names'][disk - 1]}" if disk else ""))
        return True

    # Looking

    def look(self):
        """Starts it on healthy disks, and compares everything with what was promised. Gives back whether it's all there, or how it
        refused, or what's quietly missing."""
        self.disks.mend()
        try:
            self.start()
        except SystemExit:
            said = self.server.log()
            need(self.forgives is not None and not self.server.alive() and self.server.process.returncode == 1 and "trap" not in said, f"it doesn't start: {said[-600:]}")
            self.note(f"it refused: {said[-200:]}")
            return "refused"
        try:
            return self.look_inside()
        finally:
            self.server.process.poll()

    def look_inside(self):
        c = self.server.client()
        state = self.names.look(c)
        missing = []
        if state not in self.names.could:
            could = [(sorted(r - set(self.roles)), sorted(d)) for r, d in self.names.could]
            need(self.forgives is not None, f"there are {sorted(state[0] - set(self.roles))} and {sorted(state[1])}, and that can't be. "
                 f"It could be {could}. The story: {self.names.story[-12:]}")
            need(state in self.names.ever, f"the roles and databases were never like this: {state}")
            missing.append("the last changes to users and databases")
        refused = False
        for name in sorted(state[1]):
            writers = self.writers if name == "shop" else [self.others] if name == "other" else [self.names.rows[name]] if name in self.names.rows else []
            try:
                if writers and getattr(writers[0], "has_tables", name in ("shop", "other")):
                    gone = [w.lost_at_the_end(c) if self.forgives is not None else w.check(c) for w in writers]
                    check_total(c, name)
                    if any(gone):
                        need(self.forgives is not None, f"{name}: writes {gone} of its writers were saved or shown, and they're gone")
                        missing.append(f"the last saves of {'a new database' if name in self.names.rows else name}")
                        continue
                    for w in writers:
                        w.settle(c, self.judge)
                        w.add(c, 10, self.judge, True)
                        need(not w.check(c), f"{name}: writes were lost while it was running")
                    check_total(c, name)
                else:
                    self.looks += 1
                    c.ask(f"create table Look{self.looks} (n int unique); insert into Look{self.looks} set n = 7", database=name)
                    need(c.ask(f"select n from Look{self.looks}", database=name)["rows"] == [[7]], f"{name} doesn't work")
            except Refused as e:
                if e.code == "unknown_table" and self.forgives == 2 and name in self.names.rows:
                    # Its first save made the tables, and that was one of the last things the disk lied about.
                    missing.append("the last saves of a new database")
                    continue
                need(self.forgives is not None and e.code == "database_unavailable", f"{name}: {e}")
                self.note(f"{name} refused: {e}")
                refused = True
        if self.split == "users | databases" and not missing and not refused:
            for action in ("create_database", "remove_database"):
                need(self.names.change(c, self.judge, action, "after") == "yes", f"after all that, {self.names.story[-1]}")
        c.close()
        code = self.server.stop()
        need(code == 0 and self.server.log().endswith("Stopped\n"), f"it didn't stop: {code}, {self.server.log()[-300:]}")
        if self.forgives is None:
            need(not self.server.odd_lines(), f"on healthy disks it said {self.server.odd_lines()}")
        if refused:
            return "refused"
        # After a lie there can be folders that nobody knows, and the server has to say so. They needn't be whole.
        unknown = re.search(r"on the server's list: ([\d, ]+)", self.server.log())
        self.check_files(unknown[1].split(", ") if unknown else [])
        return f"quietly without {' and '.join(sorted(set(missing)))}" if missing else "all there"

    def why(self):
        """Why the server refused, in its own words. The numbers are left out, so that the same reasons can be counted."""
        said = self.server.log()
        found = re.search(r"can't be opened: (.+?)(?:\. |\.?\n)", said) or re.search(r"([^\n]+)\n*$", said)
        return ", because " + re.sub(r"\d+", "N", found[1].replace(str(self.folder), "")) if found else ", and didn't say why"

    def broken_files(self):
        """What's wrong with the files of the users and of `shop`, before the server has opened them. Python looks, and not Blood."""
        found = []
        for name in ("users", "databases/1"):
            try:
                self.kit.reader.read_database(str(self.root / "data" / name))
            except AssertionError as e:
                found.append(f"{name}: {e}")
        return found

    def check_files(self, unknown):
        data = self.root / "data"
        databases = [p for p in (data / "databases").iterdir() if p.name not in unknown]
        for folder in [data / "users", *databases]:
            try:
                self.kit.reader.read_database(str(folder))
            except AssertionError as e:
                raise Bad(f"the pages or the log of {folder.name} are wrong: {e}") from None
        with self.kit.checker() as ask:
            for folder in databases:
                # Opening it changes the files, and nothing would know of that if the power goes later. So this gets a copy.
                mine = self.folder / "copy"
                subprocess.run(["cp", "-rL", "--reflink=auto", "--sparse=always", folder, mine], check=True)
                went, found = ask("Open", folder=str(mine), make=False, log_limit=None)
                need(went == "Fine", f"tables_check can't open {folder.name}: {found}")
                ask("Start")
                rows = ask("Check")[1]
                ask("End")
                pages = ask("Check")[1]
                ask("Close")
                shutil.rmtree(mine)
                need(rows == {"all": []} and pages == {"all": []}, f"the full check of {folder.name} says {rows} and {pages}")

    def restarted(self, is_so):
        """Whether whoever starts the server says that the computer was restarted. It needn't be said, even if it's true."""
        self.server.settings.pop("machine_restarted", None)
        if is_so:
            self.server.settings["machine_restarted"] = "yes"

    def last_lines(self):
        lines = [line for line in self.server.log().splitlines() if " code=ok " not in line] if self.server.process else []
        return "".join("\n           " + line[:400] for line in lines[-6:])

    def strikes(self):
        """Notes which disks have failed by now, for the count at the end."""
        for i, name in enumerate(SPLITS[self.split]["names"], 1):
            if self.disks[i].struck:
                self.found[f"{name} had {FAULTS[self.disks[i].fault] if self.disks[i].fault else 'a fault'}"] += 1
                self.note(f"{name} had {FAULTS[self.disks[i].fault]} at step {self.disks[i].struck}")

    def look_while_full(self):
        """Opens it while the disks are still full. Everything has to be there to read."""
        self.start()
        client = self.server.client()
        for writers, name in ((self.writers, "shop"), ([self.others], "other")):
            for w in writers:
                need(not w.check(client), f"{name}, opened on a full disk: writes are gone")
        need(self.names.look(client) in self.names.could, "opened on a full disk, the users or the databases are wrong")
        client.close()
        self.kill()

    def close(self):
        self.server.__exit__()
        if self.is_fine or not self.kit.keep:
            shutil.rmtree(self.folder, ignore_errors=True)
        else:
            shutil.move(self.folder, self.kit.keep)


def copy_files(a, b):
    subprocess.run(["cp", "-a", "--reflink=auto", "--sparse=always", a, b], check=True)


class Kit:
    """What every case uses."""

    def __init__(self, base, program, tables_check):
        self.base, self.program, self.tables_check = base, program, tables_check
        self.endings, self.patience, self.keep = 2, 8, None
        self.library = base / "libdisks.so"
        subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-o", self.library, Path(__file__).with_name("disks.c"), "-ldl"], check=True)
        spec = importlib.util.spec_from_file_location("store_kill", WORKSPACE / "hemolith/store/checks/kill.py")
        self.reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.reader)
        self.checkers, self.lock = [], threading.Lock()
        with ThreadPoolExecutor(3) as pool:
            self.templates = dict(zip((*SPLITS, "young"), pool.map(self.make_template, (*SPLITS, "users | databases"), (0, 1000, 200))))

    def env(self, folder):
        return {"LD_PRELOAD": str(self.library), "DISKS_ROOT": str(folder / "disks"), "DISKS_JOURNAL": str(folder / "journal"), "DISKS_CONTROL": str(folder / "control"),
                **({"DISKS_REALLY": "1"} if os.environ.get("DISKS_REALLY") else {})}

    def checker(self):
        """A program that opens one database after another and checks all of it. Starting one takes longer than a check."""
        @contextlib.contextmanager
        def borrow():
            with self.lock:
                p = self.checkers.pop() if self.checkers else None
            p = p or Program(str(self.tables_check), "stored", 1)
            try:
                yield p.ask
            except (Crashed, Bad):
                p.process.kill()
                raise
            with self.lock:
                self.checkers.append(p)
        return borrow()

    def close(self):
        for p in self.checkers:
            p.process.kill()
            p.close()

    def make_template(self, split, how_many):
        """A server's folder with two databases that have some rows in them. Nothing here fails, and it goes through the library so that a
        slow machine doesn't hold it up."""
        folder = self.base / f"template of {split.split()[0]} with {how_many} roles"
        (folder / "disks").mkdir(parents=True)
        Disks(folder / "control", split)
        env, data = {**os.environ, **self.env(folder)}, folder / "disks/data"

        def command(*words):
            ran = subprocess.run([self.program, *words], env=env, capture_output=True, text=True, timeout=120)
            need(ran.returncode == 0, f"{words}: {ran.stderr}")
            return ran.stdout.strip()
        passwords = {"ann": command("setup", data, "ann")}
        for name in ("shop", "other"):
            command("create-database", data, name)
        server = Real(self.program, there=(folder / "disks", passwords), cache_mb=8)
        server.env = self.env(folder)
        roles = []
        with server:
            server.start()
            c = server.client()
            for name in ("shop", "other"):
                c.ask(STRUCTURE, database=name)
            # Every save writes all of the users. With 1000 long names that's about 140 KB, so a few of them are enough for a tidy-up. But by
            # then the log's files have all the room they'll ever need, and a full disk is no trouble. With 200 they still have to grow.
            for i in range(how_many):
                roles.append(f"{i:03}" + "r" * 125)
                c.manage("create_role", role=roles[-1])
            c.close()
            need(server.stop() == 0, "the template didn't stop")
        if split == "log | data":
            far = folder / "disks/far/1"
            far.mkdir(parents=True)
            for name in ("log0", "log1"):
                (data / "databases/1" / name).rename(far / name)
                (data / "databases/1" / name).symlink_to(f"../../../far/1/{name}")
        for f in (folder / "disks").glob("log*"):
            f.unlink()
        return folder / "disks", passwords, roles


# The seven cases. Each gets a number that picks the step, and gives back what happened.

SMALL = (10, 100_000, 10, 100_000, 100_000, 10, 100_000, 0, 100_000, 10, 0, 10)
# The files start with 16 MB, and these need more than that.
BIG = (10, 950_000, 950_000, 950_000, 0, 950_000, 950_000, 10, 950_000, 0, 10, 10)


def case_power(kit, split, number, step, rng):
    with ready(kit, split, "power", number, rng) as c:
        c.start()
        if number % 3:
            c.disks.all.stop_at = c.disks.all.step + step
        else:
            # The moment when each disk has something to lose is short, and just any step seldom hits it.
            c.disks.all.stop_both = c.disks.all.step + step // 2
        c.run(SMALL)
        at = c.disks.all.stopped_disk if not c.server.alive() else None
        c.kill()
        c.put_aside()
        ends = [("all", "none"), ("none", "all"), ("some", "some"), (rng.choice(HOWS), rng.choice(HOWS))]
        for one, two in rng.sample(ends, kit.endings):
            c.bring_back()
            gone = c.cut((rng.choice(HOWS), one, two))
            c.restarted(rng.random() < 0.5)
            need(c.look() == "all there", "it isn't all there")
            c.found["power cuts"] += 1
            c.found["that took something from each of the two"] += bool(gone[1] and gone[2])
        c.found[f"killed at a step of {SPLITS[split]['names'][at - 1]}" if at else "killed at a step of the good disk" if at == 0 else "killed after the last step"] += 1
        return c


def after_faults(c, rng, extra=0):
    """The server has ended after something failed. Looks at what a kill leaves, and in another copy at what a power cut does."""
    c.put_aside()
    # If a file system gave up, there's no going on without a new start of the computer.
    is_dead = any(c.disks[i].fault == DEAD for i in (1, 2))
    c.disks.mend()
    for power in (True,) if is_dead else (True, False):
        c.bring_back()
        if power:
            c.cut(("some", rng.choice(HOWS), rng.choice(HOWS)))
        c.restarted(power and rng.random() < 0.5)
        need(c.look() == "all there", "it isn't all there")
        c.found["power cuts" if power else "kills"] += 1
        if not power:
            # After a kill, Linux still shows what never got to the disk. Now that goes as well.
            c.cut(("all",) * 3)
            c.restarted(False)
            need(c.look() == "all there", "it isn't all there after the power went as well")
            c.found["power cuts after a kill and a new start"] += 1


def case_flush(kit, split, number, step, rng):
    with ready(kit, split, "flush", number, rng) as c:
        disk = 1 + number % 2
        c.start()
        c.disks.all.stop_after = rng.choice((0, 1, 1, 2, 2, 3, 4, 5, 7, 10, 15, 25))
        c.break_after(step, disk, rng.choice((FAIL, FAIL, LOSE)), times=rng.choice((1, 1, 1, 2)))
        c.run(SMALL)
        c.strikes()
        c.kill()
        after_faults(c, rng)
        return c


def case_together(kit, split, number, step, rng):
    with ready(kit, split, "together", number, rng) as c:
        c.start()
        first = 1 + number % 2
        gap = rng.choice((0, 0, 1, 2, 3, 5))
        c.break_after(step, first, rng.choice((FAIL, LOSE, DEAD)))
        c.break_after(step + gap, 3 - first, rng.choice((FAIL, LOSE, DEAD)))
        c.disks.all.stop_after = rng.choice((0, 0, 3, 6, 12, 25))
        c.run(SMALL, tries=12)
        c.strikes()
        c.found["both struck"] += bool(c.disks[1].struck and c.disks[2].struck)
        c.kill()
        after_faults(c, rng)
        return c


def case_lied(kit, split, number, step, rng):
    with ready(kit, split, "lied", number, rng) as c:
        c.start()
        c.disks.all.stop_at = c.disks.all.step + step
        c.run(SMALL)
        c.kill()
        c.put_aside()
        for disk in (1, 2):
            for count in rng.sample((1, 2, 3, 5, 9), kit.endings):
                c.bring_back()
                c.forgives = disk
                hows = ["none"] * 3
                hows[disk] = rng.choice(("all", "all", "some"))
                lies = lie(c.journal, c.root, c.disks, disk, count)
                gone = c.cut(hows, lies)
                c.restarted(rng.random() < 0.5)
                broken = c.broken_files()
                went = c.look()
                name = SPLITS[split]["names"][disk - 1]
                # The log's last saves are the one thing that nothing else knows about. The data file only has what the log had first.
                need(not (went.startswith("quietly") and split == "log | data" and disk == 2), f"{name} lied about {len(lies)} flushes, and it opened {went}")
                need(not (split == "users | databases" and disk == 2 and "users" in went), f"{name} lied, and it opened {went}")
                # The other disk can know better. Then opening has to refuse, and this reads the files without Blood to find out.
                need(not (went.startswith("quietly") and broken), f"{name} lied, and it opened {went}, though the files say that something's gone: {broken}")
                c.found[f"{name} lied: {went if gone[disk] else 'nothing was lost'}{c.why() if went == 'refused' else ''}"] += 1
                if went.startswith("quietly"):
                    c.found[f"{name} lied: quiet, with {'something' if c.server.odd_lines() else 'nothing'} in the server's log"] += 1
        return c


def case_full(kit, split, number, step, rng):
    # In the first split nothing has to grow until there's more than 16 MB.
    with ready(kit, split, "full", number, rng, log_mb=64 if split == "log | data" else 1) as c:
        c.start()
        which = ((1,), (2,), (1, 2))[number % 3]
        for i in which:
            c.break_after(step, i, FULL, room=rng.choice((0, 0, 5_000, 1_000_000, 9_000_000)))
        c.run(BIG if split == "log | data" else SMALL, tries=30)
        c.strikes()
        if number % 2:
            # Room again, and it has to notice by itself.
            c.disks.mend()
            client = c.server.client()
            until = time.monotonic() + 15
            while c.writers[0].add(client, 900_000, c.judge, True) != "yes":
                need(time.monotonic() < until, "there has been room for 15 seconds, and it still refuses a write")
                time.sleep(0.1)
            while c.names.change(client, c.judge, "create_role", "roomy") != "yes":
                need(time.monotonic() < until, f"there has been room for 15 seconds, and it still refuses a new role: {c.names.story[-1]}")
                time.sleep(0.1)
            c.found["there was room again"] += 1
        c.kill()
        for i in which:
            c.disks.break_it(i, FULL)
        for again in range(rng.choice((1, 1, 2, 8))):
            # Nothing may use up room, or anything else, each time it opens.
            if again:
                c.start_and_stop_at(rng.randrange(1, 30))
            else:
                c.cut(("some", rng.choice(HOWS), rng.choice(HOWS))) if rng.random() < 0.5 else None
                c.restarted(False)
        c.look_while_full()
        need(c.look() == "all there", "it isn't all there")
        c.found["opened while it was full"] += 1
        return c


def case_hangs(kit, split, number, step, rng):
    with ready(kit, split, "hangs", number, rng) as c:
        c.limit = 1000
        c.start()
        which = ((1,), (2,), (1, 2))[number % 3]
        what = rng.choice((HANG_WRITE, HANG_FLUSH, HANG_FLUSH, HANG_WRITE | HANG_FLUSH | HANG_OPEN))
        for i in which:
            c.break_after(step, i, HANG, hangs=what)
        failed = []

        def work():
            try:
                c.run(SMALL, tries=12)
            except Bad as e:
                failed.append(e)
        clients = threading.Thread(target=work)
        clients.start()
        until = time.monotonic() + 15
        while clients.is_alive() and not c.disks[1].hanging and not c.disks[2].hanging and time.monotonic() < until:
            time.sleep(0.005)
        c.has_hung = True
        then = ("back", "killed", "SIGTERM")[number // 3 % 3]
        time.sleep(0.3 if then == "killed" else c.limit / 1000 + SLACK + 1)
        c.strikes()
        if then == "killed":
            c.kill()
        elif then == "SIGTERM":
            c.server.process.send_signal(signal.SIGTERM)
            time.sleep(0.5)
        c.disks.mend()
        clients.join(120)
        need(not clients.is_alive(), "the disk is back, and a client still waits")
        if failed:
            raise failed[0]
        if then == "SIGTERM":
            need(c.server.process.wait(30) == 0, f"the disk came back after SIGTERM, and it ended with {c.server.process.returncode}")
        c.found[f"then it was {then}" if then != "SIGTERM" else "then came SIGTERM"] += 1
        c.kill()
        after_faults(c, rng)
        return c


def case_again(kit, split, number, step, rng):
    with ready(kit, split, "again", number, rng) as c:
        before = ("power", "flush", "full", "flush")[number % 4]
        # Half the flushes that fail are the one after a new root. The next start then sees a root that never reached the disk, and it mustn't
        # use anything that an older one needs before its own root is safe. So the first kill comes about then, and the power always goes.
        is_root = number % 4 == 3
        c.start()
        if before == "power" and number % 8:
            c.disks.all.stop_at = c.disks.all.step + step
        elif before == "power":
            c.disks.all.stop_both = c.disks.all.step + step // 2
        elif before == "flush":
            c.disks.all.stop_after = rng.choice((1, 2, 3, 5, 10))
            if is_root:
                c.break_after(step, 2, FAIL, only_root=1)
            else:
                c.break_after(step, 1, rng.choice((FAIL, LOSE)))
        else:
            for i in (1, 2):
                c.break_after(step, i, FULL)
        c.run(SMALL)
        c.end(None if before == "flush" else ("some", rng.choice(HOWS), rng.choice(HOWS)))
        back = c.back
        c.put_aside()
        for _ in range(kit.endings):
            c.bring_back()
            if before == "full":
                for i in (1, 2):
                    c.disks.break_it(i, FULL, room=back[i])
            for again in range(rng.choice((1, 2, 2))):
                c.restarted(False)
                # Any step at all, or one of the few that opening makes on one of the two disks.
                is_aimed = is_root and not again
                disk = 2 if is_aimed else rng.choice((0, 1, 2, 2))
                c.found["killed while it opened"] += c.start_and_stop_at(rng.randrange(1, 10 if disk else 31), disk)
                if is_aimed or rng.random() < 0.7:
                    c.cut((rng.choice(HOWS), rng.choice(HOWS), rng.choice(("all", "some") if is_aimed else HOWS)))
                    c.found["and the power went"] += 1
            c.restarted(False)
            need(c.look() == "all there", "it isn't all there")
        c.found[f"after {'a power cut' if before == 'power' else 'a failed flush' if before == 'flush' else 'full disks'}"] += 1
        return c


# For each: how many a quick run does of each split, and the disks that have to have struck.
CASES = {"power": (case_power, 14), "flush": (case_flush, 14), "lied": (case_lied, 9), "full": (case_full, 12), "hangs": (case_hangs, 12), "again": (case_again, 12),
         "together": (case_together, 8)}
HAS_FAULTS = {"flush", "full", "hangs", "together"}
# What has to have happened at least once, or the run shows nothing about it.
MUST = {"power": ("that took something from each of the two",), "full": ("there was room again", "opened while it was full"),
        "hangs": ("then it was back", "then it was killed", "then came SIGTERM"), "again": ("killed while it opened", "and the power went"), "together": ("both struck",)}


@contextlib.contextmanager
def ready(kit, split, kind, number, rng, **settings):
    c = Case(kit, split, kind, number, rng, **settings)
    try:
        yield c
        c.is_fine = True
    except (Bad, Refused, Crashed, SystemExit, *GONE) as e:
        what = str(e) if isinstance(e, Bad) else f"{type(e).__name__} {e}"
        raise Bad(f"{what}\n         What happened: {'; '.join(c.story)}\n         The server's log ends with: {c.last_lines()}") from None
    finally:
        c.close()


def one(kit, split, kind, number, step, seed):
    rng = random.Random(f"{seed}/{split}/{kind}/{number}")
    try:
        return CASES[kind][0](kit, split, number, step, rng)
    except Exception as e:
        e.at = time.monotonic()
        raise


def measure(kit, split):
    """How many steps the work takes when nothing fails. A small database has to have tidied up in that time, or there's little to break."""
    with ready(kit, split, "measure", 0, random.Random(0)) as c:
        c.start()
        started = c.disks.all.step
        c.run(SMALL)
        steps = c.disks.all.step - started
        roots = collections.Counter()
        with open(c.journal, "rb") as f:
            for _, kind, path, offset, _, _, _ in plug.records(f):
                if path.endswith("/data") and offset < 9 * 8192 and kind in WRITES:
                    roots[c.disks.of(os.path.relpath(path, c.root))] += 1
        c.kill()
        need(c.look() == "all there", "nothing failed, and it isn't all there")
        return started, steps, roots


# What's known to be wrong. These don't fail the check, and they say so once it's no longer true.

def known_crowd(kit):
    """Whether writes to a database on a hanging disk can take every place that requests run in, so that nobody else gets one."""
    with ready(kit, "log | data", "known", 1, random.Random(1)) as c:
        c.server.settings["turn_wait_ms"] = 500
        c.start()
        c.disks.break_it(1, HANG, hangs=HANG_FLUSH)
        said = collections.Counter()

        def write(n):
            client = c.server.client()
            try:
                client.ask(ADD, {"w": 5, "n": n, "amount": 0, "pad": ""}, database="shop", time_limit_ms=500)
                said["saved"] += 1
            except Refused as e:
                said[e.code] += 1
            finally:
                client.close()
        threads = [threading.Thread(target=write, args=(n,)) for n in range(100)]
        for t in threads:
            t.start()
        time.sleep(2)
        client = c.server.client()
        try:
            client.ask("select count(*) as n from Entry", database="other")
            went = None
        except Refused as e:
            went = f"a read of a database on a good disk got {e.code}, because {100 - sum(said.values())} writes to one on a hanging disk hold every place"
        client.close()
        c.disks.mend()
        for t in threads:
            t.join(60)
        need(said["saved"] >= 1 and not any(t.is_alive() for t in threads), f"the disk is back, and the writes got {said}")
        return went, "a hanging disk doesn't stop the other databases, however many writes wait for it"


def known_links(kit):
    """Whether removing a database whose log is on another disk leaves that log there, and says nothing about it."""
    with ready(kit, "log | data", "known", 2, random.Random(1)) as c:
        c.start()
        client = c.server.client()
        c.writers[0].add(client, 10, c.judge, True)
        client.manage("remove_database", database="shop")
        client.close()
        until = time.monotonic() + 20
        while (c.root / "data/databases/1").exists() and time.monotonic() < until:
            time.sleep(0.05)
        need(not (c.root / "data/databases/1").exists(), f"the database's folder is still there: {c.server.odd_lines()}")
        time.sleep(1.5)
        left = sum(f.stat().st_size for f in (c.root / "far/1").iterdir())
        went = f"removing a database leaves {left / 1e6:.0f} MB of its log on the other disk, with rows in it, and says nothing" if left and not c.server.odd_lines() else None
        return went, "removing a database with its log on another disk leaves nothing there, or says so"


def known_kills(kit, number, data, log, what):
    """Whether being killed again and again at one moment of opening makes a database refuse and blame the disk, though nothing failed. It's
    after a new root is safe, and before the first block of the log says so."""
    with ready(kit, "log | data", "known", number, random.Random(1)) as c:
        c.start()
        c.kill()
        # Opening after a kill takes other steps than after a clean stop, so the second time says where that moment is.
        before = plug.steps(c.journal)
        c.start()
        client = c.server.client()
        c.writers[0].there(client)
        client.close()
        c.kill()
        with open(c.journal, "rb") as f:
            seen = [(n - before, kind, os.path.relpath(path, c.root), offset) for _, kind, path, offset, _, _, n in plug.records(f) if n > before]
        root = next(n for n, kind, path, offset in seen if kind in WRITES and path == data and offset < 9 * 8192)
        step = next(n for n, kind, path, _ in seen if n > root and kind in WRITES and path.startswith(log))
        try:
            for _ in range(8):
                need(c.start_and_stop_at(step), "it was open before it got to that moment")
            need(c.look() == "all there", "it isn't all there")
        except Bad as e:
            need("changes keep failing to reach the disk" in f"{e} {c.server.log()}", f"killed again and again at step {step} of opening: {e}")
            return f"after seven kills in a row at one moment of opening, {what} and blames the disk, and no disk had failed", None
        return None, f"being killed eight times at one moment of opening doesn't mean that {what}"


def known_kills_users(kit):
    return known_kills(kit, 3, "data/users/data", "data/users/log", "the server refuses to start")


def known_kills_shop(kit):
    return known_kills(kit, 4, "data/databases/1/data", "far/1/log", "the server refuses to open a database")


def known_start(kit):
    """Whether one database on a hanging disk stops the whole server from starting."""
    with ready(kit, "log | data", "known", 5, random.Random(1)) as c:
        c.disks.break_it(1, HANG, hangs=HANG_FLUSH)
        c.server.begin()
        until = time.monotonic() + c.kit.patience
        while not c.server.find_port() and time.monotonic() < until:
            need(c.server.alive(), f"it ended while a disk hung: {c.server.log()}")
            time.sleep(0.01)
        need(c.disks[1].hanging, "no disk hung while it started, so this shows nothing")
        is_up = c.server.find_port()
        if is_up:
            client = c.server.client()
            need(c.others.add(client, 10, c.judge, True) == "yes", "it started while a disk hung, and the database on the good disk doesn't work")
            client.close()
        c.kill()
        need(c.look() == "all there", "it isn't all there")
        return None if is_up else f"the server didn't listen after {c.kit.patience} s, because it opens every database first and one was on a hanging disk", (
            "the server starts while a database's disk hangs")


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="the server, or it's built first")
    options.add_argument("--tables-check", help="hemolith/tables-check, or it's built first")
    options.add_argument("--only", default="", help="only these kinds of case, such as power,flush")
    options.add_argument("--split", default="", help="only the split with this in its name")
    options.add_argument("--every", type=int, help="every Nth step of the work, for each case. 1 is all of them.")
    options.add_argument("--endings", type=int, default=2, help="how many ways the power goes at each step, up to 4")
    options.add_argument("--at-once", type=int, default=12)
    options.add_argument("--seed", type=int, default=1)
    options.add_argument("--one", type=int, help="only the case with this number, to see a problem again. It needs --only and --split too.")
    options.add_argument("--keep", help="a folder for the files of each case that finds a problem")
    given = options.parse_args()
    only = {k for k in given.only.split(",") if k}
    if only - CASES.keys() - {"known"}:
        options.error(f"the kinds are {', '.join(CASES)} and known")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    problems, began = 0, time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hemolith-both-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        base = Path(base).resolve()
        program = Path(given.program or build(into=base)).resolve()
        tables_check = Path(given.tables_check or build(into=base / "checker", entry="hemolith.tables_check.main")).resolve()
        kit = Kit(base, program, tables_check)
        kit.endings, kit.keep = given.endings, given.keep
        jobs = []
        for split in SPLITS:
            if given.split not in split:
                continue
            opening, steps, roots = measure(kit, split)
            print(f"{split}: opening takes {opening} steps and the work {steps}, with {sum(roots.values())} new roots", flush=True)
            for kind, (_, count) in CASES.items():
                if only and kind not in only:
                    continue
                every = given.every or max(1, steps // count)
                for number, step in enumerate(range(1 + given.seed % every, steps + 1, every)):
                    if given.one is None or number == given.one:
                        jobs.append((kind, split, number, pool.submit(one, kit, split, kind, number, step, given.seed)))
        checks = (known_crowd, known_links, known_kills_users, known_kills_shop, known_start)
        known = [pool.submit(check, kit) for check in checks if (not only or "known" in only) and given.split in "log | data"]
        found, tried, late, cautious = collections.defaultdict(collections.Counter), collections.Counter(), [], 0
        # If it's stopped, it still says what it did. `timeout` stops the programs that this uses too, so a case that breaks after that shows nothing.
        stopped, left = [], 0
        signal.signal(signal.SIGTERM, lambda *_: (stopped.append(time.monotonic()), [job.cancel() for *_, job in [*jobs, *((k,) for k in known)]]))
        for kind, split, number, job in jobs:
            tried[kind, split] += 1
            try:
                c = job.result()
                found[kind, split] += c.found
                late += c.late
                cautious += c.cautious
            except (Exception, CancelledError) as e:
                if isinstance(e, CancelledError) or stopped and e.at > stopped[0]:
                    left += 1
                    tried[kind, split] -= 1
                    continue
                problems += 1
                if problems <= 12:
                    what = f": {str(e)[:1800]}" if isinstance(e, Bad) else f" broke: {traceback.format_exc()[-1200:]}"
                    print(f"PROBLEM  {kind}, {split}, number {number}{what}", flush=True)
            if problems >= 12:
                for *_, other in jobs:
                    other.cancel()
                break
        for job in known:
            try:
                wrong, right = job.result()
                print(f"KNOWN    {wrong}" if wrong else f"This is right now, so take it off the list of known faults: {right}", flush=True)
            except CancelledError:
                left += 1
            except Bad as e:
                problems += not stopped
                left += bool(stopped)
                print(f"PROBLEM  {e}" if not stopped else "One of the known faults wasn't looked at.", flush=True)
        kit.close()
    is_whole = given.one is None and not problems and not left
    for (kind, split), n in tried.items():
        counts = found[kind, split]
        print(f"{kind}, {split}: {n} cases. " + ", ".join(f"{what}: {k}" for what, k in sorted(counts.items())))
        if not is_whole:
            continue
        for what in MUST.get(kind, ()):
            if not counts[what]:
                problems += 1
                print(f"PROBLEM  {kind}, {split}: this never happened, so the run shows nothing about it: {what}")
        for name in SPLITS[split]["names"] if kind in HAS_FAULTS else ():
            if not any(what.startswith(name) for what in counts):
                problems += 1
                print(f"PROBLEM  {kind}, {split}: nothing ever failed on {name}, so this shows nothing about it")
    if late:
        print(f"KNOWN    {len(late)} answers came more than {SLACK:.0f} s after their time limit, because a write waits for a hanging disk without end. The latest took {max(late):.1f} s.")
    if cautious:
        print(f"KNOWN    {cautious} writes heard that nobody knows whether they're saved, though nothing of them had reached the log when the disk failed or hung.")
    print(f"{sum(tried.values())} cases in {time.monotonic() - began:.0f} s, seed {given.seed}")
    if problems:
        sys.exit(f"{problems} problems")
    if left:
        sys.exit(f"Every promise was kept, but it was stopped with {left} cases to go")
    print("Every promise was kept.")


if __name__ == "__main__":
    main()
