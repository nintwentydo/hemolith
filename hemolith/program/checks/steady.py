#!/usr/bin/env python3
"""Does the same mix of things over and over, and counts what the server still holds after each round.

    python3 hemolith/program/checks/steady.py [--program HEMOLITH] [--seconds 60] [--at-once 8] [--only WORDS]

A file, a thread or a bit of memory that's left behind each time shows up nowhere else until a server has run for days. Then it can't
open another file, so it can't take a connection either. This has happened: with its log in a pipe, the server left a file open for each
line. So the log goes to a pipe here, as it does under systemd or Docker, and the kinds of things below are tried one by one too.

  one by one   Each kind of thing, a few hundred times. If a kind leaves something behind, this says which.
  together     All of them at once, in rounds, for as long as you say. Every round has to end with no more than the first few did.
"""

import argparse
import collections
import json
import os
import random
import re
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

from real import Client, Real, Refused, build, uuid7


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


# How many databases the engine keeps ready for whoever makes the next one (`MOST_PREPARED` in engine/engine.blood).
MOST_PREPARED = 4


def files(server):
    """What each open file of the server is. The databases' own have their folder's number in their name, which changes, so that's left out.
    What's counted for those is how many databases have that file open, and one that has it open twice counts under a second name too."""
    found, times, folder = collections.Counter(), collections.Counter(), Path(f"/proc/{server.process.pid}/fd")
    for f in os.listdir(folder):
        try:
            name = os.readlink(folder / f)
        except OSError:
            continue  # It was closed just now.
        times[name] += 1
        if "/databases/" in name:
            found[re.sub(r".*/databases/\d+", "/databases/N", name) + (f", {times[name]} times" if times[name] > 1 else "")] += 1
        else:
            found[re.sub(r"\[\d+\]", "", name.replace(str(server.data), "").replace(" (deleted)", ", deleted"))] += 1
    return found


def at_most(now):
    """What the server may hold from here on, if it holds this now and has one database with a name.

    It can have up to four more ready for whoever makes the next one, and how many there are just now is luck. So each file of a database can
    be open in five. That's not four more than now: otherwise removed ones that stay open could take the place of those."""
    held, threads = now
    return collections.Counter({name: max(n, 1 + MOST_PREPARED) if name.startswith("/databases/N") and "(deleted)" not in name else n for name, n in held.items()}), threads


def memory(server):
    return int(re.search(r"VmRSS:\s+(\d+) kB", Path(f"/proc/{server.process.pid}/status").read_text())[1]) // 1024


def settled(server, most=None, wait=15):
    """Its open files and threads, once it has let go of what it's going to. A removed database's files take a moment."""
    until, last, same = time.monotonic() + wait, None, 0
    while time.monotonic() < until and same < 5:
        now = files(server), len(os.listdir(f"/proc/{server.process.pid}/task"))
        same = same + 1 if now == last else 0
        if most and (now[0] - most[0] or now[1] > most[1]):
            same = 0  # Still more than there should be. It gets the whole time.
        last = now
        time.sleep(0.1)
    return last


