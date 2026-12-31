#!/usr/bin/env python3
"""Compares what a client told its app with what the server really did, while a proxy spoils their connection.

    histories.py                      every check, with the Blood driver
    histories.py --driver stub        the same, with the driver written in Python
    histories.py --mistakes           plants one mistake at a time in the Python driver, and fails if nothing notices

`add 4^k` adds a different power of four for each write, so the server's total, written in base 4, says how many
times each one happened. See `RULES` for what has to be true.
"""

import argparse
import json
import multiprocessing
import os
import random
import re
import struct
import sys
import threading
import time
import traceback
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

import typed
from programs import STUB, Driver, Stopped, add_arguments, ready
from proxy import BAD_GATEWAY, BROKEN_PAGE, EMPTY, GATEWAY_TIMEOUT, RUBBISH, WRONG_PAGE, Fault, Proxy, http, refusal
from stub_driver import MISTAKES, v7

from answers import order  # noqa: E402  (typed.py puts the server's checks on the path)
from client import Server  # noqa: E402

RULES = {
    "twice": "A write never happens more than once.",
    "didn't happen": "A write that worked happened.",
    "did happen": "A write that was refused, or had no answer, didn't happen.",
    "wrong ID": "An unknown write comes with the ID it was sent with.",
    "two forms": "Every copy of a request is the same, byte for byte.",
    "wrong answer": "An answer that worked is whole, and it's the answer to that request.",
    "tries": "There are never more tries than the limit, or than the driver says.",
    "time": "Nothing takes longer than its time limit.",
    "went on": "An error that won't go away isn't tried again.",
    "gave up": "One thing going wrong isn't the end, if another try can fix it.",
    "wrong ending": "The ending is the one that shared rules give for what the client saw.",
    "not settled": "Asking again with the same ID says what happened.",
    "password": "The password is never in anything the driver says, or in the process list.",
    "mixed up": "A connection that had part of a request is never used for another one.",
    "stopped": "The driver never stops or hangs.",
}
NEVER_FIXED = (400, 401, 403, 404, 409, 413, 422)
SLACK = 2.0             # Seconds a busy machine can add to a time limit.
CLOSED = Fault("cut_reply", 0)
TYPES = (typed.RowId, str, Decimal, date.fromisoformat, typed.Choice, int)


@dataclass
class Asked:
    """One request, what the proxy was told to do to it, and what came back."""

    do: str
    query: str
    adds: int = 0               # What the total grows by if it happens.
    faults: tuple = ()
    write_id: str | None = None # Only if the app gives one.
    before: int = 0             # How many times it had happened before the driver was asked.
    more: dict = field(default_factory=dict)
    tag: int = 0
    at: float = 0.0
    times: int = 0              # How often it happened, before and since.
    said: object = None
    copies: list = field(default_factory=list)

    @property
    def writes(self):
        return self.do in ("write", "structure")

    def body(self):
        asked = {"database": "shop", "query": self.query, "parameters": {"tag": self.tag, **self.more}}
        if self.write_id:
            asked["write_id"] = self.write_id
        return json.dumps(asked)

    def __str__(self):
        shown = ", ".join(f"{f.kind}{f' at {f.at}' if f.at else ''}{f' {f.ms} ms' if f.ms else ''}{' reset' if f.reset else ''}"
                          f"{' reaches' if f.reaches else ''}{' ' + f.page[:60].decode('latin-1').splitlines()[0] if f.page else ''}" for f in self.faults)
        copies = ", ".join(f"at {1000 * (c.at - self.at):.0f} ms {'whole' if c.reached else 'not whole'}"
                           f"{f', answered in {1000 * c.took:.0f} ms' if c.took is not None else ''}" for c in self.copies)
        return f"{self.do} {self.query!r}{' with its own ID' if self.write_id else ''}, faults [{shown}], copies [{copies}], said {self.said}"


def note_freezes(folder, who, go_on):
    """Calls `go_on`, which should take 0.05 s, until it gives False. Writes down each time that it took far too long.

    The second file only has the time of the last call, to show a freeze that isn't over yet."""
    last = time.monotonic()
    with open(folder / f"{who}.freezes", "a", buffering=1) as freezes, open(folder / f"{who}.last", "wb", buffering=0) as latest:
        os.pwrite(latest.fileno(), struct.pack("d", last), 0)
        while go_on():
            now = time.monotonic()
            if now - last > 0.15:
                freezes.write(f"{last} {now}\n")
            last = now
            os.pwrite(latest.fileno(), struct.pack("d", last), 0)
    (folder / f"{who}.last").unlink()


def watch(folder):
    """Notes each time that a processor was late to wake a thread that only sleeps. It runs until it's killed.

    A busy machine can freeze everything on a processor for seconds. Without this, that looks like a slow client."""
    def one(cpu):
        os.sched_setaffinity(0, {cpu})
        note_freezes(folder, f"processor-{cpu}", lambda: time.sleep(0.05) or True)

    for cpu in os.sched_getaffinity(0):
        threading.Thread(target=one, args=(cpu,), daemon=True).start()
    threading.Event().wait()


def held_up(folder, but_not, start, end):
    """How long the three longest freezes between two times were, together. A machine that's only slow excuses very little."""
    time.sleep(0.2)         # One that's only just woken up has to write its line.
    lost = []
    for path in folder.iterdir():
        if path.suffix not in (".freezes", ".last") or but_not(path.stem):
            continue
        if path.suffix == ".last":
            found = path.read_bytes()       # It's empty if its watcher has only just started.
            times = [(*struct.unpack("d", found), time.monotonic())] if len(found) == 8 else []
        else:
            times = [tuple(map(float, line.split())) for line in path.read_text().splitlines()]
        for slept, woke in times:
            if woke - slept > 0.15:
                lost.append(max(0.0, min(end, woke) - max(start, slept)))
    return sum(sorted(lost)[-3:])


