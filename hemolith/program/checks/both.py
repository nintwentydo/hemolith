#!/usr/bin/env python3
"""Makes two disks fail at the same time under the real server, then starts it on healthy ones and checks everything it promised.

    python3 hemolith/program/checks/both.py [--program HEMOLITH] [--tables-check TABLES_CHECK] [--only WORDS] [--split WORDS]
                                            [--every N] [--endings N] [--at-once N] [--seed N] [--one NUMBER] [--keep FOLDER]

The disks are pretend. disks.c sits between the server and Linux, and says which file is on which. There are two ways to split:

  log | data            a database's log0 and log1 are links to files on another disk, and its data file stays
  users | databases     the server's own small database is on one disk, and the other databases are on the other

A third disk never fails. It has a database called `other`, and that one has to carry on whatever happens.

  power     The power goes at any step, and each disk loses its own part of what it hadn't flushed: all, none, some, or all but the newest.
  flush     A flush fails on one disk, and the server is killed a few steps later. Or it isn't, and has to open again and go on by itself.
  lied      One disk said that its last few flushes worked, and lost them when the power went. The other kept everything.
  full      One disk is full from any step on, or both are. Later there's room again. Or it's killed first, and has to open while full.
  hangs     A write, a flush or an open doesn't return until later. Or the server is killed or stopped meanwhile.
  again     It's killed, or the power goes, once or twice more at any step of opening again, after a power cut, a failed flush or a full disk.
  together  Both disks fail within a few steps of each other.

After each, this is what has to be true:

  - The server opens. Only a database whose own files lost something because of a lie may refuse, and then it says why. It can also open, and
    say `damaged_page` once it needs a page that's gone.
  - Every write that was answered as saved is there, whole, once, as it was sent. So is everything that anyone was shown. Nothing refused is
    there, nothing that nobody sent, and nothing that somebody saw to be deleted.
  - A write with `maybe_done` is there once or not at all, and sending it again with its ID settles it. That mark is only for when nobody
    can know. A full disk refuses before anything reaches the log, so there it's always wrong. Every other write with an ID is sent again later,
    and has to get its first answer without changing anything.
  - No folder of a database is without its data file. After a lie, one that was being made or removed can be left with files that have lost their
    start, if the server says so in its log.
  - The files pass a full check: every page, link and index, by `hemolith/tables-check`, and every page and log block by
    `hemolith/store/checks/kill.py`, which isn't written in Blood.
  - Meanwhile `other` and `/health` answered, also while a disk hung, and nobody waited much longer than their time limit.
  - The server only ever ended because this ended it.
  - Someone's links to another disk stay when their database is removed, and the log says so.
  - The server starts while one database's disk hangs, and the others work.
  - Being killed eight times in a row at one moment of opening does no harm.

Two things are known to be wrong, and don't fail this. It prints them after KNOWN, for as long as they're true:

  - A write that's being saved waits for a hanging disk without end.
  - A write whose save waited behind another one gets `maybe_done` if that one fails, though nothing of it had reached the log.

This can't show everything:

  - A lying disk can lose a block in the middle of the log, with good ones after it. This only reads up to the first bad one, so it doesn't notice
    if the server throws the rest away without a word.
  - A lie never takes back what a log file had grown by, because these runs are too short for that.
  - The steps of `full` are counted with less work than it does, so its last ones are never tried.
  - A file that's cut short and grows back after a power cut gets zeros, not what was there. The server only cuts off zeros, after a step that
    didn't fit on the disk. Files that move with changes that aren't flushed aren't followed either, and it never does that.
  - Reads and looking up files never hang, and killing the server works at once. With a real disk that hangs, Linux can hold on to it.

If something that has to happen hasn't, such as both disks failing within a few steps, it does up to three more rounds of that kind of case.

`--every 1` tries every step. `--one` runs one case again, with the number that a problem came with. CHECK_FOLDER says where the files go.
That can be in memory, because what a power cut takes comes from disks.c and not from a real disk. Count on 700 MB there for each case at once.
"""

import argparse
import collections
import contextlib
import copy
import http.client
import importlib.util
import itertools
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
import zlib
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path

import plug
from real import ANY_DISK, WORKSPACE, Incomplete, Real, Refused, build, uuid7

sys.path.insert(0, str(WORKSPACE / "hemolith/tables-check"))
from talk import Crashed, Program  # noqa: E402

SLACK = 2.0        # seconds past its time limit that an answer may come, because this machine can stand still for a moment
# What a server can say about a write when a disk is in trouble. Anything else is for something that these clients never do.
UP, PARTLY_UP = (200, b'{"status":"up"}'), (200, b'{"status":"partly_up"}')
TROUBLE = {"not_saved", "maybe_saved", "database_stopped", "database_unavailable", "disk_full", "out_of_time", "too_busy", "damaged_page"}
# The only ones that can leave a save in doubt. Everything else happens before anything of a write is saved, so it has to be sure.
IN_DOUBT = {"maybe_saved", "not_saved"}
# What it says about a name that's there already, or isn't.
NAMES = {"create_role": "name_taken", "create_database": "name_taken", "remove_role": "unknown_role", "remove_database": "unknown_database"}
GONE = (ConnectionError, http.client.HTTPException, Incomplete, TimeoutError, OSError)
FAILED = 8  # the one kind in the journal that plug.py doesn't know
NONE, FAIL, LOSE, DEAD, FULL, HANG = range(6)
FAULTS = ("nothing", "a failed flush", "a failed flush that loses what was in memory", "a dead disk", "a full disk", "a hanging disk")
HANG_WRITE, HANG_FLUSH, HANG_OPEN = 1, 2, 4
WRITES = (plug.WRITE, plug.ZEROS)  # over something, and over nothing but zeros
PAGE = 4096
HOWS = ("all", "none", "some", "older")  # with the last, only the newest write to each file got there, and nothing from before it
NUMBERS = {"shop": "1", "other": "2"}  # the folders of these databases. `Names` finds out about the ones that are made later.
# Where a data file has its roots. The page before that says what it is.
ROOTS = range(8192, 8 << 20)
# How a refusal says that something is gone or damaged. If the data file lost its newest root, the log is from a later start than that file knows of.
DAMAGE = re.compile(r"[Dd]amaged|is missing, it's from another database|doesn't have a finished database in it|BadRoot|doesn't go with the one called data")

SPLITS = {
    "log | data": {"names": ("the log's disk", "the data file's disk"), "paths": ((), ("far",), ("data/databases/1",)), "shop": (1, 2), "users": ()},
    "users | databases": {"names": ("the users' disk", "the databases' disk"), "paths": (("data/databases/2",), ("data/users",), ("data/databases",)), "shop": (2,), "users": (1,)},
}

STRUCTURE = """
create table Counter (name text unique, total int);
create table Entry (writer int, number int, part int, amount int, pad text, counter references Counter inverse entries);
insert into Counter set name = 'all', total = 0
"""
STRUCTURE_ROWS, ADD_ROWS = 1, 3  # how many rows these say they changed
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
    CONTROL = ("stop_at", "stop_after", "stop_both", "stop_disk", "stop_disk_at", "step", "stopped", "stopped_kind", "stopped_disk", *(f"log_writes_{i}" for i in range(32)), "past_linux")
    DISK = ("fault", "start", "times", "room", "hangs", "only_root", "steps", "flushes", "struck", "hits", "hanging", "last_hit")

    def __init__(self, path, split):
        texts = 8 * (len(self.CONTROL) + 3 * len(self.DISK))
        path.write_bytes(bytes(texts + 3 * 16 * 240))
        with open(path, "r+b") as f:
            self.memory = mmap.mmap(f.fileno(), 0)
        self.all = Fields(self.memory, 0, self.CONTROL)
        self.disks = [Fields(self.memory, 8 * (len(self.CONTROL) + i * len(self.DISK)), self.DISK) for i in range(3)]
        self.broke = [NONE] * 3  # the last fault that each was given, even if it's mended since
        self.put(SPLITS[split]["paths"])

    def put(self, paths):
        """What's on each disk. Only before the server starts."""
        self.paths, texts = paths, 8 * (len(self.CONTROL) + 3 * len(self.DISK))
        self.memory[texts:] = bytes(3 * 16 * 240)
        for d, names in enumerate(paths):
            for i, name in enumerate(names):
                struct.pack_into("240s", self.memory, texts + (d * 16 + i) * 240, name.encode())

    def __getitem__(self, i):
        return self.disks[i]

    def break_it(self, i, fault, start=0, times=1, room=0, hangs=0, only_root=0):
        """From this step on. The kind of fault goes in last, because the server looks at that first."""
        d = self.disks[i]
        d.start, d.times, d.room, d.hangs, d.only_root = start, times, room, hangs, only_root
        d.fault = self.broke[i] = fault

    def mend(self):
        for d in self.disks:
            d.fault = NONE

    def forget(self):
        """Before another start. What a fault did before doesn't count for the next one."""
        self.all.stop_at = self.all.stop_after = self.all.stop_both = self.all.stop_disk = self.all.stopped = 0
        for d in self.disks:
            d.struck = d.hits = d.hanging = 0

    def struck(self, which=(1, 2)):
        """The kinds of fault that have done something by now to any of these disks. What's mended since still counts."""
        return {self.disks[i].fault or self.broke[i] for i in which if self.disks[i].struck}

    def hanging(self, which=(1, 2)):
        return any(self.disks[i].hanging for i in which)

    def log_writes(self, number):
        """How often something was written to the log of a database, or to any that was made here if the number isn't known."""
        return sum(getattr(self.all, f"log_writes_{i}") for i in ([number] if number is not None else range(3, 32)))

    def of(self, name):
        """The same as `disk_of` in disks.c."""
        for d, names in enumerate(self.paths):
            if any(name == n or name.startswith(n + "/") for n in names):
                return d
        return 0


