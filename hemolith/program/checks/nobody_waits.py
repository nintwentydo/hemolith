#!/usr/bin/env python3
"""Requests that work for a long time without any rows, and nobody waits for them any more.

    python3 hemolith/program/checks/nobody_waits.py [--program HEMOLITH]

Each kind of request here would go on for a minute. After a second its client leaves, in one of three ways, or the server is told to
stop. Then every one of them has to end soon, and not only once its own time is up:

  a client that left   The log has the request's line within 3 seconds, and it says `client_left`. A request like it whose client stays goes
                       on all the while.
  a server that stops  Every client hears `stopping`, and the server ends with 0. With 1 it would say that something hangs.

Either way none of the writes is saved. A write with an ID can be sent again, with the same bytes, and then it happens once. That goes for one
with a mistake in it too: its refusal wasn't kept, so it's no answer for good. Here it's right by the time it's sent again.

  no rows          A read that looks at everything and finds nothing.
  rows             One that finds a row now and then. The engine has them all before it sends any.
  a count          One that has a single row, at its very end.
  a slow order     One that works out what to sort by.
  a write          One that's long before it changes anything.
  a write, ID      The same with an ID.
  a waiting write  A quick one, behind a long one in the same database.
  a mistake, ID    A write with an ID that needs a table that isn't there, behind the same long one. Its refusal waits for a turn to be kept.
"""

import argparse
import json
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from leaving import WAYS, Bad, need
from real import Real, build, uuid7

ROWS = 150
SOON = 3.0  # Seconds. The server looks 20 times a second, and a busy machine can stand still for a moment.
# It's never so, and it takes every pair of rows for every row of two more to find out. That's half a billion.
NEVER = "exists(T as b where exists(T as c where exists(T as d where a.n + b.n + c.n + d.n < -1000)))"
LONG = f"exists(T as a where {NEVER})"
# The database each kind runs in, its query, and whether it has an ID. Writes to one database run one at a time.
KINDS = {
    "no rows": ("reads", f"select a.n as n from T as a where {NEVER}", False),
    "rows": ("reads", f"select a.n as n from T as a where not {NEVER}", False),
    "a count": ("reads", f"select count(*) as n from T as a where {NEVER}", False),
    "a slow order": ("reads", f"select a.n as n from T as a order by {NEVER}, a.n", False),
    "a write": ("write", f"update One set n = n + 1 where not {LONG}", False),
    "a write, ID": ("write_id", f"update One set n = n + 1 where not {LONG}", True),
    "a waiting write": ("line", "update One set n = n + 1 where true", False),
    "a mistake, ID": ("line", "insert into Later set n = 1", True),
}
DATABASES = tuple(dict.fromkeys(database for database, _, _ in KINDS.values()))
# Its client stays. It holds up the waiting write, and it shows that only the requests without a client end.
STAYS = ("line", f"update One set n = n + 1 where not {LONG}", False)


class Asked:
    """A request that's on its way, from a user of its own, so that the log says which line is whose."""

    def __init__(self, server, user, kind):
        self.user, (database, query, has_id) = user, kind
        login = server.client(user).login
        body = json.dumps({"database": database, "query": query, "time_limit_ms": 60_000, **({"write_id": uuid7()} if has_id else {})}).encode()
        self.bytes = b"POST /query HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Type: application/json\r\nAuthorization: %s\r\nContent-Length: %d\r\n\r\n" % (login.encode(), len(body)) + body
        self.socket = self.send(server)

    def send(self, server):
        s = socket.create_connection(("127.0.0.1", server.port), timeout=60)
        s.sendall(self.bytes)
        return s

    def ended(self, server):
        """The code in its line of the log, or None as long as there's no line."""
        found = re.findall(rf' code=(\S+) .* user="{self.user}"$', server.log(), re.M)
        return found[-1] if found else None


def read_all(s):
    got = b""
    while piece := s.recv(65536):
        got += piece
    s.close()
    return got.decode()


def begin(server):
    """Sends one of each kind, and gives them back once they've all run for a while."""
    asked = {"stays": Asked(server, "stays", STAYS)}
    time.sleep(0.3)  # So that it's the first in its line.
    asked |= {name: Asked(server, f"u{i}", kind) for i, (name, kind) in enumerate(KINDS.items())}
    time.sleep(1)
    for name, a in asked.items():
        need(a.ended(server) is None, f"{name}: it had already ended with {a.ended(server)}, so this shows nothing")
    return asked


def saved(server, database):
    return server.client("ann").value("select n from One", database=database)