class Bench:
    """A stand-in, a proxy in front of it, and a driver that only knows the proxy."""

    def __init__(self, stand_in, command, folder, **settings):
        self.stand_in, self.command, self.folder = stand_in, command, folder
        self.settings = {"tries": 6, "total_ms": 5_000, "time_limit_ms": 4_000, "extra_wait_ms": 500, "first_wait_ms": 1,
                         "longest_wait_ms": 4, "threads": 4} | settings
        self.failures, self.endings, self.last_tag, self.runs = [], defaultdict(Counter), 0, 0
        self.driver, self.secrets = None, ()

    def __enter__(self):
        for last in (False, False, True):
            try:
                self.server = Server(self.stand_in, connections=200).__enter__()
                break
            except SystemExit:      # It has ten seconds to start. On a very busy machine that isn't always enough.
                if last:
                    raise
        self.proxy = Proxy(self.server.port)
        password = self.server.passwords["ann"]
        self.secrets = password, typed.small.basic("ann", password).split(" ")[1]
        self.direct = typed.Typed(self.server.port, "ann", self.server.passwords["ann"], timeout=30)
        self.canary, self.over = typed.Typed(self.server.port, "ann", self.server.passwords["ann"], timeout=30), False
        self.name, freezes = f"stand-in-{self.server.port}", Path(self.folder) / "freezes"
        freezes.mkdir(exist_ok=True)
        threading.Thread(target=note_freezes, args=(freezes, self.name, self.is_there), daemon=True).start()
        self.start()
        return self

    def is_there(self):
        """Asks the stand-in something small, with nothing in between."""
        time.sleep(0.05)
        try:
            self.canary.whole(json.dumps({"database": "shop", "query": "select total", "parameters": {}}).encode())
        except (typed.NotRun, typed.Unsure, OSError):
            pass
        return not self.over

    def start(self, **settings):
        """Starts the driver, or another one with other settings."""
        self.stop()
        self.settings |= settings
        self.driver = Driver(self.command, f"127.0.0.1:{self.proxy.port}", "ann", self.server.passwords["ann"], self.folder, **self.settings)
        if self.proxy.listener is not None:
            self.driver.ask("read", self.send(Asked("read", "select total")).body())     # So nothing below is timed while it starts.

    def stop(self):
        if self.driver is not None:
            driver, self.driver = self.driver, None
            said = Path(f"/proc/{driver.process.pid}/cmdline").read_bytes() + Path(driver.errors.name).read_bytes()
            if any(s.encode() in said for s in self.secrets):
                self.fail("password", "It's in the driver's command or its standard error")
            code = driver.close()
            if code:
                self.fail("stopped", f"The driver ended with {code}")

    def __exit__(self, *_):
        self.over = True
        self.stop()
        self.proxy.close()
        for problem in self.proxy.problems:
            self.fail("stopped", f"The proxy itself failed: {problem}")
        self.server.__exit__()

    def fail(self, rule, text):
        assert rule in RULES, rule
        self.failures.append((rule, text))

    def total(self):
        """The server's own total, once it has nothing left to do."""
        until = time.monotonic() + 20
        while any(c.fault.kind == "late" and not c.reached and time.monotonic() - c.at < c.fault.ms / 1000 + 1 for c in list(self.proxy.seen)):
            if time.monotonic() > until:
                break
            time.sleep(0.002)
        self.proxy.stop_and_wait()
        found = int(self.direct.ask("select total").rows[0][0])
        self.proxy.go_on()
        return found

    def send(self, asked):
        """Tells the proxy what to do with a request. One that's asked again keeps its tag, because the server compares all of it."""
        if not asked.tag:
            self.last_tag += 1
            asked.tag = self.last_tag
        self.proxy.plan(asked.tag, asked.faults)
        return asked

    def drive(self, asked):
        limit, asked.at = self.settings["total_ms"] / 1000, time.monotonic()
        asked.said = self.driver.ask(asked.do, asked.body(), timeout=limit + 30)
        return asked

    def one(self, do, query, *faults, adds=0, write_id=None, group="one fault", arrivals=(), after=None, **more):
        """Asks one thing on its own, and checks everything that's always true. `after` is a write to ask about again."""
        if after is not None:
            write_id = after.said.write_id
        asked = self.send(Asked(do, query, adds, faults, write_id, after.times if after else 0, more, after.tag if after else 0))
        self.proxy.arrivals.extend(arrivals)
        total = self.total()
        self.drive(asked)
        self.last_total = self.total()
        self.look_at([asked], self.last_total - total, group)
        self.proxy.arrivals.clear()
        return asked

    def look_at(self, batch, grown, group):
        """Checks a batch of requests against how much the server's total grew."""
        self.runs += 1
        if self.proxy.mixed_up:
            self.proxy.mixed_up = 0
            self.fail("mixed up", f"The server took a request for the rest of the one before: {[str(a)[:300] for a in batch]}")
        for asked in batch:
            asked.copies = self.proxy.copies_of(asked.tag)
            self.endings[group][asked.said.outcome] += 1
            self.check_copies(asked)
            self.check_ending(asked)
        left = grown
        for asked in sorted((a for a in batch if a.adds), key=lambda a: -a.adds):
            # Each write is a digit in base 4. The one with the most is worth more than the rest together.
            times, left = divmod(left, asked.adds) if asked.adds > 1 or len(batch) == 1 else (left, 0)
            self.check_count(asked, times + asked.before)
        if left:
            self.fail("twice", f"The total grew by {left} more than the writes can explain: {[str(a) for a in batch]}")

    def check_copies(self, asked):
        said, copies = asked.said, asked.copies
        if len({c.body for c in copies}) > 1:
            self.fail("two forms", f"{asked}: {[c.body[:300] for c in copies]}")
        if len(copies) > (said.tries or 0) or (said.tries or 0) > self.settings["tries"]:
            self.fail("tries", f"{len(copies)} copies with a limit of {self.settings['tries']}: {asked}")
        names = [c.name for c in copies]
        if None in names or len(set(names)) < len(names) or not all(re.fullmatch("[0-9A-Za-z-]{1,64}", n) for n in names):
            self.fail("two forms", f"Every try needs its own Hemolith-Request, and they were {names}: {asked}")
        if asked.writes and any(c.write_id is None or (asked.write_id or c.write_id) != c.write_id for c in copies):
            self.fail("two forms", f"A write was sent without its ID: {asked}")
        limit = self.settings["total_ms"] / 1000 + SLACK
        if said.seconds > limit and said.seconds <= limit + self.held_up(asked):
            self.endings["too busy"]["yes"] += 1
        elif said.seconds > limit:
            self.fail("time", f"It took {said.seconds:.2f} s with a limit of {self.settings['total_ms']} ms: {asked}")

    def held_up(self, asked):
        def another(who):
            return who.startswith("stand-in") and who != self.name
        return held_up(Path(self.folder) / "freezes", another, asked.at, asked.at + asked.said.seconds)

    def check_ending(self, asked):
        said = asked.said
        if any(s in said.line for s in self.secrets):
            self.fail("password", str(asked))
        if said.outcome == "worked":
            try:
                self.check_answer(asked, said.answer)
            except (typed.Bad, ValueError, TypeError, IndexError) as e:
                self.fail("wrong answer", f"{e!r}: {asked}")
        elif said.outcome == "unknown" and not asked.writes:
            self.fail("wrong ending", f"A read can't be unknown: {asked}")
        elif said.outcome not in ("refused", "no_answer", "unknown"):
            self.fail("wrong ending", f"There's no such ending: {asked}")
        if said.outcome in ("worked", "unknown") and asked.writes:
            ids = {c.write_id for c in asked.copies} | ({asked.write_id} if asked.write_id else set())
            if ids and {said.write_id} != ids or not re.fullmatch("[0-9a-f-]{14}7[0-9a-f-]{21}", said.write_id or ""):
                self.fail("wrong ID", f"It said {said.write_id} and sent {ids}: {asked}")
        if said.outcome != "worked" and not (said.code and said.message):
            self.fail("wrong ending", f"It needs a code and a message: {asked}")
        rows = re.fullmatch("select rows ([0-9]+)", asked.query)
        if said.rows_before is not None and rows and said.rows_before > int(rows[1]):
            self.fail("wrong answer", f"It says {said.rows_before} rows were given: {asked}")

    def check_answer(self, asked, answer):
        words = asked.query.removeprefix("select ").split(" ")
        if words[0] == "rows":
            n = int(words[1])
            want = [tuple(make(v) for make, v in zip(TYPES, order(i))) for i in range(n)]
            right = (answer.rows or []) == want and answer.changed == 0
        elif words[0] == "total":
            right = answer.changed == 0 and [c.name for c in answer.columns] == ["total"] and answer.rows[0][0].isdigit() and len(answer.rows) == 1
        elif words[0] == "add":
            right = answer.changed == asked.adds and len(answer.rows) == 1 and int(answer.rows[0][0]) >= asked.adds
        elif words[0] == "flush":
            right = answer.changed == asked.adds and answer.rows == [("yes",)]
        elif words[0] == "pad":
            right = answer.changed == asked.adds and answer.rows == [("x" * int(words[2]),)]
        else:
            right = False           # Everything else is always refused.
        if not right:
            self.fail("wrong answer", str(asked))

    def check_count(self, asked, times):
        asked.times = times
        outcome = asked.said.outcome
        if times > 1:
            self.fail("twice", f"It happened {times} times: {asked}")
        elif outcome == "worked" and times == 0:
            self.fail("didn't happen", str(asked))
        elif outcome in ("refused", "no_answer") and times:
            self.fail("did happen", str(asked))

    def expect(self, asked, outcomes, codes=None, copies=None, rule="wrong ending"):
        """Checks an ending that's known beforehand. What it is can depend on time, so it says nothing if the machine was too busy."""
        said = asked.said
        self.endings["too busy"]["no"] += 1
        found = len(self.failures)
        if (said.outcome not in ((outcomes,) if isinstance(outcomes, str) else outcomes)
                or codes and said.code not in ((codes,) if isinstance(codes, str) else codes)):
            self.fail(rule, f"It should be {outcomes} {codes or ''}: {asked}")
        if copies is not None and len(asked.copies) != copies:
            self.fail("went on" if len(asked.copies) > copies else "gave up", f"There should be {copies} copies: {asked}")
        if len(self.failures) > found and self.held_up(asked) > self.settings["total_ms"] / 4000:
            del self.failures[found:]
            self.endings["too busy"]["yes"] += 1
        return asked

    def recovers(self, asked, copies=None):
        """One fault that another try can fix. An app that was already given rows can't have them taken back, so that's an error."""
        said = asked.said
        if asked.do == "read_each" and said.outcome == "no_answer" and said.rows_before and len(asked.copies) == 1:
            return asked
        return self.expect(asked, "worked", copies=copies, rule="gave up")

    def settle(self, unknown, group, total):
        """Asks again about writes whose ending isn't known, with nothing spoiled this time. `total` is what it was when they ended.
        Gives the last thing said about each, and how much the total has grown since."""
        batch = []
        for old in unknown:
            until = time.monotonic() + 20
            while True:         # With a small time limit, a busy machine can lose a good reply too.
                again = Asked(old.do, old.query, old.adds, (), old.said.write_id, 0, old.more, old.tag)
                self.drive(self.send(again))
                if again.said.outcome != "unknown" or without_trouble(again) == ("unknown",) or time.monotonic() > until:
                    break
            batch.append(again)
        grown = self.total() - total
        for old, again in zip(unknown, batch):
            again.copies = self.proxy.copies_of(again.tag)
            if without_trouble(again) != ("unknown",):
                self.endings[group][again.said.outcome] += 1
            good = [c for c in again.copies if c.took is not None and c.took < self.settings["time_limit_ms"] / 2000]
            if again.said.outcome == "unknown" and again.copies and not good:
                self.endings["too busy"]["yes"] += 1        # The server never answered in time, so the client couldn't know.
            elif again.said.outcome not in without_trouble(again) or old.query.startswith("flush") and again.said.outcome != "worked":
                self.fail("not settled", f"{old}, and then {again}")
        return batch, grown