class Unsafe:
    """What of one file might not be on its disk."""

    def __init__(self, path, disk, owner):
        self.path, self.pages, self.sizes, self.at_least = path, collections.defaultdict(list), [], 0
        # A removed file is kept somewhere else, and still belongs to the disk where it was.
        self.disk, self.owner = disk, owner


def owner(path, root):
    """Whose file this is: `users`, the number of a database, or nobody's."""
    parts = os.path.relpath(path, root).split("/")
    if parts[:2] == ["data", "users"]:
        return "users"
    at = 2 if parts[:2] == ["data", "databases"] else 1 if parts[0] == "far" else len(parts)
    return parts[at] if at < len(parts) else ""


def read_unsafe(journal, root, disks, lies):
    """Follows the journal from its start, and gives back what a power cut could take: parts of files, and names in folders.

    plug.py thinks that a good flush saves everything before it. After a failed one that isn't so. Linux marks what it couldn't write
    as clean, and never writes it again unless somebody changes that page again. So a later flush looks fine and saves nothing of it.
    Every change has the place in the journal where it was made, and the place from where on a good flush saves it.

    `lies` has the last few flushes of a disk that were never done. The last thing it gives back is every change of a name, saved or not."""
    found, ids, names, kept_names, next_id = {}, {}, collections.defaultdict(list), collections.Counter(), 0
    renames = []
    good = collections.Counter()
    never = 1 << 62
    with open(journal, "rb") as f:
        for at, kind, path, offset, rest, length, _ in list(plug.records(f)):
            if path not in ids:
                next_id += 1
                ids[path], found[next_id] = next_id, Unsafe(path, disks.of(os.path.relpath(path, root)), owner(path, root))
            file = ids[path]
            u = found[file]
            if kind in WRITES:
                f.seek(rest)
                size = length if kind == plug.WRITE else struct.unpack("<Q", f.read(8))[0]
                for page in range(offset // PAGE, (offset + size - 1) // PAGE + 1):
                    # Changing any of a page makes Linux write all of it, and also what a failed flush had left out.
                    for change in u.pages[page]:
                        if change[1] == never:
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
                        renames.append(names[os.path.dirname(path)][-1])
                        for paths in (names, kept_names):
                            plug.move_inside(paths, path, text)
                        ids[text] = file
                        for inside in [p for p in ids if p.startswith(path + "/")]:
                            ids[text + inside[len(path):]] = ids.pop(inside)
                            found[ids[text + inside[len(path):]]].path = text + inside[len(path):]
    return found.values(), {folder: [c for c in changes if c.at >= kept_names[folder]] for folder, changes in names.items()}, renames


def lie(journal, root, disks, disk, count):
    """Where in the journal the flushes are that a disk lied about: the last `count` that had something to do, and any other since the first
    of those. A disk that lies doesn't tell the truth again just because it's asked twice."""
    flushes, every, waiting = [], [], collections.defaultdict(list)  # where the changes are that no flush has saved yet, for each file and folder
    with open(journal, "rb") as f:
        for at, kind, path, offset, *_ in plug.records(f):
            if disks.of(os.path.relpath(path, root)) != disk:
                continue
            if kind == plug.FLUSH:
                every.append(at)
                # What was changed while it was going on is left for the next one.
                if any(change < offset for change in waiting[path]):
                    flushes.append(at)
                waiting[path] = [change for change in waiting[path] if change >= offset]
            elif kind in (plug.MADE, plug.RENAMED, plug.REMOVED):
                waiting[os.path.dirname(path)].append(at)
            elif kind != FAILED:
                waiting[path].append(at)
    return {at for at in every if at >= flushes[-count:][0]} if flushes else set()


def write_all(f, data, at):
    data = memoryview(data)
    while data:
        done = os.pwrite(f.fileno(), data, at)
        if not done:
            raise OSError("the real disk took nothing of a write")
        data, at = data[done:], at + done


def cut_power(journal, root, disks, hows, rng, lies=()):
    """Each disk loses all, none, some or the older part of what isn't safe. Gives back how many sectors and names went on each, and whose files lost
    something that's only gone because of a lie."""
    gone, robbed = [0, 0, 0], set()
    files, names, renames = read_unsafe(journal, root, disks, lies)
    honest = set()
    if lies:
        without, names_without, _ = read_unsafe(journal, root, disks, ())
        honest = {change[0] for u in without for changes in (u.sizes, *u.pages.values()) for change in changes} | {c.at for changes in names_without.values() for c in changes}
    with open(journal, "rb") as j:
        for u in files:
            if not u.path or not os.path.exists(u.path):
                continue
            how = hows[u.disk]
            if how == "none" or not (u.sizes or any(u.pages.values())):
                continue
            sizes = [size[2] for size in u.sizes]
            newest = max((change[0] for changes in u.pages.values() for change in changes), default=0)
            with open(u.path, "r+b") as f:
                now = os.fstat(f.fileno()).st_size
                put = []  # what goes back in the file, with where. Pieces that follow each other are written together, or this takes most of the time.
                for changes in u.pages.values():
                    sectors = collections.defaultdict(list)
                    for made, _, start, end, data in changes:
                        for at in range(start - start % plug.SECTOR, end, plug.SECTOR):
                            a, b = max(at, start), min(at + plug.SECTOR, end)
                            sectors[at].append((a, b, None if data is None else data + a - start, made))
                    for versions in sectors.values():
                        # Linux can have written the page at any moment, so any version could be the one that got there.
                        if how == "older":
                            first = len(versions) if versions[-1][3] == newest else 0
                        else:
                            first = 0 if how == "all" else rng.choice([len(versions), rng.randrange(len(versions))])
                        gone[u.disk] += first < len(versions)
                        for a, b, data, made in reversed(versions[first:]):
                            if lies and made not in honest:
                                robbed.add(u.owner)
                            if data is not None:
                                j.seek(data)
                            piece = bytes(b - a) if data is None else j.read(b - a)
                            if len(piece) != b - a:
                                raise OSError("the journal is too short")
                            if put and put[-1][0] + len(put[-1][1]) == a:
                                put[-1][1].extend(piece)
                            else:
                                put.append((a, bytearray(piece)))
                for at, pieces in put:
                    write_all(f, pieces, at)
                size = now if how == "older" else max(sizes[0] if how == "all" and sizes else rng.choice([now, *sizes]), u.at_least)
                f.truncate(size)
                gone[u.disk] += size != now
                if lies and size != now and any(made not in honest for made, *_ in u.sizes):
                    robbed.add(u.owner)
    undone = []
    for folder, changes in names.items():
        disk = disks.of(os.path.relpath(folder, root))
        chosen = changes if hows[disk] == "all" else [] if hows[disk] == "none" else changes[rng.randrange(len(changes) + 1):]
        gone[disk] += len(chosen)
        robbed |= {owner(c.path, root) for c in chosen if lies and c.at not in honest}
        undone += chosen
    gone_too = {c.at for c in undone}
    for change in sorted(undone, key=lambda c: -c.at):
        plug.undo_name(change, [r for r in renames if r.at not in gone_too])
    return gone, robbed


# How the server says that it leaves something of a database that it was removing: a log or two, or everything.
STAYS = re.compile(r"The folder databases/(\d+) stays, because (?:what's still in it may not be the server's: (log[01](?:, log1)?)\. The rest is gone"
                   r"|the server can't be sure that the file called (data(?:\.new)?) in it is from this database)\. No database on the list uses it now")


def has_its_start(path):
    """Whether the first sector that says whose this file is has something in it. In a data file that's the very first. A log can begin with blank
    blocks, so there it's the first of the first block that isn't blank. An empty file has nothing to say, and counts as if it had."""
    at = 0
    with open(path, "rb") as f:
        while block := f.read(4096):
            if any(block):
                return any(block[:512]) and (at == 0 or path.name.startswith("log"))
            at += len(block)
    return True


def left_behind(said, folder, forgives, shut):
    """The folders that a lie left behind, of databases that were being made or removed. Only the start of a file says whose it is. If the disk
    lied, that can be blank though there's more after it. Then the server leaves that log, or everything if it's the data file, and says so.

    `shut` are the databases on the list that didn't open. On a healthy disk, a power cut can do that to a log as well, in the moment when a
    tidy-up moves on to it. That's so rare that this still counts it as a problem there."""
    left = set()
    for number, logs, data in STAYS.findall(said):
        there = sorted(p.name for p in (folder / number).iterdir())
        need(number in forgives, f"databases/{number} stays with {there}, and only {sorted(forgives)} lost something")
        need(number not in shut, f"databases/{number} stays, and a database on the list uses it")
        if logs:
            need(there == logs.split(", "), f"it said that only {logs} is left in databases/{number}, and there's {there}")
        else:
            need(data in there, f"it said that it can't be sure of {data} in databases/{number}, and there's {there}")
        for name in there if logs else [data]:
            need(not has_its_start(folder / number / name), f"it can't be sure of {name} in databases/{number}, and that has its start")
        left.add(number)
    return left


# What the clients know

class Hurt(Exception):
    """A database that opened, and then needed a page that's only gone because a disk lied. It says so, so nothing wrong gets out."""


class Answer:
    """What a write heard: "yes", "no" or "maybe", the bytes that came, and the error in them if there was one."""

    def __init__(self, went, got=None, error=None):
        self.went, self.got, self.error = went, got, error or {}
        self.code = self.error.get("code")

    def __str__(self):
        return f"{self.went} {self.code or ''}"


class Writer:
    """Someone who adds and deletes rows, and everything they know about it. Only they change these rows."""

    def __init__(self, database, number, rng):
        self.database, self.number, self.rng = database, number, rng
        self.could = {}      # number of a write: the set of what could be true, out of there and not there
        self.sent = {}       # number: its amount, and its text as a letter and how often it's there
        self.unsettled = {}  # number: the body of a write with an ID that hasn't had a final answer
        self.replies = {}    # number: the body and its first final answer. A deleted one stays, because sending it again mustn't bring it back.
        self.shown = set()   # what somebody has seen
        self.doomed = set()  # what this has tried to delete
        self.unseen = set()  # what somebody has seen to be deleted
        self.events = []     # every change that was answered as saved, in order: a number, whether it was added, and when it was sent and answered
        self.next = 1
        self.forgotten = set()  # what `may_forget` found
        self.sent_at = {}    # number: when it was sent
        self.tables = {True} # whether the tables are there, for a database that was made here

    def body(self, query, parameters, **more):
        return json.dumps({"database": self.database, "query": query, "parameters": parameters, **more})

    def add(self, client, size, judge, has_id, **more):
        n, self.next = self.next, self.next + 1
        amount, letter = self.rng.randint(1, 100), self.rng.choice("xyz")
        self.sent[n] = amount, letter, size
        given = {"w": self.number, "n": n, "amount": amount, "pad": letter * size}
        write_id = {"write_id": uuid7()} if has_id else {}
        body, later = self.body(ADD, given, **more, **write_id), self.body(ADD, given, **write_id)
        self.could[n] = {True, False}
        if has_id:
            self.unsettled[n] = later  # without a time limit of its own, because this machine can be slow on a healthy disk too
        self.sent_at[n] = started = time.monotonic()
        answer = judge(client, body, self.database, ADD_ROWS)
        if answer.went == "yes":
            self.could[n] = {True}
            self.events.append((n, True, started, time.monotonic()))
        elif answer.went == "no":
            self.could[n] = {False}
        is_final = answer.went == "yes" or answer.error.get("settled")
        # Anything that isn't final is sent again later, also after a sure "not this time". But a full disk refuses so many that all of them
        # together would be more than one read can hold.
        if has_id and (is_final or answer.went == "no" and answer.code == "disk_full"):
            del self.unsettled[n]
        if has_id and is_final:
            self.replies[n] = later, answer
        return answer.went

    def delete(self, client, judge, **more):
        there = [n for n, could in self.could.items() if could == {True}]
        if not there:
            return "yes"
        n = self.rng.choice(there)
        self.doomed.add(n)
        self.could[n] = {True, False}
        started = time.monotonic()
        answer = judge(client, self.body("update Counter set total = total - $amount where name = 'all'; delete from Entry where writer = $w and number = $n",
                                         {"w": self.number, "n": n, "amount": self.sent[n][0]}, **more), self.database, ADD_ROWS)
        if answer.went == "yes":
            self.could[n] = {False}
            self.events.append((n, False, started, time.monotonic()))
        elif answer.went == "no":
            self.could[n] = {True}
        return answer.went

    def compare(self, rows, has_text=True):
        """Which writes are there, out of rows with a part, an amount, a text and the name of the counter for each number. Each has to be there
        whole and as it was sent, or not at all, whoever looks and whenever."""
        there = collections.defaultdict(list)
        for n, *rest in rows:
            there[n].append(rest)
        for n, found in there.items():
            where = f"{self.database}, writer {self.number}, write {n}"
            need(n in self.sent, f"{where} was never sent, and it's there")
            amount, letter, size = self.sent[n]
            right = [[1, amount, letter * size, "all"], [2, 0, letter * size, "all"]] if has_text else [[1, amount, None, "all"], [2, 0, None, "all"]]
            need(sorted(found, key=lambda row: row[0]) == right, f"{where} isn't how it was sent, {amount} and {size} times {letter}: "
                 f"{[(part, a, text and f'{len(text)} times {set(text)}', name) for part, a, text, name in found]}")
        return set(there)

    def look(self, client, has_text=True):
        """Someone looks while others write. What was saved, or seen before, has to be there, and nothing comes back."""
        before = {n: set(could) for n, could in list(self.could.items())}
        seen, deleted = set(self.shown), set(self.unseen)
        rows = client.ask((ROWS if has_text else ROWS.replace(", pad", "")) + " where writer = $w", {"w": self.number}, database=self.database)["rows"]
        there = self.compare(rows if has_text else [[n, part, amount, None, name] for n, part, amount, name in rows], has_text)
        doomed = set(self.doomed)
        for n in there:
            need(before.get(n) != {False}, f"{self.database}, writer {self.number}, write {n} was refused or deleted, and somebody still saw it")
            need(n not in deleted, f"{self.database}, writer {self.number}, write {n} was seen to be deleted, and it's back")
        for n in ({n for n, could in before.items() if could == {True}} | seen) - there:
            need(n in doomed, f"{self.database}, writer {self.number}, write {n} was saved or seen, and somebody can't see it")
            self.unseen.add(n)
        self.shown |= there

    def check(self, there, may_come_back=False):
        """Compares what's there with every answer so far. Gives back the saved writes that are gone. After this, it stays like this."""
        lost = []
        for n, could in self.could.items():
            is_there = n in there
            if is_there not in could:
                need(not is_there, f"{self.database}, writer {self.number}, write {n} was refused or deleted, and it's there")
                lost.append(n)
        need(may_come_back or not there & self.unseen, f"{self.database}, writer {self.number}: writes {sorted(there & self.unseen)} were seen to be deleted, and they're back")
        lost += [n for n in self.shown - self.doomed if n not in there and n not in lost]
        self.could = {n: {n in there} for n in self.could}
        self.unseen -= there
        return lost

    def lost_at_the_end(self, there):
        """For a disk that lied. How many of the last saves can be gone, if what's there is how it was at some earlier moment."""
        sure = {n for n, *_ in self.events}
        wrong = {n for n in there - sure if True not in self.could[n]}
        need(not wrong, f"{self.database}, writer {self.number}: writes {wrong} were refused, and they're there")
        unsure, ways = {n for n, could in self.could.items() if len(could) > 1}, []
        for gone in range(len(self.events) + 1):
            then = set()
            for n, is_added, *_ in self.events[:len(self.events) - gone]:
                then = then | {n} if is_added else then - {n}
            if then - unsure == (there & sure) - unsure:
                ways.append(gone)
        need(ways, f"{self.database}, writer {self.number}: there are writes {sorted(there)}, and it was never like that. In order: {[e[:2] for e in self.events]}")
        return ways

    def may_forget(self, there, most):
        """For a disk that lied, when nothing seems to be gone. If a row was added and deleted just before the end, both can be gone, and
        that looks the same. Then the server doesn't know the write any more, and sending it again puts the row back."""
        last = self.events[len(self.events) - most:]
        self.forgotten = {n for n, is_added, *_ in last if is_added and n not in there}
        self.unseen -= self.forgotten

    def settle(self, client, judge):
        """Sends everything again that has an ID. What had no final answer has to be there once after that, and then it's sent again as well.
        Each has to get its first answer, and nothing may change."""
        for n, body in list(self.unsettled.items()):
            answer = judge(client, body, self.database, ADD_ROWS)
            need(answer.went == "yes", f"{self.database}, writer {self.number}, write {n}: sent again with its ID on a healthy disk, and it was {answer}")
            self.could[n] = {True}
            self.replies[n] = body, answer
            del self.unsettled[n]
        for n, (body, first) in self.replies.items():
            answer = judge(client, body, self.database, ADD_ROWS, again=first)
            need(answer.got == first.got, f"{self.database}, writer {self.number}, write {n}: first {first.got!r}, and now {answer.got!r}")
            if n in self.forgotten:
                self.could[n] = {True, False}


ROWS = "select number, part, amount, pad, counter.name from Entry"


def is_there(client, database, query):
    """Whether there's a table for this query."""
    try:
        client.ask(query, database=database)
        return True
    except Refused as e:
        if e.code != "unknown_table":
            raise
        return False


def read_all(client, database, writers):
    """Every row of a database. Nothing may be there that nobody sent, and the counter has to agree. Gives back what's there for each writer."""
    rows = collections.defaultdict(list)
    for who, *row in client.ask(ROWS.replace("select ", "select writer, "), database=database)["rows"]:
        rows[who].append(row)
    strangers = rows.keys() - {w.number for w in writers}
    need(not strangers, f"{database}: there are rows of writers {strangers}, and nobody sent those")
    found = [w.compare(rows[w.number]) for w in writers]
    total = sum(w.sent[n][0] for w, there in zip(writers, found) for n in there)
    counters = client.ask("select name, total from Counter", database=database)["rows"]
    need(counters == [["all", total]], f"{database}: the counters are {counters}, and its writes add up to {total}")
    return found


def can_agree(writers, there, ways):
    """After a lie, every way for everyone's losses to fit together, the smallest first: how many of the last saves went, for each writer.
    Nothing may be there that was sent after something that's gone had been saved. That goes for a write without an answer too."""
    unanswered = [w.sent_at[n] for w, found in zip(writers, there) for n in found if len(w.could[n]) > 1 and n in w.sent_at]
    fit = []
    for each in sorted(itertools.product(*ways), key=sum):
        lost = [e[3] for w, gone in zip(writers, each) for e in w.events[len(w.events) - gone:]]
        kept = [e[2] for w, gone in zip(writers, each) for e in w.events[:len(w.events) - gone]] + unanswered
        if not lost or not kept or max(kept) < min(lost):
            fit.append(each)
    need(fit, f"{writers[0].database}: a later write is there, and an earlier one is gone: {ways} of {[len(w.events) for w in writers]}")
    return fit


class Names:
    """Someone who makes and removes roles and databases, and every state that the answers so far leave possible."""

    def __init__(self, roles, databases, rng, folder):
        self.could, self.rng = {(frozenset(roles), frozenset(databases))}, rng
        self.folder = folder  # where the databases are
        self.numbers = {}     # the folders that each database made here has had
        self.unsure = set()   # the ones made here whose folder nobody saw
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
        there = self.folders()
        answer = judge(client, body, None, None, NAMES[action])
        if place and makes:
            new = self.folders() - there
            # If one was still being made when its answer came, a later look can find two, or the wrong one.
            if len(new) == 1 and not self.unsure:
                self.numbers.setdefault(name, set()).update(new)
            elif new or answer.went != "no":
                self.unsure.add(name)
        self.story.append(f"{action} {name}: {answer}")
        if answer.went != "no":
            self.ever |= would
        if answer.went == "yes":
            need(would, f"it said that this worked, and that can't be: {self.story[-8:]}")
            self.could = would
        elif answer.went == "no" and answer.code in NAMES.values():
            self.could = {s for s in before if (name in s[place]) == makes}
            need(self.could, f"it said {answer.code}, and that can't be: {self.story[-8:]}")
        elif answer.went == "no":
            self.could = before
        return answer.went

    def folders(self):
        return {p.name for p in self.folder.iterdir() if p.name.isdigit()}

    def folders_of(self, name, among):
        """Which of these folders can be this database's."""
        if name in NUMBERS:
            return {NUMBERS[name]} & set(among)
        own = self.numbers.get(name, set())
        if name in self.unsure or not own:
            own = own | {f for f in among if f.isdigit()} - set(NUMBERS.values()) - set().union(*self.numbers.values())
        return own & set(among)

    def look(self, client):
        roles, databases = client.manage("list_roles")["roles"], client.manage("list_databases")["databases"]
        state = frozenset(r["name"] for r in roles), frozenset(databases)
        need((len(roles), len(databases)) == tuple(map(len, state)), "a role or a database is on the list twice")
        return state


# One case

class Case:
    """A server on pretend disks, from its first start to the last look at its files."""

    def __init__(self, kit, split, kind, number, rng, log_mb=1, grows=False):
        self.kit, self.split, self.kind, self.rng, self.number = kit, split, kind, rng, number
        self.folder = Path(tempfile.mkdtemp(prefix=f"{kind}-{number}-", dir=kit.base))
        self.root, self.journal = self.folder / "disks", self.folder / "journal"
        template, passwords, self.roles = kit.templates["young" if grows and split == "users | databases" else split]
        copy_files(template, self.root)
        self.disks = Disks(self.folder / "control", split)
        # A tidy-up also comes when memory fills up. So for a log to grow, there has to be as much memory as that log can take.
        self.server = Real(kit.program, there=(self.root, passwords), cache_mb=max(8, log_mb), log_mb=log_mb)
        self.is_young = len(self.roles) == 200
        self.server.env = kit.env(self.folder)
        self.server.folder = self.folder  # for what it says, which isn't on any of the disks
        self.counts = collections.Counter()  # what the answers were
        self.found = collections.Counter()   # what happened, for the last lines
        self.story = []
        self.problems = []
        self.is_over = threading.Event()
        self.is_ending = False  # whether the server was told to end, so a broken connection is no surprise
        self.limit = 0       # in milliseconds, or 0 for the server's own
        self.refused, self.missing = {}, set()  # what the last look found after a disk lied
        self.robbed = set()  # databases that may have lost any page that way
        self.log_lied = False  # whether a log could have lost something that way
        self.writers = [Writer("shop", i, random.Random(rng.random())) for i in (1, 2)]
        self.others = [Writer("other", i, random.Random(rng.random())) for i in (8, 9)]
        self.names = Names(self.roles, ("shop", "other"), random.Random(rng.random()), self.root / "data/databases")
        self.longest = self.looks = self.cautious = 0
        self.late = []       # answers that came long after their time limit, while a disk was hanging
        self.is_fine = False

    def note(self, what):
        self.story.append(what)

    def problem(self, what):
        self.problems.append(what)
        self.is_over.set()

    # Asking

    def homes(self, database, body=""):
        """The disks that a request needs. Making or removing a database needs the list of them, and its files."""
        where = SPLITS[self.split]
        if database is None:
            return (1, 2) if where["users"] and "_database" in body else where["users"]
        return () if database == "other" else where["shop"]

    def has_ended(self):
        """Whether the server was told to end, or is gone. One that's just been killed takes a moment for that."""
        until = time.monotonic() + 3
        while not self.is_ending and self.server.alive() and time.monotonic() < until:
            time.sleep(0.01)
        return self.is_ending or not self.server.alive()

    def judge(self, client, body, database, changed, clash=None, again=None):
        """Sends a write, and gives back what it heard, after a look at whether that could be right. `changed` is how many rows it has to say, and
        `clash` the code for a name that's there or isn't. With `again` it's a write that had this answer before."""
        disks, homes = self.disks, self.homes(database, body)
        number = 0 if database is None else int(NUMBERS[database]) if database in NUMBERS else None
        before, started = disks.log_writes(number), time.monotonic()
        try:
            status, got = client.post("/manage" if database is None else "/query", body)
        except GONE as e:
            client.close()
            if not self.has_ended():
                self.problem(f"no answer after {time.monotonic() - started:.1f} s, and the server goes on: {type(e).__name__} {e}. It was {body[:120]}")
            self.counts["no answer"] += 1
            return Answer("maybe")
        is_late = self.took(started, homes)
        reply = json.loads(got)
        if "error" not in reply:
            if status != 200 or list(reply)[-1:] != ["complete"] or reply["complete"] is not True or changed is not None and reply.get("changed") != changed:
                self.problem(f"a strange answer to {body[:120]}: {status} {got[:300]}")
            self.counts["saved"] += 1
            return Answer("yes", got)
        error = reply["error"]
        code, answer = error["code"], Answer("maybe" if error["maybe_done"] else "no", got, error)
        if again and got == again.got:
            return answer
        self.counts[code + (", maybe" if error["maybe_done"] else "")] += 1
        if code == "damaged_page" and database in self.robbed:
            raise Hurt(error["message"])
        # A write that's being saved waits for the disk without end, and that's known. One that's still waiting for its turn mustn't.
        if is_late and code == "out_of_time":
            self.problem(f"a write with a limit of {self.limit} ms took {time.monotonic() - started:.1f} s to say {error}")
        struck = disks.struck(homes)
        if status == 200:
            self.problem(f"a 200 with {error}")
        elif code == clash or code == "stopping" and self.is_ending:
            pass
        elif code == "out_of_time" and answer.went == "no" and self.limit and time.monotonic() - started >= self.limit / 1000:
            pass  # On a busy machine that takes no broken disk.
        elif not struck:
            self.problem(f"nothing had failed on any disk that {database or 'the users'} needs, and it said {error}")
        elif code == "management_busy" and database is None and answer.went == "no":
            pass  # The server itself can be waiting for that disk, such as when it opens its own small database again.
        elif code not in TROUBLE or code == "damaged_page" and LOSE not in struck:
            self.problem(f"a disk had failed, and it said {error}")
        if error["maybe_done"]:
            if struck == {FULL}:
                self.problem(f"its disk was only full, and it said {error}")
            elif code not in IN_DOUBT:
                self.problem(f"that only happens before anything is saved, so it's sure, and it said {error}")
            elif disks.log_writes(number) == before:
                # Its save can wait behind another one, and be given up with that one. The server doesn't tell those apart, and that's known.
                if not homes or max(disks[i].last_hit for i in homes) < started - 0.2 and not disks.hanging(homes):
                    self.problem(f"nothing failed during this write, and nothing of it had reached the log, and it said {error}")
                self.cautious += 1
        return answer

    def took(self, started, homes):
        """Whether an answer came late because of a hanging disk that it needed."""
        took = time.monotonic() - started
        self.longest = max(self.longest, took)
        if HANG in self.disks.struck(homes):
            is_late = self.limit and took > self.limit / 1000 + SLACK
            if is_late:
                self.late.append(took)
            return is_late
        # This machine can stand still for seconds, so whoever waits for a disk that isn't theirs only shows after more than that.
        if (not homes or self.limit) and took > self.kit.patience:
            self.problem(f"something that needed no broken disk took {took:.1f} s to answer")
        return False

    # Work

    def run(self, sizes, tries=40):
        """A few clients at once, until each has done what it wanted or the server is gone."""
        self.is_over.clear()
        works = [(self.write, self.writers[0], sizes, tries), (self.write, self.writers[1], sizes, tries)] if self.split == "log | data" else [
            (self.write, self.writers[0], sizes, tries), (self.manage,)]
        beside = [threading.Thread(target=self.guard, args=(what,)) for what in (self.stand_by, self.ask_health, self.watch)]
        threads = [threading.Thread(target=self.guard, args=work) for work in works]
        try:
            for t in beside + threads:
                t.start()
            for t in threads:
                t.join(80)
        finally:
            self.is_over.set()
        for t in beside:
            t.join(60)
        need(not any(t.is_alive() for t in beside + threads), "a client is still waiting after more than a minute")
        self.no_problems()

    def no_problems(self):
        """Every case ends with this, because the clients only write down what they find."""
        if self.problems:
            raise Bad(self.problems[0])

    def guard(self, what, *given):
        try:
            client = self.server.client()
            try:
                what(client, *given)
            finally:
                client.close()
        except GONE as e:
            if not self.has_ended():
                self.problem(f"{what.__name__}: the server goes on, and there was no answer: {type(e).__name__} {e}")
        except Refused as e:
            # Only `watch` needs a disk that breaks, and it looks after that itself.
            if e.code != "stopping" or not self.is_ending:
                self.problem(f"{what.__name__}: {e}")
        except Bad as e:
            self.problem(str(e))
        except BaseException:  # A check that crashes mustn't look like one that passed.
            self.problem(traceback.format_exc()[-900:])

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
                    rows.tables = {True, False}
                    made = self.judge(client, rows.body(STRUCTURE, {}), name, STRUCTURE_ROWS)
                    if made.went != "maybe":
                        rows.tables = {made.went == "yes"}
                    if made.went == "yes":
                        rows.add(client, 100, self.judge, True, **self.asks())
                if went != "yes":
                    time.sleep(0.02)

    def stand_by(self, client):
        """Uses the database on the good disk, which has to work all along."""
        while self.is_going():
            started = time.monotonic()
            if self.others[1].add(client, 10, self.judge, False) == "yes":
                self.others[1].look(client)
                self.counts["the other database worked"] += 1
            self.took(started, ())
            time.sleep(0.01)

    def ask_health(self, _):
        while self.is_going():
            self.is_healthy()
            time.sleep(0.01)

    def health(self):
        plain = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=30)
        try:
            plain.request("GET", "/health")
            answer = plain.getresponse()
            return answer.status, answer.read()
        finally:
            plain.close()

    def is_healthy(self):
        started = time.monotonic()
        said = self.health()
        # It says that something can't be used, and only a disk that has failed or hangs can be the reason. While it ends, it can say so.
        right = [UP, PARTLY_UP] if self.disks.struck((0, 1, 2)) else [UP]
        if said not in right and not self.is_ending:
            self.problem(f"/health said {said}, and it should be one of {right}")
        self.took(started, ())

    def works_beside(self):
        """While a disk hangs, whoever needs another one gets answers: `/health`, and a write and a read in `other`."""
        need(self.disks.hanging(), "no disk hangs any more")
        self.is_healthy()
        client = self.server.client(timeout=self.kit.patience)
        need(self.others[0].add(client, 10, self.judge, False) == "yes", "while a disk hung, the database on the good disk didn't take a write")
        self.others[0].look(client)
        client.close()
        need(self.disks.hanging(), "a disk stopped hanging by itself")
        self.no_problems()

    def watch(self, client):
        """Looks at what the others write, and remembers it."""
        looks = 0
        while self.is_going():
            for writer in self.writers:
                try:
                    writer.look(client, has_text=looks % 16 == 0)
                except Refused as e:
                    # If what was written is gone from memory, a reader can find the old page. It says so, and that's not a wrong answer.
                    broke = self.disks.struck(self.homes("shop"))
                    if not (e.code in ("database_unavailable", "too_busy", "out_of_time") and broke or e.code == "damaged_page" and LOSE in broke):
                        raise
            looks += 1
            time.sleep(0.01)

    # Ending, and starting again

    def kill(self):
        """Ends it now. If it has ended already, that has to be the stop that was set and nothing else."""
        self.is_ending = True
        was_alive = self.server.alive()
        if was_alive:
            self.server.stop(signal.SIGKILL)
        code = self.server.process.returncode
        need(code == -signal.SIGKILL and (was_alive or self.disks.all.stopped), f"it ended by itself with {code}: {self.server.log()[-600:]}")
        self.note(f"killed at step {self.disks.all.stopped}" if self.disks.all.stopped else "killed")

    def cut(self, hows, lies=()):
        """The power goes. The server has ended already. A disk with little room gets back what files had grown by, if it lost that. Gives back
        how much went on each disk, and whose files lost something because of a lie."""
        before = self.used()
        gone, robbed = cut_power(self.journal, self.root, self.disks, hows, self.rng, lies)
        for d, a, b in zip(self.disks.disks, before, self.used()):
            d.room = max(0, d.room + a - b)
        for f in self.folder.glob("journal*"):
            if self.kit.keep:
                f.rename(self.folder / f"before the power went, {len(self.story)}, {f.name}")
            else:
                f.unlink()
        self.note(f"the power went, and the disks lost {hows[1]} and {hows[2]} of what wasn't safe: {gone[1]} and {gone[2]} pieces")
        return gone, robbed

    def used(self):
        """How many bytes the files on each disk have."""
        used = [0, 0, 0]
        for folder, _, names in os.walk(self.root):
            for name in names:
                path = os.path.join(folder, name)
                used[self.disks.of(os.path.relpath(path, self.root))] += 0 if os.path.islink(path) else os.path.getsize(path)
        return used

    def end(self, hows):
        """`None` is only a kill. If a file system gave up, only a new start of the computer brings it back. Gives back how much went."""
        self.kill()
        is_dead = any(self.disks[i].fault == DEAD for i in (1, 2))
        self.disks.mend()
        return self.cut(hows or ("some",) * 3)[0] if hows or is_dead else [0, 0, 0]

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
        self.is_ending = False
        self.server.start(waits=False)
        # On a busy machine it can listen before every database is open.
        until = time.monotonic() + 60
        while self.health() != UP and not self.disks.struck((0, 1, 2)) and self.server.is_opening():
            need(time.monotonic() < until, f"no disk has failed, and after a minute it's still opening a database: {self.server.log()[-600:]}")
            time.sleep(0.02)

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
        self.is_ending = False
        self.server.begin()
        until = time.monotonic() + 60
        while self.server.alive() and not self.server.find_port():
            need(time.monotonic() < until, f"a minute went by, and it neither listens nor gets to step {step}: {self.server.log()[-400:]}")
            time.sleep(0.003)
        self.note(f"started again, to be killed at step {step} of opening" + (f" on {SPLITS[self.split]['names'][disk - 1]}" if disk else ""))
        self.kill()
        return bool(self.disks.all.stopped)

    def comes_back(self, disk):
        """The disk failed once, and works again. The same server has to take changes again, by itself."""
        until, client = time.monotonic() + 40, self.server.client()
        is_users = disk in SPLITS[self.split]["users"]
        while (self.names.change(client, self.judge, "create_role", "back") if is_users else self.writers[0].add(client, 10, self.judge, True)) != "yes":
            need(time.monotonic() < until, f"one flush failed, and 40 seconds later it still takes no changes: {dict(self.counts)}")
            time.sleep(0.1)
        if not is_users:
            self.writers[0].look(client)
        client.close()
        need(self.server.alive(), "it isn't the same server any more")
        self.found["it opened again by itself"] += 1

    # Looking

    def look(self, forgives=()):
        """Starts it on healthy disks, and compares everything with what was promised. Gives back whether it's all there, or how it refused, or
        what's quietly missing. Only a database whose files lost something because of a lie is forgiven, and those are in `forgives`."""
        self.disks.mend()
        self.refused, self.missing = {}, set()
        try:
            self.start()
        except SystemExit:
            said = self.server.log()
            is_right = "users" in forgives and not self.server.alive() and self.server.process.returncode == 1 and "trap" not in said
            why = re.search(r"the server's own small database can't be used: ([^\n]+)", said)
            need(is_right and why and DAMAGE.search(why[1]), f"it doesn't start: {said[-600:]}")
            self.note(f"it refused: {said[-200:]}")
            self.refused["users"] = why[1]
            return "refused"
        try:
            went = self.look_inside(forgives)
        finally:
            self.server.process.poll()
        self.no_problems()
        return went

    def look_inside(self, forgives):
        c = self.server.client()
        state = self.names.look(c)
        if state not in self.names.could:
            could = [(sorted(r - set(self.roles)), sorted(d)) for r, d in self.names.could]
            need("users" in forgives, f"there are {sorted(state[0] - set(self.roles))} and {sorted(state[1])}, and that can't be. "
                 f"It could be {could}. The story: {self.names.story[-12:]}")
            need(state in self.names.ever, f"the roles and databases were never like this: {state}")
            self.missing.add("users")
        self.names.could = {state}
        for name in sorted(state[1]):
            is_forgiven = bool(self.names.folders_of(name, forgives))
            self.robbed = {name} if is_forgiven else set()
            try:
                if not self.look_at(c, name, is_forgiven):
                    self.missing.add(name if name in NUMBERS else "new")
            except Refused as e:
                # A list that's older than the folders can still have a database that was removed since, or that was just being removed.
                is_removed = "users" in forgives and any(line.startswith(f"remove_database {name}: ") for line in self.names.story)
                need(is_forgiven and e.code == "damaged_page" or (is_forgiven or is_removed) and e.code == "database_unavailable" and DAMAGE.search(str(e)), f"{name}: {e}")
                self.note(f"{name} refused: {e}")
                self.refused[name] = str(e)
            except Hurt as e:
                self.note(f"{name} has a damaged page: {e}")
                self.refused[name] = f"it can't be used: {e}"
        self.robbed = set()
        if self.split == "users | databases":
            for action in ("create_database", "remove_database"):
                need(self.names.change(c, self.judge, action, "after") == "yes", f"after all that, {self.names.story[-1]}")
        c.close()
        said = self.health()
        need(forgives or said == UP, f"/health said {said} on healthy disks")
        self.is_ending = True
        code = self.server.stop()
        said = self.server.log()
        # What its last moment brought comes after that. After a lie, it can be a folder that it was about to delete and no longer knows.
        need(code == 0 and re.search(r"^Stopped\n(The folder databases/\d+ stays, because .*\n)*\Z", said, re.M), f"it didn't stop: {code}, {said[-300:]}")
        shut = set(re.findall(r"Database (\d+) can't be opened", said))
        if not forgives:
            # On a slow machine its last upkeep can take more than a second, and then it says that it's waiting. It ended well after that.
            odd = [line for line in self.server.odd_lines() if not line.startswith("Still waiting for ")]
            need(not odd, f"on healthy disks it said {odd}")
        # An older list can name a database that was removed since, and these two never were.
        may_be_shut = set(forgives) | (shut - set(NUMBERS.values()) if "users" in forgives else set())
        need(shut <= may_be_shut, f"databases {shut} didn't open, and only {forgives} lost something")
        # After a lie there can be folders that nobody knows, and the server has to say so. They needn't be whole.
        unknown = re.search(r"on the server's list: ([\d, ]+)", said)
        unknown = set(unknown[1].split(", ")) if unknown else set()
        if left := left_behind(said, self.root / "data/databases", forgives, shut):
            self.found["a database that was being made or removed left something, and the server said so"] += 1
            unknown |= left
        # The list can be older than the folder, or a folder that was removed can be back.
        need("users" in forgives or unknown <= set(forgives), f"it doesn't know the folders {unknown}, and only {forgives} lost something")
        self.check_files(shut.union(unknown, *(self.names.folders_of(name, forgives) for name in self.refused)))
        what = {"users": "the last changes to users and databases", "new": "the last saves of a new database"}
        quietly = "quietly without " + " and ".join(what.get(m, f"the last saves of {m}") for m in sorted(self.missing)) if self.missing else ""
        return " and ".join(filter(None, ("refused" if self.refused else "", quietly))) or "all there"

    def look_at(self, c, name, is_forgiven):
        """Compares one database with what its writers know, and then uses it. False if the last saves are gone and that's forgiven."""
        writers = {"shop": self.writers, "other": self.others}.get(name) or [self.names.rows[name]] if name in NUMBERS or name in self.names.rows else []
        if name not in NUMBERS:
            tables = {is_there(c, name, query) for query in ("select name from Counter", "select part from Entry")}
            need(len(tables) == 1, f"{name} has some of its tables, and they were made together")
            could = writers[0].tables if writers else {False}
            if tables != {True}:
                need(False in could or is_forgiven, f"{name}: its tables were saved, and they're gone")
                self.looks += 1
                c.ask(f"create table Look{self.looks} (n int unique); insert into Look{self.looks} set n = 7", database=name)
                need(c.ask(f"select n from Look{self.looks}", database=name)["rows"] == [[7]], f"{name} doesn't work")
                if writers:
                    writers[0].tables = {False}
                return False in could
            need(True in could, f"{name} has tables, and they were refused or never sent")
            writers[0].tables = {True}
        there = read_all(c, name, writers)
        if is_forgiven:
            fit = can_agree(writers, there, [w.lost_at_the_end(found) for w, found in zip(writers, there)])
            if any(fit[0]):
                return False
            # Whatever the data file lost is in the log too.
            if self.log_lied:
                for w, found, gone in zip(writers, there, zip(*fit)):
                    w.may_forget(found, max(gone))
        gone = [w.check(found, may_come_back=is_forgiven) for w, found in zip(writers, there)]
        if any(gone):
            need(is_forgiven, f"{name}: writes {gone} of its writers were saved or shown, and they're gone")
            return False
        for w in writers:
            w.settle(c, self.judge)
            went = w.add(c, 10, self.judge, True)
            need(went == "yes", f"{name} doesn't take a write on healthy disks, but says {went}: {self.problems[-1:]}")
        gone = [w.check(found) for w, found in zip(writers, read_all(c, name, writers))]
        need(not any(gone), f"{name}: writes {gone} were lost while it was running")
        return True

    def why(self):
        """Why the server refused, in its own words. The numbers are left out, so that the same reasons can be counted."""
        found = [re.sub(r".*can't be (?:opened|used)[^:]*: ", "", what) for what in self.refused.values()]
        return ", because " + re.sub(r"\d+", "N", found[0].replace(str(self.folder), ""))[:140] if found else ""

    def broken_files(self):
        """What's wrong with the files of the users and of each database, before the server has opened them. Python looks, and not Blood."""
        found, data = {}, self.root / "data"
        for folder in (data / "users", *(p for p in (data / "databases").iterdir() if p.is_dir())):
            try:
                self.kit.reader.read_database(str(folder))
            except (AssertionError, OSError, struct.error, IndexError, zlib.error) as e:
                found[folder.name] = str(e)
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
            def says(kind, what, **more):
                went, found = ask(what, **more)
                need(went == kind, f"tables_check on {folder.name} said {went} {found} to {what}")
                return found
            for folder in databases:
                # Opening it changes the files, and nothing would know of that if the power goes later. So this gets a copy.
                mine = self.folder / "copy"
                subprocess.run(["cp", "-rL", "--reflink=auto", "--sparse=always", folder, mine], check=True)
                says("Fine", "Open", folder=str(mine), make=False, log_limit=None)
                # Between these two it checks the tables, and after them the pages.
                says("Structure", "Start")
                rows = says("Problems", "Check")
                says("Fine", "End")
                pages = says("Problems", "Check")
                says("Fine", "Close")
                shutil.rmtree(mine)
                need(rows == {"all": []} and pages == {"all": []}, f"the full check of {folder.name} says {rows} and {pages}")

    def last_lines(self):
        lines = [line for line in self.server.log().splitlines() if " code=ok " not in line] if self.server.process else []
        return "".join("\n           " + line[:400] for line in lines[-6:])

    def strikes(self):
        """Notes which disks have failed by now, for the count at the end."""
        for i, name in enumerate(SPLITS[self.split]["names"], 1):
            for fault in self.disks.struck((i,)):
                self.found[f"{name} had {FAULTS[fault]}"] += 1
                self.note(f"{name} had {FAULTS[fault]} at step {self.disks[i].struck}")

    def look_while_full(self):
        """Opens it while the disks are still full. Everything has to be there to read."""
        self.start()
        client = self.server.client()
        state = self.names.look(client)
        need(state in self.names.could, "opened on a full disk, the users or the databases are wrong")
        self.names.could = {state}
        made = [(name, [rows]) for name, rows in self.names.rows.items() if name in state[1] and rows.tables == {True}]
        for name, writers in (("shop", self.writers), ("other", self.others), *made):
            gone = [w.check(found) for w, found in zip(writers, read_all(client, name, writers))]
            need(not any(gone), f"{name}, opened on a full disk: writes {gone} are gone")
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
        self.endings, self.patience, self.keep, self.every = 2, 8, None, None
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
            except BaseException:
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
        passwords = {"ann": command("setup", data, "ann", ANY_DISK)}
        for name in ("shop", "other"):
            command("create-database", data, name, ANY_DISK)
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
        if number % 3 or kit.every == 1:
            c.disks.all.stop_at = c.disks.all.step + step
        else:
            # The moment when each disk has something to lose is short, and just any step seldom hits it.
            c.disks.all.stop_both = c.disks.all.step + step // 2
        c.run(SMALL)
        c.kill()
        at = c.disks.all.stopped_disk
        where = "after the last step" if not c.disks.all.stopped else f"at a step of {SPLITS[split]['names'][at - 1] if at else 'the good disk'}"
        c.put_aside()
        ends = [("all", "none"), ("none", "all"), ("some", "some"), (rng.choice(HOWS), "older")]
        for one, two in rng.sample(ends, kit.endings):
            c.bring_back()
            gone, _ = c.cut((rng.choice(HOWS), one, two))
            need(c.look() == "all there", "it isn't all there")
            c.found["power cuts"] += 1
            c.found["that took something from each of the two"] += bool(gone[1] and gone[2])
        c.found[f"killed {where}"] += 1
        return c