def check_writes(server, asked):
    """None of them was saved, and the ones with an ID still can be."""
    for database in DATABASES:
        need(saved(server, database) == 0, f"{database}: a write was saved, and nobody waited for it")
    # With no rows left, it's a quick one.
    server.client("ann").ask("delete from T where true", database="write_id")
    server.client("ann").ask("create table Later (n int)", database="line")
    for name in ("a write, ID", "a mistake, ID"):
        for _ in range(2):
            heard = read_all(asked[name].send(server))
            need(heard.startswith("HTTP/1.1 200 "), f"{name}: it was sent again and got {heard[-300:]}")
    times = {"a write, ID": saved(server, "write_id"), "a mistake, ID": server.client("ann").value("select count(*) as n from Later", database="line")}
    need(set(times.values()) == {1}, f"both were sent again twice, and this is how often they happened: {times}")


def leave(server, way):
    asked = begin(server)
    stays = asked.pop("stays")
    left = time.monotonic()
    for a in asked.values():
        WAYS[way](a.socket)
    took = {}
    while len(took) < len(asked) and time.monotonic() < left + SOON:
        took |= {name: time.monotonic() - left for name, a in asked.items() if name not in took and a.ended(server)}
        time.sleep(0.02)
    wrong = [f"{name}, its client {way}: it went on for {SOON:.0f} seconds, and nobody waited for it" for name in asked if name not in took]
    wrong += [f"{name}, its client {way}: it ended with {asked[name].ended(server)}" for name in took if asked[name].ended(server) != "client_left"]
    if stays.ended(server):
        wrong.append(f"its client {way}: a request whose client stayed ended with {stays.ended(server)}")
    need(not wrong, "\n".join(wrong))
    WAYS[way](stays.socket)
    while not stays.ended(server):
        need(time.monotonic() < left + 60, "the one whose client stayed never ended")
        time.sleep(0.02)
    check_writes(server, asked)
    need(server.stop() == 0, "it didn't stop well")
    return f"its client {way:16} the last one ended after {max(took.values()):.2f} s"


def stop(server, _):
    asked = begin(server)
    began = time.monotonic()
    code = server.stop()
    took = time.monotonic() - began
    wrong = [f"the server stops: it ended with {code} after {took:.1f} seconds"] if code or took > SOON + server.settings["stop_time_ms"] / 1000 else []
    for name, a in asked.items():
        heard = read_all(a.socket)
        if not (heard.startswith("HTTP/1.1 503 ") and '"code":"stopping"' in heard):
            wrong.append(f"{name}, the server stops: its client heard {heard[-300:]!r}")
        # It never had its turn, so nobody has looked whether it came before.
        elif name == "a mistake, ID" and "If you sent this write before, that one may have worked" not in heard:
            wrong.append(f"{name}, the server stops: it doesn't say that an earlier one may have worked: {heard[-300:]!r}")
    need(not wrong, "\n".join(wrong))
    server.start()
    check_writes(server, asked)
    need(server.stop() == 0, "it didn't stop well the second time")
    return f"the server stops            it took {took:.2f} s"


def on_its_own(program, act, way):
    """What it says, and what's wrong."""
    with Real(program, databases=DATABASES, stop_time_ms=500) as server:
        for user in ("stays", *(f"u{i}" for i in range(len(KINDS)))):
            server.passwords[user] = server.command("setup", server.data, user).stdout.strip()
        try:
            server.start()
            for database in DATABASES:
                server.client("ann").ask("create table T (n int); create table One (n int)", database=database)
                server.client("ann").ask("insert into One set n = 0;" + ";".join(f"insert into T set n = {n}" for n in range(ROWS)), database=database)
            said = act(server, way)
            need(not server.odd_lines(), f"{way or 'the server stops'}: its log has {server.odd_lines()}")
            return said, []
        except Bad as e:
            return None, str(e).split("\n")


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    given = options.parse_args()
    program = Path(given.program or build()).resolve()
    with ThreadPoolExecutor(2) as pool:
        parts = [pool.submit(on_its_own, program, leave, way) for way in WAYS] + [pool.submit(on_its_own, program, stop, None)]
        done = [part.result() for part in parts]
    wrong = [what for _, problems in done for what in problems]
    for said, _ in done:
        if said:
            print(said)
    for what in wrong:
        print(f"PROBLEM  {what}")
    if wrong:
        sys.exit(f"{len(wrong)} problems")
    print("Every request ended soon after nobody waited for it any more.")


if __name__ == "__main__":
    main()