# --- One thing going wrong ---------------------------------------------------------------------------

# Errors that mean the same however often the request is sent.
STAY = [(400, "syntax"), (401, "bad_login"), (403, "not_allowed"), (404, "unknown_database"), (409, "unique_clash"), (413, "too_big"), (422, "work_limit")]
MAYBE = {"maybe_done": True}
UNSURE = [(409, "write_id_too_old", MAYBE), (409, "write_id_reused", {}), (500, "damaged_reply", MAYBE), (500, "saved_without_answer", MAYBE), (500, "flush_failed", MAYBE),
          (409, "no_marks", {"settled": None, "maybe_done": None}), (409, "both_marks", {"settled": True, "maybe_done": True}),
          # A 500 means that something broke, so it can't be sure of anything, whatever its marks say.
          (500, "not_done", {}), (500, "never_done", {"settled": True})]
QUICK = [CLOSED, Fault("cut_reply", 0, reset=True), Fault("cut_reply", 60), Fault("cut_reply", -1), Fault("cut_request", 100), Fault("cut_request", -1),
         Fault("longer"), Fault("unended"), Fault("old"), Fault("old", reaches=True), Fault("short", 40), Fault("short", -1), Fault("page", page=BAD_GATEWAY), Fault("page", page=GATEWAY_TIMEOUT, reaches=True),
         Fault("page", page=BROKEN_PAGE, reaches=True), Fault("page", page=WRONG_PAGE), Fault("page", page=EMPTY, reaches=True), Fault("page", page=RUBBISH),
         Fault("page", page=refusal(503, "busy")), Fault("page", page=refusal(408, "too_slow")), Fault("page", page=refusal(504, "too_slow")),
         Fault("page", page=BAD_GATEWAY[:-20], reaches=True), Fault("page", page=refusal(503, "busy")[:-9])]


