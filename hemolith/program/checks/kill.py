#!/usr/bin/env python3
"""Kills the server again and again while many clients write, and checks that it kept every promise it made.

    python3 hemolith/program/checks/kill.py [--program HEMOLITH] [--seconds 50] [--clients 16] [--seed N]

What has to be true after every start:

  - A write that was answered as done is there, whole, once.
  - A write that got no answer is there whole and once, or not at all. Whichever it is, it stays that way.
  - A write that was refused isn't there.
  - A write sent again with its ID gets its first reply, byte for byte, and happens once.
  - Whatever anyone was shown is still there, so nobody saw a state that wasn't saved.
  - Each running total is the sum of its rows, which every write changes together.

No field is unique, because that would hide a write that happened twice. The server is killed with SIGKILL at random moments, while
it's starting too, and is sometimes stopped with SIGTERM instead. A kill leaves Linux holding what wasn't flushed, so this doesn't
test a power cut. The tests in hemolith/engine do.
"""

import argparse
import collections
import http.client
import json
import random
import signal
import sys
import threading
import time

from real import Incomplete, Real, Refused, build, uuid7

DATABASES = ("one", "two")
STRUCTURE = """
create table Counter (name text unique, total int);
create table Entry (writer int, number int, part int, amount int, pad text, counter references Counter inverse entries);
create table Note (writer int, slot int, version int, pad text)
"""
ADD = """
update Counter set total = total + $amount where name = $counter;
insert into Entry set writer = $w, number = $n, part = 1, amount = $amount, pad = $pad, counter = one(Counter where name = $counter);
insert into Entry set writer = $w, number = $n, part = 2, amount = 0, pad = $pad, counter = one(Counter where name = $counter)
"""
COUNTERS = ("red", "blue")
SLOTS = 5
GONE = (ConnectionError, http.client.HTTPException, Incomplete, TimeoutError, OSError)

problems = []
problems_lock = threading.Lock()


def problem(text):
    with problems_lock:
        problems.append(text)
        if len(problems) <= 20:
            print("PROBLEM ", text, flush=True)


class Seen:
    """The highest totals that anyone was shown."""

    def __init__(self):
        self.lock, self.totals, self.entries = threading.Lock(), collections.Counter(), collections.defaultdict(set)

    def total(self, database, counter, total):
        with self.lock:
            self.totals[database, counter] = max(self.totals[database, counter], total)

    def entry(self, writer, number):
        with self.lock:
            self.entries[writer].add(number)