def after_faults(c, rng):
    """The server has ended after something failed. Looks at what a kill leaves, and in another copy at what a power cut does."""
    c.put_aside()
    # If a file system gave up, there's no going on without a new start of the computer.
    is_dead = any(c.disks[i].fault == DEAD for i in (1, 2))
    c.disks.mend()
    for power in (True,) if is_dead else (True, False):
        c.bring_back()
        if power:
            c.cut(("some", rng.choice(HOWS), rng.choice(HOWS)))
        need(c.look() == "all there", "it isn't all there")
        c.found["power cuts" if power else "kills"] += 1
        if not power:
            # After a kill, Linux still shows what never got to the disk. Now that goes as well.
            c.cut(("all",) * 3)
            need(c.look() == "all there", "it isn't all there after the power went as well")
            c.found["power cuts after a kill and a new start"] += 1


def case_flush(kit, split, number, step, rng):
    with ready(kit, split, "flush", number, rng) as c:
        disk = 1 + number % 2
        c.start()
        if number % 4 > 1:
            # Only one flush fails, and nobody kills it. It has to open again and go on by itself.
            c.break_after(step, disk, rng.choice((FAIL, LOSE)))
        else:
            c.disks.all.stop_after = rng.choice((1, 1, 2, 2, 3, 4, 5, 7, 10, 15, 25))
            c.break_after(step, disk, rng.choice((FAIL, FAIL, LOSE)), times=rng.choice((1, 1, 1, 2)))
        c.run(SMALL)
        c.strikes()
        if number % 4 > 1 and c.disks.struck() and DEAD not in c.disks.struck():
            c.comes_back(disk)
        c.kill()
        after_faults(c, rng)
        return c