def one_fault(b):
    """Anything that another try can fix has to be fixed, for reads and writes."""
    b.one("write", "add 1", adds=1)
    for fault in QUICK:
        for do, query, adds in (("write", "add 1", 1), ("structure", "pad 1 3000", 1), ("read", "select rows 40", 0), ("read_each", "select rows 40", 0)):
            b.recovers(b.one(do, query, fault, adds=adds), copies=2)
    for fault in (PASS_SLOWLY, Fault("late", ms=60), Fault("twice"), Fault("leftover"), Fault("twice", names=False), Fault(names=False)):
        for do, query, adds in (("write", "add 1", 1), ("read", "select rows 40", 0)):
            # A client can refuse a reply that doesn't name its request, and ask again.
            b.expect(b.one(do, query, fault, adds=adds), "worked", copies=1 if fault.names else None, rule="gave up")


PASS_SLOWLY = Fault("slow", 100, 60)


def errors_that_stay(b):
    """The client stops at once, and says what the server said."""
    for status, code in STAY:
        page = Fault("page", page=refusal(status, code))
        for do, query, adds in (("write", "add 1", 1), ("read", "select total", 0), ("read_each", "select rows 3", 0)):
            b.expect(b.one(do, query, page, adds=adds), "refused", code, copies=1)
    for do, query in (("read", "select fail after 1"), ("read", "select fail after 5000"), ("read_each", "select fail after 5000"), ("write", "clash 1"), ("write", "refuse")):
        b.expect(b.one(do, query), "refused", copies=1)
    b.expect(b.one("read", "add 1", adds=1), ("refused", "no_answer"), copies=0)     # Not a read, so it never goes out.


def errors_nobody_knows(b):
    """With these, a write may have happened. A client can say so, or ask again with the same ID and find out."""
    for status, code, marks in UNSURE:
        for reaches in (False, True):
            page = Fault("page", page=refusal(status, code, **marks), reaches=reaches)
            asked = b.one("write", "add 1", page, adds=1)
            if asked.said.outcome != "worked":
                b.expect(asked, "unknown", code, copies=1)
            settled(b, asked)
    b.expect(b.one("read", "select total", Fault("page", page=refusal(500, "flush_failed", **MAYBE))), ("refused", "no_answer", "worked"))
    b.expect(b.one("write", "old"), "unknown", "write_id_too_old")
    settled(b, b.expect(b.one("write", "flush 1 5 fails", adds=1), ("unknown", "worked")))


def settled(b, asked):
    """Asks again, and checks that it has happened once by then."""
    if asked.said.outcome == "unknown":
        happened = asked.times
        _, grown = b.settle([asked], "asked again", b.last_total)
        if happened + grown != 1:
            b.fail("twice" if happened + grown > 1 else "not settled", f"It happened {happened + grown} times after asking again: {asked}")


def later_refusals(b):
    """A refusal of the second copy says nothing about the first, unless it's settled."""
    for first in (CLOSED, Fault("cut_request", 100)):
        for status, code in ((401, "bad_login"), (403, "not_allowed"), (409, "unique_clash"), (413, "too_big"), (422, "work_limit"), (507, "disk_full")):
            asked = b.one("write", "add 1", first, Fault("page", page=refusal(status, code)), adds=1)
            settled(b, b.expect(asked, "unknown", copies=2))
        busy = [Fault("page", page=refusal(503, "busy"))] * b.settings["tries"]
        settled(b, b.expect(b.one("write", "add 1", first, *busy, adds=1), "unknown", copies=b.settings["tries"]))
    b.expect(b.one("write", "add 1", Fault("cut_request", 100), Fault("page", page=refusal(409, "unique_clash", settled=True)), adds=1), "refused", "unique_clash", copies=2)
    b.expect(b.one("write", "refuse", CLOSED), "refused", "refused", copies=2)
    b.expect(b.one("write", "clash 1", CLOSED, adds=1), "unknown", "clash", copies=2)


def replies_to_others(b):
    """An old reply can turn up in place of the right one. Unless it names this request, it says nothing about a write, even if it's settled."""
    tries = b.settings["tries"]
    nameless = refusal(409, "old_refusal", settled=True)
    others = refusal(409, "old_refusal", "Hemolith-Request: 0123456789abcdef", settled=True)
    worked = http(200, '{"changed":9,"complete":true}')
    for page in (nameless, others, worked, refusal(503, "busy"), BAD_GATEWAY):
        for first in ((), (CLOSED,)):
            for reaches in (False, True):
                for on_a_new_connection in (False, True):
                    if on_a_new_connection:
                        b.proxy.close_all()
                    old = Fault("page", page=page, reaches=reaches, names=False)
                    b.expect(b.one("write", "add 1", *first, old, adds=1), "worked", copies=len(first) + 2, rule="gave up")
    for page in (nameless, others):
        # The reply is lost, and an old refusal comes for the last try. Then the app asks again with the same ID, and it has happened once.
        old = Fault("page", page=page, names=False)
        b.start(tries=2)
        settled(b, b.expect(b.one("write", "add 1", CLOSED, old, adds=1), "unknown", copies=2))
        b.start(tries=1)
        settled(b, b.expect(b.one("write", "add 1", Fault("page", page=page, names=False, reaches=True), adds=1), "unknown", copies=1))
        b.start(tries=tries)
    b.expect(b.one("read", "select total", *[Fault("page", page=others, names=False)] * tries), "no_answer", copies=tries)