class Writer:
    """One client, and everything it knows about its own writes."""

    def __init__(self, w, seed, seen):
        self.w, self.random, self.seen = w, random.Random(f"{seed}/{w}"), seen
        self.database = DATABASES[w % len(DATABASES)]
        self.next = 1
        self.writes = {}  # number -> "yes", "no" or "maybe"
        self.unanswered = {}  # number -> the body of a write with an ID that nobody has heard back about
        self.replies = {}  # number -> (body, first reply)
        self.slots = {}  # slot -> the versions it could have, with None for no row
        self.counts = collections.Counter()
        self.is_cut_off = False

    def body(self, query, parameters, **more):
        return json.dumps({"database": self.database, "query": query, "parameters": parameters, **more})

    def send(self, client, body):
        """"yes" with the reply, "no", or "maybe"."""
        try:
            status, got = client.send(body)
        except GONE:
            self.is_cut_off = True
            return "maybe", None
        if got.endswith(b'"complete":true}'):
            return "yes", got
        try:
            error = json.loads(got)["error"]
        except (ValueError, KeyError):
            self.is_cut_off = True
            return "maybe", None
        self.counts[error["code"]] += 1
        if error["code"] not in ("stopping", "too_busy", "clash", "too_many_connections"):
            problem(f"writer {self.w} got {status} {error}")
        return ("maybe" if error["maybe_done"] else "no"), None

    def check(self, client):
        """Compares what's there with every answer so far. Nobody else changes this writer's rows."""
        rows = client.ask("select number, part from Entry where writer = $w", {"w": self.w}, database=self.database)["rows"]
        there = collections.Counter(map(tuple, rows))
        numbers = {n for n, _ in there}
        for n in numbers - self.writes.keys():
            problem(f"writer {self.w} never sent write {n}")
        for n, known in self.writes.items():
            parts = there[n, 1], there[n, 2]
            if parts not in ((0, 0), (1, 1)):
                problem(f"writer {self.w}, write {n} ({known}): its two rows are there {parts} times")
            is_there = parts != (0, 0)
            if known == "yes" and not is_there:
                problem(f"writer {self.w}, write {n}: answered as done, and it's gone")
            if known == "no" and is_there:
                problem(f"writer {self.w}, write {n}: it hadn't happened, and now it's there")
            if known == "maybe":
                # One with an ID can still happen when it's sent again. Any other is settled now.
                self.counts["maybe, and it was there" if is_there else "maybe, and it wasn't there"] += 1
                if n not in self.unanswered or is_there:
                    self.writes[n] = "yes" if is_there else "no"
        with self.seen.lock:
            lost = [n for n in self.seen.entries[self.w] if n not in numbers]
        if lost:
            problem(f"writer {self.w}: someone was shown writes {lost[:5]}, and they're gone")
        rows = client.ask("select slot, version from Note where writer = $w", {"w": self.w}, database=self.database)["rows"]
        notes = collections.defaultdict(list)
        for slot, version in rows:
            notes[slot].append(version)
        for slot in range(SLOTS):
            found = notes[slot] or [None]
            could = self.slots.get(slot, {None})
            if len(found) != 1 or found[0] not in could:
                problem(f"writer {self.w}, slot {slot}: it could be {could}, and it's {found}")
            self.slots[slot] = {found[0]}

    def send_again(self, client):
        """Every write with an ID that got no answer, and some that did."""
        for n, body in list(self.unanswered.items()):
            if self.is_cut_off:
                return
            went, reply = self.send(client, body)
            if went == "yes":
                self.answered(n, body, reply)
                self.counts["sent again with no answer before"] += 1
        for n in self.random.sample(list(self.replies), min(4, len(self.replies))):
            body, first = self.replies[n]
            if self.is_cut_off:
                return
            went, reply = self.send(client, body)
            if went == "yes":
                self.counts["sent again after an answer"] += 1
                if reply != first:
                    problem(f"writer {self.w}, write {n}: first {first!r}, and now {reply!r}")

    def answered(self, n, body, reply):
        self.writes[n], self.replies[n] = "yes", (body, reply)
        self.unanswered.pop(n, None)
        ((name, total),) = json.loads(reply)["rows"]
        self.seen.total(self.database, name, total)

    def add(self, client):
        n, self.next = self.next, self.next + 1
        counter = self.random.choice(COUNTERS)
        given = {"w": self.w, "n": n, "amount": self.random.randint(1, 100), "counter": counter,
                 "pad": "x" * self.random.choice((0, 10, 10, 100, 1000, 9000))}
        if self.random.random() < 0.5:
            went, _ = self.send(client, self.body(ADD, given))
            self.writes[n] = went
        else:
            body = self.body(ADD + "; select name, total from Counter where name = $counter", given, write_id=uuid7())
            self.unanswered[n], self.writes[n] = body, "maybe"
            went, reply = self.send(client, body)
            if went == "yes":
                self.answered(n, body, reply)
        self.counts["add " + went] += 1

    def note(self, client):
        """Changes or removes a note, so that rows and their old versions go away too."""
        slot = self.random.randrange(SLOTS)
        (now,) = self.slots[slot] if len(self.slots[slot]) == 1 else (0,)
        if len(self.slots[slot]) != 1:
            return
        n, self.next = self.next, self.next + 1
        given = {"w": self.w, "slot": slot, "version": n, "pad": "y" * self.random.choice((5, 500, 5000))}
        if now is None:
            query, after = "insert into Note set writer = $w, slot = $slot, version = $version, pad = $pad", n
        elif self.random.random() < 0.3:
            query, after = "delete from Note where writer = $w and slot = $slot", None
            given = {"w": self.w, "slot": slot}
        else:
            query, after = "update Note set version = $version, pad = $pad where writer = $w and slot = $slot", n
        went, _ = self.send(client, self.body(query, given))
        self.slots[slot] = {after} if went == "yes" else {now} if went == "no" else {now, after}
        self.counts["note " + went] += 1

    def run(self, server, ending):
        client = server.client()
        self.is_cut_off = False
        try:
            self.check(client)
            self.send_again(client)
            # Once the server has gone, nothing more would reach it, and trying would only look like testing.
            while not ending.is_set() and not self.is_cut_off:
                self.note(client) if self.random.random() < 0.3 else self.add(client)
        except GONE:
            pass
        except Refused as e:
            if e.code != "stopping":
                problem(f"writer {self.w}: {e}")
        except Exception as e:  # A check that crashes mustn't look like one that passed.
            problem(f"writer {self.w}: {type(e).__name__} {e}")
        finally:
            client.close()


