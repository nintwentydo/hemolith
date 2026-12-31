#!/usr/bin/env python3
"""Asks the real server for things that take far too long or far too much memory. It has to refuse each in time, and go on.

    python3 hemolith/program/checks/costly.py [--program HEMOLITH] [--only WORDS]

hostile.py spoils requests so that they make no sense. These make sense, and there's a real table behind them: 20,000 items in 300 places,
with ten roads out of each. Each request could go on for years or fill the computer's memory.

First one at a time, with a time limit of a second. Then 40 at once. What has to be true:

  - An answer comes within the time limit and a little more. It's whole, or it's an error that says which limit was reached.
  - Meanwhile small requests to another database are answered in time.
  - One request never takes more memory than `memory_mb` and some for the server itself, and 40 of them not more than 40 times that. What
    they took is given back.
  - Nothing has changed afterwards. A change that ran out of time never happened.

It takes about a minute, and shows what each one took.
"""

import argparse
import collections
import os
import re
import sys
import threading
import time
from pathlib import Path

from real import Real, Refused, build

PLACES, ROADS, ITEMS = 300, 10, 20_000
LIMIT, SLACK = 1.0, 2.0
MEMORY_MB = 64        # `memory_mb`, so what one request may hold.
SPARE_MB = 200        # What else the server may take meanwhile.
KNOWN_ENDS = {"out_of_time", "memory_limit", "work_limit", "row_limit", "row_too_big", "too_many_rows", "too_complex", "too_busy", "reading_limit"}

STRUCTURE = """
create table Place (number int unique, name text);
create table Road (number int unique, origin references Place inverse ways_out, destination references Place inverse ways_in, cost int check (cost >= 0), from origin to destination);
create table Item (number int unique, place references Place inverse items, words text, price decimal(2));
create table Long (words text)
"""
A = "a" * 900_000

# What it is, the request, and its parameters.
COSTLY = [
    ("every route of 12 steps", "select count(*) as n from paths(Road, 12)", {}),
    ("every route of 12 steps from one place", "select count(*) as n from paths(Road, 12) where start.number = 1", {}),
    ("routes, sorted", "select first.number as a, last.number as b, list(number from edges) as route from paths(Road, 5) order by a, b, hops", {}),
    ("different places at the end of routes, counted", "select count(distinct end) as n from paths(Road, 6)", {}),
    ("the cheapest way between all places", "select start.number as s, end.number as e, hops from cheapest(Road, cost) order by hops desc", {}),
    ("three levels of exists", "select count(*) as n from Item as a where exists(Item as b where b.price > a.price and exists(Item as c where c.price > b.price and c.words = 'nothing'))", {}),
    ("a list in a list in a list", "select list(list(list(number from Item) from Item) from Item) as l from Place", {}),
    ("every item beside every item", "select number, list(words from Item order by words desc) as l from Item", {}),
    ("everything sorted by how many are dearer", "select number from Item as i order by count(Item as o where o.price > i.price), number", {}),
    ("a long text for every item", "select $a as a, number from Item order by a, number desc", {"a": A}),
    ("a list of long texts", "select list($a from Item) as l from Place", {"a": A}),
    ("four thousand values to look for", "select count(*) as n from Item where " + " or ".join(f"words = 'x{i}'" for i in range(4_000)), {}),
    ("fifteen hundred questions in one", "select " + " or ".join(f"exists(Item where price < 0 and number != {i})" for i in range(1_500)) + " as found from Place where number = 1", {}),
    ("routes, counted for each pair of places", "select start.number as s, end.number as e, count(*) as n from paths(Road, 7) group by start, end order by n desc", {}),
    ("deleting every item, and then something endless", "delete from Item where true; select count(*) as n from paths(Road, 12)", {}),
    ("changing every item, a thousand times", "; ".join(f"update Item set price = price + {i} where true" for i in range(1_000)), {}),
    ("adding rows, and then changing them all over and over", "; ".join(f"insert into Item set number = {i}, words = 'new', price = 1, place = one(Place where number = 1)" for i in range(100_000, 102_000)) + "; update Item set price = price + 1 where true" * 200 + "; delete from Item where number >= 100000", {}),
]


def peak(pid, start=False):
    """The most memory in MB since the last start."""
    if start:
        Path(f"/proc/{pid}/clear_refs").write_text("5")
    status = Path(f"/proc/{pid}/status").read_text()
    return int(re.search(r"VmHWM:\s+(\d+)", status)[1]) / 1024, int(re.search(r"VmRSS:\s+(\d+)", status)[1]) / 1024


def ask(client, query, parameters, limit=LIMIT):
    """How it ended and how long it took."""
    started = time.monotonic()
    try:
        client.ask(query, parameters or None, time_limit_ms=int(limit * 1000))
        end = "answered"
    except Refused as e:
        end = e.code
        if end not in KNOWN_ENDS:
            end += f": {e.error['message'][:300]}"
        if e.maybe_done:
            end += " (maybe done)"
    return end, time.monotonic() - started


def sums(client):
    """What's in each table, to see whether anything has changed."""
    return [client.ask(q)["rows"] for q in ("select count(*) as n from Place", "select count(*) as n, sum(cost) as c from Road", "select count(*) as n, sum(price) as s from Item")]