def given_ids(b):
    """An ID from the app may be from a write that happened long ago."""
    def happened():
        asked = b.one("write", "add 1", *[CLOSED] * b.settings["tries"], adds=1)
        return b.expect(asked, "unknown", copies=b.settings["tries"])

    busy = Fault("page", page=refusal(503, "busy"))
    b.expect(b.one("write", "add 1", adds=1, write_id=str(v7())), "worked", copies=1)
    b.expect(b.one("write", "refuse", write_id=str(v7())), "refused", "refused", copies=1)
    b.expect(b.one("write", "clash 1", adds=1, write_id=str(v7())), "unknown", "clash", copies=1)
    for first in ([], [busy], [CLOSED], [busy, CLOSED, busy]):
        b.expect(b.one("write", "add 1", *first, adds=1, after=happened()), "worked", copies=len(first) + 1)
    for faults in ([busy] * b.settings["tries"], [Fault("page", page=refusal(401, "bad_login"))], [Fault("page", page=refusal(413, "too_big"))]):
        b.expect(b.one("write", "add 1", *faults, adds=1, after=happened()), "unknown", copies=len(faults))
    asked = b.one("write", "add 1", busy, adds=1, after=happened())
    b.expect(asked, "worked", copies=2)


def limits(b):
    """Tries and time run out, and then the ending says what's known."""
    tries = b.settings["tries"]
    busy, waits = Fault("page", page=refusal(503, "busy")), Fault("page", page=refusal(503, "busy", "Retry-After: 1"))
    b.expect(b.one("write", "add 1", *[busy] * tries * 2, adds=1), "refused", "busy", copies=tries)
    b.expect(b.one("read", "select total", *[busy] * tries * 2), ("refused", "no_answer"), "busy", copies=tries)
    b.expect(b.one("read", "select total", *[CLOSED] * tries * 2), "no_answer", copies=tries)
    settled(b, b.expect(b.one("write", "add 1", *[CLOSED] * tries * 2, adds=1), "unknown", copies=tries))
    asked = b.expect(b.one("write", "add 1", waits, adds=1), "worked", copies=2)
    if len(asked.copies) == 2 and asked.copies[1].at - asked.copies[0].at < 0.99:
        b.fail("went on", f"The server said to wait 1 second, and it waited {asked.copies[1].at - asked.copies[0].at:.3f}: {asked}")
    b.start(total_ms=700, time_limit_ms=500, extra_wait_ms=200)      # One try can take all of it.
    settled(b, b.expect(b.one("write", "add 1", Fault("drop"), adds=1), "unknown"))
    b.expect(b.one("read", "select total", Fault("drop")), "no_answer")
    settled(b, b.expect(b.one("write", "add 1", Fault("late", ms=3_000), adds=1), "unknown"))
    b.expect(b.one("read", "select rows 40", Fault("slow", 300, 3_000)), "no_answer")
    b.expect(b.one("write", "add 1", *[waits] * 9, adds=1), "refused", "busy")
    b.start(tries=12)       # Only the time can stop it now.
    settled(b, b.expect(b.one("write", "add 1", *[Fault("drop")] * 12, adds=1), "unknown"))
    b.start(tries=tries, total_ms=4_000, time_limit_ms=200, extra_wait_ms=100)     # Now there's time for another.
    b.expect(b.one("write", "add 1", Fault("drop"), adds=1), "worked", copies=2)
    b.expect(b.one("read", "select total", Fault("drop"), Fault("late", ms=600)), "worked", copies=3)


def connections(b):
    """Connections that never open, close while they wait, or end part way through a big request."""
    tries = b.settings["tries"]
    b.one("write", "add 1", adds=1)
    for reset in (False, True):
        for do, query, adds in (("write", "add 1", 1), ("read", "select total", 0)):
            b.one(do, query, adds=adds)
            b.proxy.close_all(reset)
            b.expect(b.one(do, query, adds=adds), "worked", copies=1, rule="gave up")
    b.proxy.refuse()
    b.proxy.close_all()
    b.expect(b.one("write", "add 1", adds=1), "no_answer", copies=0)
    b.expect(b.one("read", "select total"), "no_answer", copies=0)
    b.expect(b.one("write", "add 1", adds=1, write_id=str(v7())), "unknown", copies=0)
    b.start(first_wait_ms=60, longest_wait_ms=60, tries=12)
    timer = threading.Timer(0.15, b.proxy.listen)
    timer.start()
    b.expect(b.one("write", "add 1", adds=1), "worked", copies=1, rule="gave up")
    timer.join()
    b.start(first_wait_ms=1, longest_wait_ms=4, tries=tries)
    big = "x" * 3_000_000
    for at in (0, 1, 50, 100_000, 2_000_000):
        for reset in (False, True):
            for do, query, adds in (("write", "add 1", 1), ("read", "select total", 0)):
                b.proxy.close_all()
                b.expect(b.one(do, query, adds=adds, arrivals=[(at, reset, None)], big=big), "worked", copies=1, rule="gave up")
    # The server can say no before it has read everything.
    for do, query, adds in (("write", "add 1", 1), ("read", "select total", 0)):
        b.proxy.close_all()
        b.expect(b.one(do, query, adds=adds, arrivals=[(5_000, False, refusal(413, "body_too_big", "Connection: close"))], big=big), "refused", "body_too_big", copies=0)
        # This one stays open, and takes what comes next for the rest of the same request.
        b.proxy.close_all()
        b.expect(b.one(do, query, adds=adds, arrivals=[(5_000, False, refusal(413, "body_too_big"), True)], big=big * 4), "refused", "body_too_big", copies=0)
        b.expect(b.one(do, query, adds=adds), "worked", copies=1, rule="gave up")


def bytes_left_over(b):
    """Anything after the end of a reply belongs to nobody. It's worst when the server can't name its replies."""
    for names in (True, False):
        for kind in ("twice", "leftover"):
            for _ in range(5):
                b.one("write", "add 1", Fault(kind, names=names), adds=1)
                b.one("read", "select rows 7", Fault(kind, names=names))
                b.one("write", "add 4", Fault(kind, names=names), adds=4)
                b.one("read", "select total", Fault(kind, names=names))