class Things:
    """What people do to a server. Each is one thing, start to end."""

    def __init__(self, server):
        self.server, self.counts, self.busy, self.lock = server, collections.Counter(), collections.Counter(), threading.Lock()
        c = server.client()
        c.ask("create table T (n int unique, words text); create table Long (n int, words text)")
        c.ask("; ".join(f"insert into T set n = {n}, words = 'x'" for n in range(100)))
        c.ask("; ".join(f"insert into Long set n = {n}, words = $w" for n in range(200)), {"w": "x" * 5000})

    def client(self, name, password):
        """One that asks again when the server is busy. Others change the structure and make databases at the same time."""
        c = Client(self.server.port, name, password, 60)

        def patient(ask):
            def keep_asking(*given, **more):
                until = time.monotonic() + 60
                while True:
                    try:
                        return ask(*given, **more)
                    except Refused as e:
                        if e.code not in ("structure_changed", "too_busy", "management_busy", "structure_busy") or e.maybe_done or time.monotonic() > until:
                            raise
                        with self.lock:
                            self.busy[e.code] += 1
                        time.sleep(random.random() * 0.05)
            return keep_asking

        c.ask, c.manage = patient(c.ask), patient(c.manage)
        return c

    def refused(self, code, ask, *given, **more):
        try:
            got = ask(*given, **more)
        except Refused as e:
            need(e.code == code, f"this should be refused with {code}: {given} got {e}")
        else:
            raise Bad(f"this should be refused with {code}: {given} got {str(got)[:200]}")

    def request(self, text, wait_for=None):
        """Sends this on a connection of its own, and leaves. With `wait_for`, only once that has come back."""
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=60) as s:
            s.sendall(text)
            got = b""
            while wait_for and wait_for not in got and (more := s.recv(4096)):
                got += more
            need(not wait_for or wait_for in got, f"it answered {got[:300]}")

    def query(self, c, query, length=None, **more):
        body = json.dumps({"database": "shop", "query": query, **more}).encode()
        return (f"POST /query HTTP/1.1\r\nHost: localhost\r\nAuthorization: {c.login}\r\nContent-Type: application/json\r\nContent-Length: {length or len(body)}\r\n\r\n").encode() + body

    def look_whether_its_up(self, c, rng):
        self.request(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n", b" 200 ")

    def connect_and_leave(self, c, rng):
        self.request(b"")

    def read(self, c, rng):
        n = rng.randrange(100)
        need(c.ask(f"select n from T where n = {n}")["rows"] == [[n]], "a read got the wrong row")

    def read_on_a_new_connection(self, c, rng):
        new = self.client("ann", self.server.passwords["ann"])
        self.read(new, rng)
        new.close()

    def read_a_long_answer(self, c, rng):
        need(len(c.ask("select n, words from Long")["rows"]) == 200, "rows are missing")

    def write(self, c, rng):
        c.ask(f"update T set words = 'y' where n = {rng.randrange(100)}")

    def write_with_an_id(self, c, rng):
        id = uuid7()
        need(c.ask("update T set words = 'z' where n = 5", write_id=id) == c.ask("update T set words = 'z' where n = 5", write_id=id), "sent again, it got another answer")

    def ask_nonsense(self, c, rng):
        self.refused("expected", c.ask, "select from where")
        self.refused("unknown_table", c.ask, "select n from Nothing")

    def break_a_rule(self, c, rng):
        self.refused("unique_clash", c.ask, "insert into T set n = 5, words = 'x'", write_id=uuid7())

    def run_out_of_time(self, c, rng):
        self.refused("out_of_time", c.ask, "select count(*) as n from Long as a where exists(Long as b where exists(Long as c where a.words != b.words and b.words != c.words and a.n > c.n))", time_limit_ms=20)

    def use_a_wrong_password(self, c, rng):
        self.refused("bad_login", self.client("ann", "not it at all").ask, "select n from T")

    def leave_before_the_end_of_a_request(self, c, rng):
        self.request(self.query(c, "select n from T", length=100_000))

    def leave_while_it_works(self, c, rng):
        self.request(self.query(c, "update T set words = 'w' where n = 6", write_id=uuid7()))

    def leave_during_a_long_answer(self, c, rng):
        self.request(self.query(c, "select n, words from Long"), b" 200 ")

    def change_users(self, c, rng):
        name = f"u{rng.getrandbits(60)}"
        c.manage("create_user", user=name, password="long enough for anyone")
        need(Client(self.server.port, name, "long enough for anyone", 60).send(json.dumps({"database": "shop", "query": "select n from T"}))[0] in (400, 403, 404), "a new user can read")
        c.manage("remove_user", user=name)

    def change_the_structure(self, c, rng):
        name = f"X{rng.getrandbits(60)}"
        c.ask(f"create table {name} (n int); insert into {name} set n = 1")
        c.ask(f"drop table {name} with data")

    def make_and_remove_a_database(self, c, rng):
        name = f"d{rng.getrandbits(60)}"
        c.manage("create_database", database=name)
        c.ask("create table T (n int); insert into T set n = 1", database=name)
        c.manage("remove_database", database=name)


# These flush a lot, so there are fewer of them.
SLOW = {"make_and_remove_a_database": 15, "change_users": 6, "change_the_structure": 6, "run_out_of_time": 3, "read_a_long_answer": 3}
KINDS = [name for name in vars(Things) if not name.startswith("_") and name not in ("client", "refused", "request", "query")]


def together(server, things, kinds, times, at_once, seed):
    """Does this many things of these kinds, from this many clients at once."""
    todo = [k for k in kinds for _ in range(max(1, times // SLOW.get(k, 1)))]
    random.Random(seed).shuffle(todo)
    wrong = []

    def work(n):
        c, rng = things.client("ann", server.passwords["ann"]), random.Random(seed * 100 + n)
        try:
            while todo and not wrong:
                try:
                    kind = todo.pop()
                except IndexError:
                    break
                getattr(things, kind)(c, rng)
                with things.lock:
                    things.counts[kind] += 1
        except Exception as e:
            wrong.append(str(e) if isinstance(e, Bad) else traceback.format_exc()[-900:])
        finally:
            c.close()

    threads = [threading.Thread(target=work, args=(n,)) for n in range(at_once)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    need(not wrong, wrong[0] if wrong else "")
    need(not todo, f"{len(todo)} things were never done")


def more_than(most, now):
    """What there is now that there wasn't at most before."""
    extra = {name: f"{most[0][name]} before, {n} now" for name, n in now[0].items() if n > most[0][name]}
    return {**extra, **({"threads": f"{most[1]} before, {now[1]} now"} if now[1] > most[1] else {})}


def ready(program):
    server = Real(program, cache_mb=16)
    server.pipe = True
    return server


def one_by_one(program, given):
    with ready(program) as server:
        server.start()
        things = Things(server)
        # Once for all of them first, because a server keeps some things for next time, such as threads and a prepared database.
        together(server, things, KINDS, 40, given.at_once, 0)
        most, left = at_most(settled(server)), []
        for i, kind in enumerate(KINDS):
            together(server, things, [kind], 300, given.at_once, i)
            now = settled(server, most, 5)
            if extra := more_than(most, now):
                left.append(f"{things.counts[kind]} times '{kind.replace('_', ' ')}' left this behind: {extra}")
                most = at_most(now)
                if len(left) == 3:
                    break  # Whatever it is, it isn't only one kind of thing.
        need(not left, "\n         ".join(left))
        print(f"  {len(KINDS)} kinds of things, and each let go of all it used: {sum(now[0].values())} files, {now[1]} threads")


def rounds(program, given):
    with ready(program) as server:
        server.start()
        things, seen, until, i = Things(server), [], time.monotonic() + given.seconds, 0
        while time.monotonic() < until or i < 6:
            i += 1
            together(server, things, KINDS, 60, given.at_once, i)
            most = seen and at_most((max((s[0] for s in seen[:3]), key=lambda f: sum(f.values())), max(s[1] for s in seen[:3])))
            now = settled(server, most if i > 3 else None)
            seen.append(now)
            if i <= 3 or i % 10 == 0 or time.monotonic() >= until:
                print(f"  round {i}: {sum(now[0].values())} files, {now[1]} threads, {memory(server)} MB", flush=True)
            if i > 3 and (extra := more_than(most, now)):
                raise Bad(f"after round {i}, it holds more than it did after the first three: {extra}")
            if i == 3:
                first_mb = memory(server)
        # Memory goes up and down by itself. This only notices what's lost for good, over many rounds.
        need(memory(server) < first_mb + 100, f"it used {first_mb} MB after three rounds, and {memory(server)} MB after {i}")
        said = server.odd_lines()
        need(not said, f"the server said {said[:5]}")
        asked = sum(things.counts.values())
        need(len(server.log().splitlines()) > asked / 2, f"the log has {len(server.log().splitlines())} lines after more than {asked} requests, so this didn't try the log")
        need(server.stop() == 0, "it didn't stop")
        print(f"  {asked} things in {i} rounds: {dict(things.counts)}. Tried again: {dict(things.busy)}")


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--seconds", type=float, default=60)
    options.add_argument("--at-once", type=int, default=8, choices=range(1, 65), metavar="1..64")
    options.add_argument("--only", default="")
    given = options.parse_args()
    if given.only not in "one by one" and given.only not in "together":
        sys.exit(f"nothing here is called {given.only}")
    program, problems = Path(given.program or build()).resolve(), 0
    for name, check in (("one by one", one_by_one), ("together", rounds)):
        if given.only not in name:
            continue
        print(name, flush=True)
        try:
            check(program, given)
            print("  fine", flush=True)
        except Bad as e:
            problems += 1
            print(f"PROBLEM  {e}", flush=True)
        except (Exception, SystemExit):
            problems += 1
            print(f"PROBLEM  {name} broke: {traceback.format_exc()[-900:]}", flush=True)
    if problems:
        sys.exit(f"{problems} problems")


if __name__ == "__main__":
    main()