class Neighbour(threading.Thread):
    """Someone who uses another database, and has nothing to do with any of this."""

    def __init__(self, server):
        super().__init__(daemon=True)
        self.client, self.slowest, self.count, self.over, self.wrong = server.client(), 0, 0, False, []

    def run(self):
        while not self.over:
            started = time.monotonic()
            try:
                self.client.ask("select n from Small where n = 1", database="other", time_limit_ms=2000)
            except Exception as e:
                self.wrong.append(f"{type(e).__name__} {e}")
            self.slowest, self.count = max(self.slowest, time.monotonic() - started), self.count + 1
            time.sleep(0.01)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program")
    options.add_argument("--only", default="")
    given = options.parse_args()
    if not any(given.only in what for what, *_ in COSTLY):
        sys.exit(f"nothing here has '{given.only}' in its name")
    program, problems = Path(given.program or build()).resolve(), []
    with Real(program, ("shop", "other"), cache_mb=16, memory_mb=MEMORY_MB) as server:
        server.start()
        c = server.client(timeout=60)
        c.ask("create table Small (n int unique); insert into Small set n = 1", database="other")
        c.ask(STRUCTURE)
        c.ask("; ".join(f"insert into Place set number = {i}, name = 'place {i}'" for i in range(PLACES)))
        for at in range(0, PLACES, 50):
            c.ask("; ".join(f"insert into Road set number = {i * ROADS + k}, cost = {k + 1}, origin = one(Place where number = {i}), destination = one(Place where number = {(i * 7 + k * 31 + 1) % PLACES})"
                            for i in range(at, at + 50) for k in range(ROADS)))
        for at in range(0, ITEMS, 1000):
            c.ask("; ".join(f"insert into Item set number = {i}, words = 'words about item {i}', price = {i % 97}.5, place = one(Place where number = {i % PLACES})" for i in range(at, at + 1000)))
        c.ask("insert into Long set words = $a; insert into Long set words = $a", {"a": A})
        before, pid = sums(c), server.process.pid
        neighbour = Neighbour(server)
        neighbour.start()
        for what, query, parameters in COSTLY:
            if given.only not in what:
                continue
            _, start = peak(pid, start=True)
            end, took = ask(c, query, parameters)
            most, after = peak(pid)
            print(f"  {what}: {end} after {took:.2f} s, {most - start:.0f} MB more at most, {after - start:.0f} MB more now", flush=True)
            if end != "answered" and end not in KNOWN_ENDS:
                problems.append(f"{what}: it ended with '{end}', and that isn't a limit")
            if took > LIMIT + SLACK:
                problems.append(f"{what}: it took {took:.1f} s, with a limit of {LIMIT:.0f} s")
            if most - start > MEMORY_MB + SPARE_MB:
                problems.append(f"{what}: it took {most - start:.0f} MB, and one request may hold {MEMORY_MB} MB")
            if not server.alive():
                problems.append(f"{what}: the server ended with {server.process.returncode}: {server.log()[-800:]}")
                break
        if server.alive() and not given.only:
            _, start = peak(pid, start=True)
            ends, slowest, lock = collections.Counter(), [0], threading.Lock()

            def one(i):
                try:
                    mine = server.client(timeout=60)
                    for k in range(3):
                        end, took = ask(mine, *COSTLY[(i + k * 7) % len(COSTLY)][1:])
                        with lock:
                            ends[end] += 1
                            slowest[0] = max(slowest[0], took)
                    mine.close()
                except Exception as e:  # Nobody else would hear of it.
                    problems.append(f"40 at once: number {i} got no proper answer: {type(e).__name__} {e}")
            many = [threading.Thread(target=one, args=(i,)) for i in range(40)]
            for t in many:
                t.start()
            for t in many:
                t.join()
            most, _ = peak(pid)
            time.sleep(1)
            _, after = peak(pid)
            print(f"  40 at once, three times: {dict(ends)}, the slowest after {slowest[0]:.1f} s, {most - start:.0f} MB more at most, {after - start:.0f} MB more a second later")
            if sum(ends.values()) != 120:
                problems.append(f"40 at once: {sum(ends.values())} of 120 requests got an answer")
            if odd := set(ends) - KNOWN_ENDS - {"answered"}:
                problems.append(f"40 at once: some ended with {odd}")
            if slowest[0] > LIMIT + SLACK:
                problems.append(f"40 at once: one took {slowest[0]:.1f} s, with a limit of {LIMIT:.0f} s")
            if most - start > 40 * MEMORY_MB + SPARE_MB:
                problems.append(f"40 at once took {most - start:.0f} MB, and each may hold {MEMORY_MB} MB")
            if after - start > SPARE_MB:
                problems.append(f"a second after 40 at once, the server still had {after - start:.0f} MB more than before")
        neighbour.over = True
        neighbour.join(30)
        if neighbour.is_alive() or not neighbour.count:
            problems.append("the other database: somebody still waits for an answer")
        print(f"  the other database answered {neighbour.count} small requests meanwhile, the slowest after {neighbour.slowest:.2f} s")
        problems += [f"the other database: {what}" for what in neighbour.wrong[:3]]
        if neighbour.slowest > SLACK:
            problems.append(f"a small request to the other database took {neighbour.slowest:.1f} s")
        if server.alive():
            if (now := sums(c)) != before:
                problems.append(f"something changed: before {before}, now {now}")
            if server.stop() != 0:
                problems.append(f"it didn't stop cleanly: {server.log()[-500:]}")
        problems += [f"the server said: {line}" for line in server.odd_lines()]
    for what in problems:
        print(f"PROBLEM  {what}")
    if problems:
        sys.exit(f"{len(problems)} problems")
    print("Each was refused in time, and nobody else noticed.")


if __name__ == "__main__":
    main()