def rows_and_then_nothing(b):
    """A big answer that stops part way. An app that was given rows has to hear that they count for nothing."""
    whole = b.one("read_each", "select rows 8000")
    size = len(whole.copies[0].reply)
    for at in [size * i // 12 for i in range(12)] + [-1, -3, -5, -8, -20, -60]:
        for do in ("read", "read_each"):
            b.recovers(b.one(do, "select rows 8000", Fault("cut_reply", at)), copies=2)


def pages_with_the_password(b):
    """A proxy's error page can show the request it was sent, with the login and all. A client can't pass that on."""
    password, login = b.secrets
    shown = f"POST /query HTTP/1.1\r\nAuthorization: Basic {login}\r\n{password}"
    for page in (http(502, f"<pre>{shown}</pre>", "text/html"), http(500, shown, "text/plain"), http(200, json.dumps({"rows": shown})), http(200, f'{{"{password}":'),
                 http(400, json.dumps({"error": shown})), f"HTTP/1.1 {password}\r\n\r\n".encode(), http(200, shown, "text/plain", f"Transfer-Encoding: {password}"), login.encode()):
        for do, query, adds in (("write", "add 1", 1), ("read", "select total", 0), ("read_each", "select total", 0)):
            asked = b.one(do, query, *[Fault("page", page=page, reaches=True)] * b.settings["tries"], adds=adds)
            b.expect(asked, "unknown" if adds else "no_answer")
            settled(b, asked)


SCENES = [pages_with_the_password, one_fault, errors_that_stay, errors_nobody_knows, later_refusals, replies_to_others, given_ids, limits, connections, bytes_left_over, rows_and_then_nothing]

CUTS = [("write", "add 1", 1), ("structure", "add 1", 1), ("read", "select total", 0), ("read_each", "select rows 2", 0)]


def cuts(b, which, side, reset, part, parts):
    """Cuts a small exchange after every byte. The client has to get over it by itself, every time."""
    do, query, adds = CUTS[which]
    seen = b.one(do, query, adds=adds).copies[0]
    length = seen.length if side == "cut_request" else len(seen.reply)
    for at in range(part, length + 1, parts):
        asked = b.one(do, query, Fault(side, at, reset=reset), adds=adds, group="every cut")
        whole = side == "cut_reply" and at == length and not reset
        copies = None if side == "cut_reply" and at == length else 1 if whole else 2
        b.recovers(asked, copies)


def chunk_cuts(b, which):
    """The same around the edges of every chunk of a big answer, and through all of its end."""
    seen = b.one("read", "select rows 3000").copies[0]
    reply = seen.reply
    if b"chunked" not in reply[:400]:
        b.fail("stopped", "This needs an answer in chunks, and it didn't come in any")
        return
    at, edges = reply.find(b"\r\n\r\n") + 4, set()
    while at < len(reply):
        line = reply.find(b"\r\n", at)
        edges |= set(range(at - 3, line + 5))
        at = line + 2 + int(reply[at:line], 16) + 2
    edges = sorted(e for e in edges | set(range(len(reply) - 60, len(reply))) if 0 <= e < len(reply))
    for at in edges[which::4]:
        asked = b.one("read", "select rows 3000", Fault("cut_reply", at), group="every cut")
        # The last two bytes only end a list of trailers that isn't there. Taking the answer without them is all right too.
        b.expect(asked, "worked", copies=2 if at < len(reply) - 2 else None, rule="gave up")


# --- Many things going wrong -------------------------------------------------------------------------

MOODS = {"calm": 0.0, "one": 0.0, "rough": 0.35, "awful": 0.75}


def some_fault(rng, total_ms, writes):
    # Nobody can tell that an old reply without a name isn't for this read. For a write, it has to be unclear.
    names = not (writes and rng.random() < 0.3)
    at = rng.choice([0, rng.randrange(500), rng.randrange(500), -rng.randrange(1, 40)])
    reset, reaches = rng.random() < 0.3, rng.random() < 0.5
    kind = rng.choices(["cut_request", "cut_reply", "drop", "late", "slow", "short", "twice", "leftover", "old", "swap", "page", "longer", "unended"],
                       [3, 5, 0.5, 1.5, 1, 1, 1, 1, 2, 3, 5, 0.5, 0.5])[0]
    if kind in ("late", "slow"):
        return Fault(kind, at, ms=rng.choice([5, 30, total_ms // 2, total_ms + 200]), reset=reset)
    if kind == "swap":
        return Fault(kind, ms=rng.choice([5, 50]))
    if kind == "page":
        made_up = rng.choice([BAD_GATEWAY, GATEWAY_TIMEOUT, BROKEN_PAGE, WRONG_PAGE, EMPTY, RUBBISH, refusal(500, "flush_failed", maybe_done=True)])
        # The server only says these before it has run anything.
        early = rng.choice([refusal(503, "busy"), refusal(503, "busy"), refusal(503, "busy", "Retry-After: 0"), refusal(408, "too_slow"), refusal(401, "bad_login")])
        return Fault(kind, page=made_up, reaches=reaches, names=names) if rng.random() < 0.6 else Fault(kind, page=early, names=names)
    return Fault(kind, at, reset=reset, reaches=reaches, names=names or kind != "old")


def some_request(rng, k):
    """A write that's digit `k`, or a read if `k` is None."""
    if k is None:
        return Asked(*rng.choice([("read", "select total"), ("read", f"select rows {rng.randrange(1, 60)}"), ("read_each", f"select rows {rng.randrange(1, 60)}"),
                                  ("read", "select rows 4000"), ("read_each", "select rows 4000")]))
    do, adds = rng.choices(["write", "structure"], [9, 1])[0], 4**k
    kind = rng.choices(["add", "pad", "refuse", "clash", "full"], [14, 3, 1, 1, 1])[0]
    if kind in ("refuse", "full"):
        return Asked(do, kind)
    # `flush` isn't here, because the stand-in runs it twice if two copies overlap.
    return Asked(do, f"{kind} {adds}" + (f" {rng.choice([10, 3_000, 90_000])}" if kind == "pad" else ""), adds)


def without_trouble(asked):
    """How a request ends if nothing goes wrong on the way."""
    kind = asked.query.split(" ")[0]
    if kind in ("clash", "full"):
        # The server doesn't keep these refusals, so they can't speak for an ID the app gave.
        return ("unknown",) if asked.write_id else ("refused",)
    return ("refused",) if kind == "refuse" else ("worked", "unknown") if kind == "flush" else ("worked",)


def history(b, rng, mood):
    """A batch of writes and reads at once, then the questions that are left."""
    total_ms, p = b.settings["total_ms"], MOODS[mood]
    batch = [some_request(rng, k) for k in range(rng.randint(1, 13))] + [some_request(rng, None) for _ in range(rng.randrange(5))]
    b.proxy.forget()
    for asked in batch:
        if p:
            asked.faults = tuple(some_fault(rng, total_ms, asked.writes) if rng.random() < p else Fault() for _ in range(b.settings["tries"]))
        if asked.writes and rng.random() < 0.15:
            asked.write_id = str(v7())
    if mood == "one":
        rng.choice(batch).faults = (rng.choice(QUICK),)
    # Some of the writes with an ID from the app really did happen before.
    for asked in batch:
        if asked.write_id and asked.query.startswith("add") and rng.random() < 0.5:
            asked.before = 1
    rng.shuffle(batch)
    for asked in batch:
        b.send(asked)
        if asked.before:
            b.direct.whole(asked.body().encode(), "/structure" if asked.do == "structure" else "/query")
    if p:
        b.proxy.arrivals.extend((rng.randrange(300), rng.random() < 0.5, None) if rng.random() < p / 4 else None for _ in range(40))
    total, timers = b.total(), []
    closes = False
    if p and rng.random() < 0.2:
        start = rng.random() * 0.1
        timers = [threading.Timer(start, b.proxy.refuse), threading.Timer(start + rng.random() * total_ms / 1500, b.proxy.listen)]
    elif rng.random() < 0.3:
        closes = True
        timers = [threading.Timer(rng.random() * 0.05, b.proxy.close_idle, (rng.random() < 0.5,))]
    for t in timers:
        t.start()
    with ThreadPoolExecutor(b.settings["threads"]) as pool:
        list(pool.map(b.drive, batch))
    for t in timers:
        t.join()
    b.proxy.listen()
    b.proxy.arrivals.clear()
    ended = b.total()
    grown = ended - total
    b.look_at(batch, grown, mood)
    if mood in ("calm", "one"):
        for asked in batch:
            wanted = without_trouble(asked)
            # If a connection closes just then, the write or its reply is lost, and the client can't know if it happened.
            lost = closes and asked.said.tries > 1
            if (asked.faults or lost) and wanted == ("refused",) and asked.query != "refuse":
                wanted = ("refused", "unknown")
            if closes and asked.do == "read_each" and asked.said.rows_before:
                continue        # The rows that it gave can't be taken back.
            b.recovers(asked) if wanted == ("worked",) else b.expect(asked, wanted, rule="gave up")
    unknown = [a for a in batch if a.said.outcome == "unknown"]
    if unknown:
        again, more = b.settle(unknown, "asked again", ended)
        for old, new in zip(unknown, again):
            times = (grown // old.adds % 4 + more // old.adds % 4 + old.before) if old.adds else 0
            if times > 1:
                b.fail("twice", f"It happened {times} times after asking again: {old}, and then {new}")
            elif new.said.outcome == "worked" and times == 0:
                b.fail("didn't happen", f"{old}, and then {new}")
    for asked in batch:
        for c in asked.copies:
            b.endings["what the proxy did"][c.fault.kind] += 1


def histories(b, seed, count):
    for i in range(count):
        rng = random.Random(f"{seed}/{i}")
        # A client that has to get over something needs the time for it. One that's left hanging should soon give up.
        gently = (seed + i // 10) % 3 == 0
        if i % 10 == 0:
            total = 5_000 if gently else rng.choice([300, 600, 1_200])
            limit = total * 3 // 4 if gently or rng.random() < 0.5 else total // 4
            b.start(total_ms=total, time_limit_ms=limit, extra_wait_ms=total // 8, tries=rng.randint(3, 7), first_wait_ms=rng.choice([1, 5]), longest_wait_ms=rng.choice([5, 40]),
                    threads=rng.choice([1, 4, 8]))
        before = len(b.failures)
        history(b, rng, rng.choice(["calm", "one", "one"] if gently else ["rough", "rough", "awful"]))
        for n in range(before, len(b.failures)):
            rule, text = b.failures[n]
            b.failures[n] = rule, f"[history {seed}/{i} with {b.settings}] {text}"


# --- Running it all ----------------------------------------------------------------------------------


def job(options):
    """Runs one check in a process of its own, with its own stand-in."""
    name, arguments, stand_in, command, folder, enough = options
    if enough.exists():
        return name, [], {}, 0
    for _ in range(3):
        b = Bench(stand_in, command, folder)
        try:
            with b:
                globals()[name](b, *arguments)
        except Stopped as e:
            b.fail("stopped", str(e))
        except BaseException:       # A worker that left with SystemExit would keep the others waiting for ever.
            b.fail("stopped", f"The check itself failed: {traceback.format_exc()}")
        # A scene checks each thing once, so if the machine froze then, it has another go. The histories check everything many times.
        if b.failures or name == "histories" or not b.endings["too busy"]["yes"]:
            break
    return name, b.failures, {k: Counter(v) for k, v in b.endings.items()}, b.runs


def jobs_for(options):
    few = options.few
    jobs = [(scene.__name__, ()) for scene in SCENES]
    parts = 8 if few else 2
    for which in range(len(CUTS)):
        for side in ("cut_request", "cut_reply"):
            for reset in (False, True):
                # With --few, every 40th byte only.
                jobs += [("cuts", (which, side, reset, part, 40 if few else parts)) for part in (range(1) if few else range(parts))]
    jobs += [("chunk_cuts", (which,)) for which in range(1 if few else 4)]
    each = min(10 if few else 50, max(1, options.histories))
    jobs += [("histories", (options.seed + i, each)) for i in range(max(1, options.histories // each))]
    return [j for j in jobs if not options.only or options.only in j[0]]


def run(jobs, stand_in, command, folder, at_once, until=None):
    """Runs the jobs side by side. It starts no more of them once every rule in `until` has been broken."""
    failures, endings, runs = [], defaultdict(Counter), Counter()
    enough = Path(folder) / "enough"
    enough.unlink(missing_ok=True)
    work = [(name, arguments, stand_in, command, folder, enough) for name, arguments in jobs]
    here = multiprocessing.get_context("spawn")
    freezes = Path(folder) / "freezes"
    freezes.mkdir(exist_ok=True)
    watcher = here.Process(target=watch, args=(freezes,), daemon=True)
    watcher.start()
    with here.Pool(at_once) as pool:
        for name, failed, ended, count in pool.imap_unordered(job, work):
            failures += [(rule, f"{name}: {text}") for rule, text in failed]
            runs[name] += count
            if until and until <= {rule for rule, _ in failures}:
                enough.touch()
            for group, counts in ended.items():
                endings[group] += counts
    watcher.kill()          # Before its folder goes.
    watcher.join()
    return failures, endings, runs


ORDER = ("worked", "refused", "no_answer", "unknown")


def report(endings, runs):
    print(f"{sum(runs.values()):,} runs: " + ", ".join(f"{n:,} {name}" for name, n in sorted(runs.items())))
    print(f"\n{'':14}" + "".join(f"{o:>12}" for o in ORDER))
    for group in ("calm", "one", "one fault", "every cut", "rough", "awful", "asked again"):
        if group in endings:
            counts, all_of_them = endings[group], sum(endings[group].values())
            print(f"{group:14}" + "".join(f"{counts[o]:>6,} {100 * counts[o] // all_of_them:>3} %" for o in ORDER))
    if endings["too busy"]["yes"]:
        print(f"\nThe machine was too busy to check {endings['too busy']['yes']} endings of {endings['too busy']['no']:,}")
    if "what the proxy did" in endings:
        print("\nIn the histories, the proxy did this: " + ", ".join(f"{k} {n:,}" for k, n in endings["what the proxy did"].most_common()))


FEW = 5         # One freeze can hide this many endings, so a short run may leave them out even if they're more than 2 in 100.


def too_vague(endings):
    """A client that says `unknown` to everything would break no other rule, and a busy machine can hide things."""
    skipped = endings["too busy"]
    if skipped["yes"] > FEW and skipped["yes"] * 50 > skipped["no"]:
        yield "time", f"The machine was too busy to check {skipped['yes']} endings of {skipped['no']}, so this proves too little"
    for group, least in (("rough", 60), ("awful", 25)):
        counts = endings.get(group)
        if counts and 100 * counts["worked"] < least * sum(counts.values()):
            yield "gave up", f"Only {counts['worked']} of {sum(counts.values())} {group} requests worked, and at least {least} % should"


def check(options, stand_in, command, folder):
    started = time.monotonic()
    failures, endings, runs = run(jobs_for(options), stand_in, command, folder, options.at_once)
    failures += too_vague(endings)
    report(endings, runs)
    shown = Counter()
    for rule, text in failures:
        shown[rule] += 1
        if shown[rule] <= options.show:
            print(f"\n✗ {RULES[rule]}\n  {text}")
    print(f"\n{len(failures)} failures" + (f" ({', '.join(f'{r}: {n}' for r, n in shown.items())})" if failures else "") + f" in {time.monotonic() - started:.0f} s")
    return 1 if failures or not runs else 0


# What each mistake in stub_driver.py has to be caught breaking.
CAUGHT_BY = {
    "new_id": {"twice", "two forms"}, "trusts_busy": {"did happen"}, "trusts_given": {"did happen"}, "short_answer": {"wrong answer"},
    "leftovers": {"wrong answer"}, "cut_is_refusal": {"did happen"}, "never_retries": {"gave up"}, "any_reply": {"wrong answer"},
    "wrong_id": {"wrong ID"}, "retries_all": {"went on"}, "changes_form": {"two forms"}, "ignores_time": {"time"}, "ignores_tries": {"tries"},
    "trusts_500": {"did happen"}, "shows_reply": {"password"}, "loses_rows_before": {"gave up"},
    "rows_again": {"wrong answer"}, "keeps_half_sent": {"mixed up"}, "trusts_nameless": {"did happen"}, "other_id_worked": {"wrong ID"},
    "ignores_http_end": {"gave up"},
}


def check_mistakes(options, stand_in, folder):
    """Each mistake has to break the rule it's about, and the driver without one has to break none."""
    options.few, wrong = True, 0
    for mistake in [None, *CAUGHT_BY]:
        if options.only_mistake and mistake != options.only_mistake:
            continue
        command = STUB if mistake is None else [*STUB, "--mistake", mistake]
        for tried in range(1, 6):
            failures, endings, _ = run(jobs_for(options), stand_in, command, folder, options.at_once, CAUGHT_BY.get(mistake))
            found, excused = Counter(rule for rule, _ in failures), endings["too busy"]["yes"]
            good = not found if mistake is None else CAUGHT_BY[mistake] <= set(found)
            if good or mistake is None or not excused:
                break           # Otherwise a frozen machine may have hidden it, so it's worth another look.
        wrong += not good
        about = f"{mistake} ({MISTAKES[mistake]})" if mistake else "no mistake"
        print(f"{'✓' if good else '✗'} {about}: {', '.join(f'{r} {n}' for r, n in found.most_common()) or 'nothing broken'}"
              + (f". It took {tried} runs, because the machine froze" if tried > 1 else ""), flush=True)
        if not good:
            for rule, text in failures[:options.show]:
                print(f"    {rule}: {text}")
    print(f"\n{wrong} mistakes weren't noticed as they should be" if wrong else "\nEvery mistake was noticed, for the right reason")
    return 1 if wrong else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    parser.add_argument("--histories", type=int, default=3_000, metavar="N")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--only", metavar="NAME", help="only the checks with this in their name")
    parser.add_argument("--few", action="store_true", help="cut at every 40th byte, not every one")
    parser.add_argument("--at-once", type=int, default=8, metavar="N", help="how many checks run side by side")
    parser.add_argument("--show", type=int, default=3, metavar="N", help="how many failures of each rule to print")
    parser.add_argument("--mistakes", action="store_true", help="check that planted mistakes are noticed")
    parser.add_argument("--only-mistake", metavar="NAME", help="with --mistakes, only this one")
    options = parser.parse_args()
    if options.only_mistake and not options.mistakes:
        parser.error("--only-mistake goes with --mistakes")
    if options.only_mistake and options.only_mistake not in CAUGHT_BY:
        parser.error(f"there's no mistake called {options.only_mistake!r}. They are: {', '.join(CAUGHT_BY)}")
    if not jobs_for(options):
        parser.error(f"no check has {options.only!r} in its name. They are: {', '.join(sorted({name for name, _ in jobs_for(argparse.Namespace(**vars(options) | {'only': None}))}))}")
    if options.mistakes:
        options.driver = "stub"
        options.histories = min(options.histories, 200)
    with ready(options) as (stand_in, command, folder):
        return check_mistakes(options, stand_in, folder) if options.mistakes else check(options, stand_in, command, folder)


if __name__ == "__main__":
    sys.exit(main())