# This many steps apart, two faults are still about the same moment.
CLOSE = 8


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
        one, two = c.disks[1].struck, c.disks[2].struck
        if one and two:
            c.found[f"both struck within {CLOSE} steps" if abs(one - two) <= CLOSE else "both struck, further apart"] += 1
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
                hows = ["none"] * 3
                hows[disk] = rng.choice(("all", "all", "some"))
                lies = lie(c.journal, c.root, c.disks, disk, count)
                _, robbed = c.cut(hows, lies)
                c.log_lied = split != "log | data" or disk == 1
                broken = c.broken_files()
                name = SPLITS[split]["names"][disk - 1]
                # One that was just being made when it ended can be anything.
                sick = broken.keys() & {"users", *NUMBERS.values()}
                need(sick <= robbed, f"{name} lied, and only {robbed} lost something for it, but these are broken: {broken}")
                went = c.look(robbed)
                # The log's last saves are the one thing that nothing else knows about. The data file only has what the log had first.
                need(not (c.missing and split == "log | data" and disk == 2), f"{name} lied about {len(lies)} flushes, and it opened {went}")
                # The other disk can know better. Then opening has to refuse, and this reads the files without Blood to find out.
                sound = {NUMBERS.get(m, m) for m in c.missing}
                need(not sound & broken.keys(), f"{name} lied, and it opened {went}, though the files say that something's gone: {broken}")
                c.found[f"{name} lied, and it cost something" if robbed else f"{name} lied, and it cost nothing"] += 1
                if robbed:
                    c.found[f"{name} lied: {went}{c.why()}"] += 1
                if c.missing:
                    c.found[f"{name} lied: quiet, with {'something' if c.server.odd_lines() else 'nothing'} in the server's log"] += 1
        return c