def totals(client, database):
    return client.ask("select name, total, sum(amount from entries) as added, count(entries) as n from Counter", database=database)["rows"]


def check_totals(client, seen):
    for database in DATABASES:
        with seen.lock:
            before = dict(seen.totals)
        for name, total, added, n in totals(client, database):
            if total != (added or 0) or n % 2:
                problem(f"{database}, {name}: the total is {total}, and its {n} rows add up to {added}")
            if total < before.get((database, name), 0):
                problem(f"{database}, {name}: someone was shown {before[database, name]}, and it's {total}")
            seen.total(database, name, total)


def read(server, seen, ending, rng):
    """Looks at totals and at other clients' newest writes, and remembers what it was shown."""
    client = server.client()
    try:
        while not ending.is_set():
            check_totals(client, seen)
            for _ in range(20):
                rows = client.ask("select writer, number from Entry order by writer, number desc limit 3" if rng.random() < 0.1 else
                                  "select writer, number from Entry where writer = $w order by number desc limit 3",
                                  *([{"w": rng.randrange(16)}]), database=rng.choice(DATABASES))["rows"]
                for w, n in rows:
                    seen.entry(w, n)
    except GONE:
        pass
    except Refused as e:
        if e.code != "stopping":
            problem(f"a reader: {e}")
    except Exception as e:
        problem(f"a reader: {type(e).__name__} {e}")
    finally:
        client.close()


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--seconds", type=float, default=50)
    options.add_argument("--clients", type=int, default=16)
    options.add_argument("--seed", type=int, default=None)
    options.add_argument("--log-mb", type=int, default=1, help="how big the log gets before its pages are moved. Small means often.")
    given = options.parse_args()
    seed = given.seed if given.seed is not None else random.randrange(10 ** 9)
    rng = random.Random(seed)
    program = given.program or build()
    seen = Seen()
    writers = [Writer(w, seed, seen) for w in range(given.clients)]
    endings = collections.Counter()
    with Real(program, DATABASES, log_mb=given.log_mb) as server:
        server.start()
        c = server.client()
        for database in DATABASES:
            c.ask(STRUCTURE, database=database)
            c.ask(";".join(f"insert into Counter set name = '{name}', total = 0" for name in COUNTERS), database=database)
        c.close()
        until = time.monotonic() + given.seconds
        is_last = False
        while not is_last and len(problems) < 20:
            is_last = time.monotonic() >= until
            ending = threading.Event()
            threads = [threading.Thread(target=w.run, args=(server, ending)) for w in writers]
            threads += [threading.Thread(target=read, args=(server, seen, ending, random.Random(rng.random()))) for _ in range(2)]
            for t in threads:
                t.start()
            time.sleep(rng.choice((0.2, 1.0, 3.0)) * rng.random() + 0.05)
            if not server.alive():
                problem(f"the server ended by itself, with {server.process.returncode}:\n{server.log()[-2000:]}")
                ending.set()
            elif rng.random() < 0.2:
                code = server.stop()
                endings["stopped"] += 1
                if code != 0 or not server.log().endswith("Stopped\n"):
                    problem(f"SIGTERM ended it with {code}: {server.log()[-300:]}")
            else:
                server.stop(signal.SIGKILL)
                endings["killed"] += 1
            ending.set()
            for t in threads:
                t.join(60)
                if t.is_alive():
                    problem("a client is still waiting, a minute after the server went away")
            for line in server.odd_lines():
                problem(f"the server said: {line}")
            while rng.random() < 0.3:
                server.begin()
                time.sleep(rng.random() * 0.25)
                server.stop(signal.SIGKILL)
                endings["killed while starting"] += 1
            server.start()
        # One more look at everything, with nobody writing.
        c = server.client()
        for w in writers:
            w.is_cut_off = False
            w.check(c)
            w.send_again(c)
            w.check(c)
            if w.unanswered:
                problem(f"writer {w.w}: {len(w.unanswered)} writes still have no answer")
        check_totals(c, seen)
        c.close()
        server.stop()
    counts = sum((w.counts for w in writers), collections.Counter())
    print(f"seed {seed}: {sum(endings.values())} endings ({', '.join(f'{n} {k}' for k, n in endings.items())})")
    print("  " + ", ".join(f"{k}: {n}" for k, n in sorted(counts.items())))
    if not counts["maybe, and it was there"] or not counts["sent again with no answer before"]:
        print("  Too few kills struck in the middle of a write for this to say much. Run it for longer.")
    if problems:
        sys.exit(f"{len(problems)} problems")
    print("Every promise was kept.")


if __name__ == "__main__":
    main()