def case_full(kit, split, number, step, rng):
    # In the first split nothing has to grow until there's more than 16 MB.
    is_big = split == "log | data"
    with ready(kit, split, "full", number, rng, log_mb=64 if is_big else 1, grows=True) as c:
        c.start()
        which = ((1,), (2,), (1, 2))[number % 3]
        for i in which:
            c.break_after(step, i, FULL, room=rng.choice((0, 0, 5_000, 1_000_000, 9_000_000)))
        c.run(BIG if is_big else SMALL, tries=30)
        c.strikes()
        if number % 2:
            # Room again, and it has to notice by itself.
            were_full = [name for i, name in enumerate(SPLITS[split]["names"], 1) if c.disks.struck((i,))]
            c.disks.mend()
            client = c.server.client()
            until = time.monotonic() + 15
            while c.writers[0].add(client, 900_000, c.judge, True) != "yes":
                need(time.monotonic() < until, "there has been room for 15 seconds, and it still refuses a write")
                time.sleep(0.1)
            while c.names.change(client, c.judge, "create_role", "roomy") != "yes":
                need(time.monotonic() < until, f"there has been room for 15 seconds, and it still refuses a new role: {c.names.story[-1]}")
                time.sleep(0.1)
            client.close()
            for name in were_full:
                c.found[f"there was room again on {name}"] += 1
        c.kill()
        for i in which:
            c.disks.break_it(i, FULL)
        for again in range(rng.choice((1, 1, 2, 8))):
            # Nothing may use up room, or anything else, each time it opens.
            if again:
                c.start_and_stop_at(rng.randrange(1, 30))
            else:
                c.cut(("some", rng.choice(HOWS), rng.choice(HOWS))) if rng.random() < 0.5 else None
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
            except BaseException as e:
                failed.append(e)
        clients = threading.Thread(target=work)
        clients.start()
        try:
            until = time.monotonic() + 15
            while clients.is_alive() and not c.disks.hanging() and time.monotonic() < until:
                time.sleep(0.005)
            then = ("back", "killed", "SIGTERM")[number // 3 % 3]
            if c.disks.hanging():
                time.sleep(0.3 if then == "killed" else c.limit / 1000 + SLACK + 1)
                if then != "killed":
                    c.works_beside()
                c.found[f"{'both hung' if c.disks.hanging((1,)) and c.disks.hanging((2,)) else 'one hung'}, and then {'it was ' if then != 'SIGTERM' else 'came '}{then}"] += 1
                c.found[f"it hung, and then {'it was ' if then != 'SIGTERM' else 'came '}{then}"] += 1
            c.strikes()
            if then == "killed":
                c.kill()
            elif then == "SIGTERM":
                c.is_ending = True
                c.server.process.send_signal(signal.SIGTERM)
                time.sleep(0.5)
        finally:
            c.disks.mend()
            clients.join(120)
        need(not clients.is_alive(), "the disk is back, and a client still waits")
        if failed:
            raise failed[0]
        if then == "SIGTERM":
            code = c.server.process.wait(30)
            need(code == 0 and c.server.log().endswith("Stopped\n"), f"the disk came back after SIGTERM, and it ended with {code}: {c.server.log()[-300:]}")
        elif then == "back":
            c.kill()
        after_faults(c, rng)
        return c


def case_again(kit, split, number, step, rng):
    before = ("a power cut", "a failed flush", "full disks", "a failed flush of a new root")[number % 4]
    is_full, is_root = before == "full disks", before.endswith("root")
    is_big = is_full and split == "log | data"
    with ready(kit, split, "again", number, rng, log_mb=64 if is_big else 1, grows=is_full) as c:
        c.start()
        if before == "a power cut" and (number % 8 or kit.every == 1):
            c.disks.all.stop_at = c.disks.all.step + step
        elif before == "a power cut":
            c.disks.all.stop_both = c.disks.all.step + step // 2
        elif is_full:
            for i in (1, 2):
                c.break_after(step, i, FULL)
        elif is_root:
            # Linux then still shows a root that never reached the disk. The next start mustn't use anything that an older one needs before its
            # own root is safe. So the first kill comes about then, and the power always goes. The work never takes quite the same steps twice, so
            # this leaves a good part of them before the root that it's after.
            c.disks.all.stop_after = rng.choice((1, 2, 3, 5, 10))
            c.break_after(rng.choice(kit.shop_roots[split]) * 2 // 3, 2, FAIL, only_root=1)
        else:
            c.disks.all.stop_after = rng.choice((1, 2, 3, 5, 10))
            c.break_after(step, 1, rng.choice((FAIL, LOSE)))
        c.run(BIG if is_big else SMALL)
        c.strikes()
        has_struck = bool(c.disks.struck())
        gone = c.end(None if "flush" in before else ("some", rng.choice(HOWS), rng.choice(HOWS)))
        c.found[f"after {before}"] += bool(sum(gone) if before == "a power cut" else has_struck)
        room = [d.room for d in c.disks.disks]
        c.put_aside()
        for _ in range(kit.endings):
            c.bring_back()
            if is_full:
                for i in (1, 2):
                    c.disks.break_it(i, FULL, room=room[i])
            for again in range(rng.choice((1, 2, 2))):
                # Any step at all, or one of the few that opening makes on one of the two disks.
                is_aimed = is_root and not again
                disk = 2 if is_aimed else rng.choice((0, 1, 2, 2))
                was_killed = c.start_and_stop_at(rng.randrange(1, 10 if disk else 31), disk)
                c.found["killed while it opened"] += was_killed
                if is_aimed or rng.random() < 0.7:
                    gone, _ = c.cut((rng.choice(HOWS), rng.choice(HOWS), rng.choice(("all", "some") if is_aimed else HOWS)))
                    c.found["and the power took something"] += was_killed and bool(sum(gone))
                    c.found["the same, and before that a root had only been in memory"] += is_aimed and has_struck and was_killed and bool(gone[2])
            need(c.look() == "all there", "it isn't all there")
        c.found["a read straight from the disk didn't have what Linux showed"] += bool(c.disks.all.past_linux)
        return c


# For each: how many a quick run does of each split, and the disks that have to have struck.
CASES = {"power": (case_power, 14), "flush": (case_flush, 14), "lied": (case_lied, 9), "full": (case_full, 12), "hangs": (case_hangs, 12), "again": (case_again, 12),
         "together": (case_together, 8)}
# What has to have happened at least once, or the run shows nothing about it. DISK stands for each of the two.
MUST = {
    "power": ("that took something from each of the two",),
    "flush": ("DISK had a failed flush", "it opened again by itself"),
    "lied": ("DISK lied, and it cost something",),
    "full": ("there was room again on DISK", "opened while it was full"),
    "hangs": ("DISK had a hanging disk", "it hung, and then it was back", "it hung, and then it was killed", "it hung, and then came SIGTERM"),
    "again": ("after a power cut", "after a failed flush", "after a failed flush of a new root", "after full disks", "killed while it opened", "and the power took something",
              "the same, and before that a root had only been in memory", "a read straight from the disk didn't have what Linux showed"),
    "together": (f"both struck within {CLOSE} steps",),
}


# How many times to go over the work before saying that something in MUST never happened. Where the second fault lands is partly luck.
ROUNDS = 4


def moments(steps, every, seed):
    """At which steps the cases of each round strike. A later round falls between the steps of the first."""
    return [range(1 + (seed + every * n // ROUNDS) % every, steps + 1, every) for n in range(ROUNDS)]


def missing(kind, split, counts):
    """What should have happened by now, and hasn't."""
    wanted = [what.replace("DISK", name) for what in MUST[kind] for name in (SPLITS[split]["names"] if "DISK" in what else ("",))]
    # What was counted can say more than that, and one of these can start like another. The longest that fits is the one that happened.
    happened = {max((what for what in wanted if seen.startswith(what)), key=len, default=None) for seen, k in counts.items() if k}
    return [what for what in wanted if what not in happened]


@contextlib.contextmanager
def ready(kit, split, kind, number, rng, **settings):
    c = Case(kit, split, kind, number, rng, **settings)
    try:
        yield c
        c.no_problems()
        c.is_fine = True
    except (Bad, Refused, Crashed, SystemExit, *GONE) as e:
        what = str(e) if isinstance(e, Bad) else f"{type(e).__name__} {e}"
        raise Bad(f"{what}\n         What happened: {'; '.join(c.story)}\n         The server's log ends with: {c.last_lines()}") from None
    finally:
        c.close()


def dated(work, *given):
    """Does some work, and writes down when it broke."""
    try:
        return work(*given)
    except Exception as e:
        e.at = time.monotonic()
        raise


def one(kit, split, kind, number, step, seed):
    return dated(CASES[kind][0], kit, split, number, step, random.Random(f"{seed}/{split}/{kind}/{number}"))


def known(check, kit):
    return dated(check, kit)


def measure(kit, split):
    """How many steps the work takes when nothing fails. A small database has to have tidied up in that time, or there's little to break."""
    with ready(kit, split, "measure", 0, random.Random(0)) as c:
        c.start()
        started = c.disks.all.step
        c.run(SMALL)
        steps = c.disks.all.step - started
        roots = collections.Counter()
        with open(c.journal, "rb") as f:
            for _, kind, path, offset, _, _, n in plug.records(f):
                if path.endswith("/data") and offset in ROOTS and kind in WRITES and n > started:
                    roots[owner(path, c.root)] += 1
                    if owner(path, c.root) == "1":
                        kit.shop_roots[split].append(n - started)
        for whose in ("1", *(["users"] if SPLITS[split]["users"] else [])):
            need(roots[whose], f"while it worked, {whose} got no new root, so it never tidied up and there's little to break")
        c.kill()
        need(c.look() == "all there", "nothing failed, and it isn't all there")
        return started, steps, roots


def linked(kit):
    """Removing a database whose log someone moved to another disk. The server only deletes what it made, so the links stay, with the files that
    they lead to. It has to say so, and nobody else may ever get that folder."""
    with ready(kit, "log | data", "linked", 2, random.Random(1)) as c:
        c.start()
        client, folder = c.server.client(), c.root / "data/databases/1"
        need(c.writers[0].add(client, 10, c.judge, True) == "yes", "it didn't take a write")
        client.manage("remove_database", database="shop")
        until = time.monotonic() + 20
        while "The folder databases/1 stays, because " not in c.server.log():
            need(time.monotonic() < until, f"the log doesn't say that the folder stays: {c.server.log()[-600:]}")
            time.sleep(0.05)
        client.manage("create_database", database="shop")
        client.ask("create table T (n int); insert into T set n = 1", database="shop")
        client.close()
        for when in ("after the removal", "after a new start"):
            there = {f.name: f.is_symlink() and f.exists() for f in folder.iterdir()}
            need(there == {"log0": True, "log1": True}, f"{when}, this is left of the folder, and it should be two links that lead somewhere: {there}")
            need(c.server.client().ask("select n from T", database="shop")["rows"] == [[1]], f"{when}, the new database with that name doesn't have its row")
            need((code := c.server.stop()) == 0, f"{when}, it didn't stop cleanly, but with {code}")
            c.server.start()
        return "Removing a database with its log on another disk left the links there, and the log said so."


def starts_beside(kit):
    """The server starts while one database's disk hangs, and the others work. That one is all there once its disk is back."""
    with ready(kit, "log | data", "known", 5, random.Random(1)) as c:
        c.disks.break_it(1, HANG, hangs=HANG_FLUSH)
        c.server.begin()
        until = time.monotonic() + 30
        while not c.disks.hanging() and time.monotonic() < until:
            need(c.server.alive(), f"it ended while it started: {c.server.log()}")
            time.sleep(0.01)
        need(c.disks.hanging(), "no disk hung while it started, so this shows nothing")
        until = time.monotonic() + c.kit.patience
        while not c.server.find_port():
            need(c.server.alive() and time.monotonic() < until, f"one database's disk hangs, and after {c.kit.patience} s the server still doesn't listen: {c.server.log()}")
            time.sleep(0.01)
        c.works_beside()
        c.disks.mend()
        c.kill()
        need(c.look() == "all there", "it isn't all there")
        return "The server started while a database's disk hung, and the others worked."


def killed_often(kit, number, data, log, what):
    """Being killed again and again at one moment of opening, after a new root is safe and before the first block of the log says so."""
    with ready(kit, "log | data", "killed", number, random.Random(1)) as c:
        # The server opens its databases side by side, so only this one's steps say where it is. They're counted on a disk of its own.
        c.disks.put(((), (os.path.dirname(data), os.path.dirname(log))))
        c.start()
        c.kill()
        # Opening after a kill takes other steps than after a clean stop, so the second time says where that moment is.
        before = plug.steps(c.journal)
        c.start()
        client = c.server.client()
        c.writers[0].look(client)
        client.close()
        c.kill()
        with open(c.journal, "rb") as f:
            seen = [(n, kind, os.path.relpath(path, c.root), offset) for _, kind, path, offset, _, _, n in plug.records(f) if n > before]
        own = sorted({n for n, _, path, _ in seen if c.disks.of(path) == 1})
        seen = [(own.index(n) + 1, kind, path, offset) for n, kind, path, offset in seen if n in own]
        root = next(n for n, kind, path, offset in seen if kind in WRITES and path == data and offset in ROOTS)
        step = next(n for n, kind, path, _ in seen if n > root and kind in WRITES and path.startswith(log))
        for kills in range(8):
            need(c.start_and_stop_at(step, 1), f"after {kills} kills, it was open before it got to step {step}")
        need(c.look() == "all there", "it isn't all there")
        return f"Being killed eight times at one moment of opening did {what} no harm."


def killed_often_users(kit):
    return killed_often(kit, 3, "data/users/data", "data/users/log", "the server's own database")


def killed_often_shop(kit):
    return killed_often(kit, 4, "data/databases/1/data", "far/1/log", "a database")


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="the server, or it's built first")
    options.add_argument("--tables-check", help="hemolith/tables-check, or it's built first")
    options.add_argument("--only", default="", help="only these kinds of case, such as power,flush")
    options.add_argument("--split", default="", help="only the split with this in its name")
    options.add_argument("--every", type=int, help="every Nth step of the work, for each case. 1 is all of them.")
    options.add_argument("--endings", type=int, default=2, choices=range(1, 5), help="how many ways the power goes at each step")
    options.add_argument("--at-once", type=int, default=12)
    options.add_argument("--seed", type=int, default=1)
    options.add_argument("--one", type=int, help="only the case with this number, to see a problem again. It needs --only and --split too.")
    options.add_argument("--keep", help="a folder for the files of each case that finds a problem")
    given = options.parse_args()
    only = {k for k in given.only.split(",") if k}
    if only - CASES.keys() - {"known"}:
        options.error(f"the kinds are {', '.join(CASES)} and known")
    splits = [split for split in SPLITS if given.split in split]
    if not splits:
        options.error(f"the splits are {' and '.join(SPLITS)}")
    if given.every is not None and given.every < 1 or given.at_once < 1:
        options.error("--every and --at-once are 1 or more")
    kinds = {kind: count for kind, (_, count) in CASES.items() if not only or kind in only}
    checks = (linked, starts_beside, killed_often_users, killed_often_shop) if (not only or "known" in only) and splits[0] == "log | data" else ()
    if not kinds and not checks:
        options.error("the known faults are only looked at in log | data")
    stopped = []
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: sys.exit(143))
    problems, left, began = 0, 0, time.monotonic()
    found, tried, late, cautious = collections.defaultdict(collections.Counter), collections.Counter(), [], 0
    with tempfile.TemporaryDirectory(prefix="hemolith-both-", dir=os.environ.get("CHECK_FOLDER")) as base:
        base = Path(base).resolve()
        program = Path(given.program or build(into=base)).resolve()
        tables_check = Path(given.tables_check or build(into=base / "checker", entry="hemolith.tables_check.main")).resolve()
        kit = Kit(base, program, tables_check)
        kit.endings, kit.keep, kit.every = given.endings, given.keep, given.every
        kit.shop_roots = {split: [] for split in SPLITS}  # the steps of the work that save a new root of the first database
        try:
            with ThreadPoolExecutor(given.at_once) as pool:
                jobs, rounds, planned = [], {}, collections.Counter()

                def next_round(kind, split):
                    """The next cases of this kind, if there's a round left."""
                    numbers = next(rounds[kind, split], ())
                    planned[kind, split] += len(numbers)
                    return [(f"{kind}, {split}, number {n}", (kind, split), pool.submit(one, kit, split, kind, n, step, given.seed)) for n, step in numbers]

                for split in splits if kinds else ():
                    opening, steps, roots = measure(kit, split)
                    print(f"{split}: opening takes {opening} steps and the work {steps}, with {sum(roots.values())} new roots. Those of shop come at {kit.shop_roots[split]}", flush=True)
                    for kind, count in kinds.items():
                        every = given.every or max(1, steps // count)
                        all_rounds = moments(steps, every, given.seed)
                        numbered = enumerate(itertools.chain(*all_rounds))
                        if given.one is None:
                            rounds[kind, split] = iter([list(itertools.islice(numbered, len(r))) for r in all_rounds])
                        else:
                            rounds[kind, split] = iter([[(n, step) for n, step in numbered if n == given.one]])
                        new = next_round(kind, split)
                        if not new:
                            sys.exit(f"{kind}, {split}: there's no case to do, out of {steps} steps")
                        jobs += new
                jobs += [(check.__name__.replace("_", " "), None, pool.submit(known, check, kit)) for check in checks]

                # If it's stopped, it still says what it did. `timeout` stops the programs that this uses too, so a case that breaks after that shows
                # nothing.
                def stop(*_):
                    stopped.append(time.monotonic())
                    for *_, job in jobs:
                        job.cancel()
                for s in (signal.SIGTERM, signal.SIGINT):
                    signal.signal(s, stop)
                # A kind can get another round while this goes on, and then the list gets longer.
                for name, key, job in jobs:
                    try:
                        c = job.result()
                    except CancelledError:
                        left += 1
                        continue
                    except Exception as e:
                        if stopped and e.at > stopped[0]:
                            left += 1
                            continue
                        problems += 1
                        what = f": {str(e)[:1800]}" if isinstance(e, Bad) else f" broke: {''.join(traceback.format_exception(e))[-1200:]}"
                        print(f"PROBLEM  {name}{what}", flush=True)
                        if problems == 12:
                            print("That's enough problems, so the rest isn't tried.", flush=True)
                            for *_, other in jobs:
                                other.cancel()
                        continue
                    if key:
                        tried[key] += 1
                        found[key] += c.found
                        late += c.late
                        cautious += c.cautious
                        if tried[key] == planned[key] and not stopped and (yet := missing(*key, found[key])):
                            new = next_round(*key)
                            if new:
                                print(f"{', '.join(key)}: {len(new)} more cases, because this hasn't happened yet: {', '.join(yet)}", flush=True)
                                jobs += new
                    else:
                        print(c, flush=True)
        finally:
            kit.close()
    is_whole = given.one is None and not problems and not left
    for (kind, split), n in tried.items():
        counts = found[kind, split]
        print(f"{kind}, {split}: {n} cases. " + ", ".join(f"{what}: {k}" for what, k in sorted(counts.items()) if k))
        for what in missing(kind, split, counts) if is_whole else ():
            problems += 1
            print(f"MISSED   {kind}, {split}: this never happened, so the run shows nothing about it: {what}")
    if late:
        print(f"KNOWN    {len(late)} answers came more than {SLACK:.0f} s after their time limit, because a write waits for a hanging disk without end. The latest took {max(late):.1f} s.")
    if cautious:
        print(f"KNOWN    {cautious} writes heard that nobody knows whether they're saved, though their save had waited behind one that failed, and nothing of them had reached the log.")
    print(f"{sum(tried.values())} cases in {time.monotonic() - began:.0f} s, seed {given.seed}")
    if problems:
        sys.exit(f"{problems} problems")
    if stopped or left:
        sys.exit(f"Nothing broke a promise, but it was stopped with {left} cases to go")
    print("Every promise was kept." if tried else "Only the known faults were looked at.")


if __name__ == "__main__":
    main()
