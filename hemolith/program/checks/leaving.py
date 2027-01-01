#!/usr/bin/env python3
"""Clients that leave straight after they send a request, in every way that a client can, and what became of their requests.

    python3 hemolith/program/checks/leaving.py [--program HEMOLITH] [--clients 40] [--json FILE]

Each line of the table is one kind of request and one way to leave: how the log says those requests ended, and how many of the writes
are in the table afterwards. Run it on two builds to see what a change does to clients like these.

  a quick read       It can be over before anyone looks for its client, and then it counts as answered.
  a slow read        Its client is missed while it runs, so nobody gets an answer and it stops early.
  a quick write      It's looked at before it begins and again before it's saved.
  a write with an ID The same, with a look just before it's saved.
  a write that waits The server runs one request at a time here, and something slow is running. By its turn its client has gone.
  a read that waits  The same. It would be quick, and it's still looked at before it runs, because it came long ago by then.
  a refusal that waits  The same, for a write with an ID to a table that isn't there. The refusal mustn't be kept either, so the
                     table is made and every one is sent again.
  left half way      A write that takes a while. Its client goes after it has begun, and before it can have been saved. Then the same
                     with an ID. They take about 30 ms, because a read isn't looked at for 50, and no write may count as one.

Whatever the numbers are, these have to be true: every request has one line in the log, a write is saved if the log says so and only
then, a request that waited never runs, a write that was left half way is never saved, no slow read is answered, and few of them run to
their end.

`ran` counts the reads that had their rows before anyone missed their client. For a read that waited it has to be 0. `nobody_waits.py`
has requests that go on for much longer, and says how soon each one ends.
"""

import argparse
import collections
import contextlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from real import Real, Refused, build, uuid7

# Both look at every row of a table for every row of it.
SLOW = "not exists(Slow as b where b.n * 2 = a.n * 2 + 1)"
SLOW_WRITE = "update One set n = n + 1 where not exists(Slow as a where exists(Slow as b where b.n * 2 = a.n * 2 + 1))"


def reset(s):
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    s.close()


WAYS = {"closes": lambda s: s.close(), "resets": reset, "closes its side": lambda s: s.shutdown(socket.SHUT_WR)}
SAVED = ("ok", "saved_but_client_left")
# What `ends` calls a request that had its rows before the server missed its client.
RAN = "client_left, and it ran"


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def request(login, query, **more):
    body = json.dumps({"database": "shop", "query": query, "time_limit_ms": 60_000, **more}).encode()
    return b"POST /query HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: %s\r\nContent-Length: %d\r\n\r\n" % (login.encode(), len(body)) + body


def ends(server):
    """How each request of the clients that leave has ended. Everyone else here is called hold."""
    lines = [line for line in server.log().split("\n")[:-1] if " request=" in line and 'user="hold"' not in line]
    found = [re.search(r" code=(\S+) .*? rows=(\d+) ", line).groups() for line in lines]
    return collections.Counter(RAN if code == "client_left" and rows != "0" else code for code, rows in found)


def is_running(server):
    """Whether a request has a turn, from the line that SIGUSR1 asks for."""
    before = server.log().count("\nHeld: ")
    server.process.send_signal(10)
    while server.log().count("\nHeld: ") == before:
        time.sleep(0.001)
    return not re.findall(r"^Held: .* running=(\d+)$", server.log(), re.M)[-1] == "0"


def leave(server, make, way, clients, after=0.0):
    """Every client sends its request and leaves. Gives back how those requests ended, and how many clients surely left within
    twice `after`. With `after` they go one at a time, so that no request has to wait for another one. Then more of them go if few
    were in time, because a busy machine can hold this script up as well."""
    before, in_time, n = ends(server), 0, 0
    login = server.client("ann").login
    at_once = 1 if after else 8
    while n < clients or after and in_time < clients / 2 and n < clients * 10:
        group = []
        for i in range(n, n + 1 if after else min(n + at_once, clients)):
            s, sent = socket.create_connection(("127.0.0.1", server.port)), make(login, i)
            group.append((s, time.monotonic()))
            s.sendall(sent)
            if not after:
                WAYS[way](s)
        if after:
            time.sleep(after)
            for s, began in group:
                WAYS[way](s)
                in_time += time.monotonic() - began < after * 2
        until = time.monotonic() + 60
        while sum((ends(server) - before).values()) < n + len(group):
            need(time.monotonic() < until, f"only {ends(server) - before} of {n + len(group)} requests have ended")
            time.sleep(0.01)
        for s, _ in group:
            s.close()
        n += len(group)
    found = ends(server) - before
    need(sum(found.values()) == n, f"{found} are more than the {n} requests")
    need(not after or in_time >= clients / 2, f"only {in_time} of {n} clients left in time, so this shows nothing")
    return found, in_time


def worked(server):
    """How long the server has had a processor until now, in seconds, with all its threads together."""
    return sum(int(Path(f"/proc/{server.process.pid}/task/{t}/schedstat").read_text().split()[0]) for t in os.listdir(f"/proc/{server.process.pid}/task")) / 1e9


def rows_for(server, client, seconds):
    """Fills the table until going through it like that takes the server this much work, even at its quickest. By the clock it can only take
    longer. That doesn't go for a time by the clock: on a busy machine most of it can be waiting for a processor, and not a moment later."""
    def once():
        before = worked(server)
        client.ask(f"select count(*) from Slow as a where {SLOW}", time_limit_ms=60_000)
        return worked(server) - before
    while True:
        if once() >= seconds and (took := min(once() for _ in range(4))) >= seconds:
            return took
        count = client.value("select count(*) from Slow")
        client.ask(";".join(f"insert into Slow set n = {count + i}" for i in range(max(100, count // 4))))


def saved(client, note):
    return client.value(f"select count(*) from Done where note = '{note}'")


def make_tables(server):
    hold = server.client("hold", timeout=120)
    hold.ask("create table Slow (n int); create table One (n int); create table Done (n int, note text)")
    hold.ask("insert into One set n = 0;" + ";".join(f"insert into Done set n = {n}, note = 'there'" for n in range(200)))
    return hold


def run(server, clients, rows):
    hold = make_tables(server)
    # Quick enough to be a write that takes about this long, and slow enough for a client to leave during it. A processor can be twice as
    # quick a moment later, when the other checks on the machine are done. So they leave early enough that even then the write isn't over.
    part = rows_for(server, hold, 0.03)

    def write(note, **more):
        return lambda login, i: request(login, f"insert into Done set n = {i}, note = '{note}'", **{k: v() for k, v in more.items()})

    for kind, more in (("left half way", dict), ("left half way, ID", lambda: {"write_id": uuid7()})):
        for way in WAYS:
            before = hold.value("select n from One")
            found, in_time = leave(server, lambda login, i: request(login, SLOW_WRITE, **more()), way, clients, after=part / 6)
            rows.append((kind, way, found, hold.value("select n from One") - before, sum(found.values()) - in_time))
    for way in WAYS:
        found, _ = leave(server, lambda login, i: request(login, f"select n, note from Done where n = {i}"), way, clients)
        rows.append(("a quick read", way, found, None, None))
    for kind, more in (("a quick write", {}), ("a write with an ID", {"write_id": uuid7})):
        for way in WAYS:
            found, _ = leave(server, write(f"{kind} {way}", **more), way, clients)
            rows.append((kind, way, found, saved(hold, f"{kind} {way}"), None))
    rows_for(server, hold, 0.4)
    for way in WAYS:
        found, _ = leave(server, lambda login, i: request(login, f"select count(*) from Slow as a where {SLOW}"), way, clients)
        rows.append(("a slow read", way, found, None, None))


@contextlib.contextmanager
def something_slow(server):
    """Has the only turn from before the block begins."""
    slow = threading.Thread(target=lambda: server.client("hold", timeout=120).ask(f"select count(*) from Slow as a where {SLOW}", time_limit_ms=60_000))
    slow.start()
    while not is_running(server):
        time.sleep(0.001)
    yield
    slow.join()


def send_again(server, body):
    try:
        server.client("ann").ask(**body, time_limit_ms=60_000)
        return "ok"
    except Refused as e:
        return e.code


def run_waiting(server, clients, rows):
    """One request runs at a time, and a slow one is running."""
    hold = make_tables(server)
    rows_for(server, hold, 0.2)
    for kind, way in [(kind, way) for kind in ("a write that waits", "a read that waits") for way in WAYS]:
        note, done = f"waits {way}" if "write" in kind else None, collections.Counter()
        for n in range(0, clients, 8):
            query = f"insert into Done set n = 1, note = '{note}'" if note else "select n, note from Done where n = 1"
            with something_slow(server):
                found, _ = leave(server, lambda login, i: request(login, query), way, min(8, clients - n))
            done.update(found)
        rows.append((kind, way, done, saved(hold, note) if note else None, None))
    for number, way in enumerate(WAYS):
        # The same bytes each time a client's request goes out, so they're the same write.
        bodies = [{"query": f"insert into Later{number} set n = {i}", "write_id": uuid7()} for i in range(clients)]
        done = collections.Counter()
        for n in range(0, clients, 8):
            with something_slow(server):
                found, _ = leave(server, lambda login, i: request(login, **bodies[n + i]), way, min(8, clients - n))
            done.update(found)
        hold.ask(f"create table Later{number} (n int)")
        again = collections.Counter(send_again(server, body) for body in bodies)
        need(again == {"ok": clients}, f"a refusal that waits, {way}: sent again once the table was there, they ended with {dict(again)}")
        need(hold.value(f"select count(*) from Later{number}") == clients, f"a refusal that waits, {way}: sent again, they aren't all there")
        rows.append(("a refusal that waits", way, done, None, None))


def check(rows):
    """What's wrong with the numbers, whatever they are."""
    for kind, way, found, there, late in rows:
        said = sum(found[code] for code in SAVED)
        if there is not None and there != said:
            yield f"{kind}, {way}: {there} are saved, and the log says {said}"
        if kind.endswith("waits") and set(found) != {"client_left"}:
            yield f"{kind}, {way}: some began, and their clients had gone before their turn, {dict(found)}"
        if kind.startswith("left half way") and there > late:
            yield f"{kind}, {way}: {there} were saved, and all but {late} of their clients had gone before that"
        if kind == "a slow read" and set(found) - {"client_left", RAN}:
            yield f"{kind}, {way}: some were answered, {dict(found)}"
        if kind == "a slow read" and found[RAN] > sum(found.values()) / 4:
            yield f"{kind}, {way}: {found[RAN]} ran to their end, and their clients had long gone"
        if there is None and found["saved_but_client_left"]:
            yield f"{kind}, {way}: the log says that {found['saved_but_client_left']} were saved, and a read saves nothing"
        if set(found) - {*SAVED, "client_left", RAN}:
            yield f"{kind}, {way}: some ended in another way, {dict(found)}"


def on_its_own(program, clients, act, **settings):
    """The rows of the table that this fills, and what went wrong."""
    rows = []
    with Real(program, **settings) as server:
        server.passwords["hold"] = server.command("setup", server.data, "hold").stdout.strip()
        try:
            server.start()
            act(server, clients, rows)
            need(server.stop() == 0 and not server.odd_lines(), f"it didn't stop well: {server.odd_lines()}")
        except Bad as e:
            return rows, [str(e)]
    return rows, []


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--clients", type=int, default=40, help="how many for each kind and way")
    options.add_argument("--json", help="also write the numbers here")
    given = options.parse_args()
    program = Path(given.program or build()).resolve()
    with ThreadPoolExecutor(2) as pool:
        # Both have servers of their own, so they go side by side.
        parts = [pool.submit(on_its_own, program, given.clients, run), pool.submit(on_its_own, program, given.clients, run_waiting, running=1, turn_wait_ms=60_000)]
        rows, wrong = (sum(found, []) for found in zip(*(part.result() for part in parts)))
    wrong += check(rows)
    print(f"{'':20} {'its client':16} {'ok':>4} {'saved, client left':>19} {'client left':>12} {'ran':>4} {'in the table':>13}")
    for kind, way, found, there, _ in rows:
        print(f"{kind:20} {way:16} {found['ok']:>4} {found['saved_but_client_left']:>19} {found['client_left'] + found[RAN]:>12} {found[RAN]:>4} {'-' if there is None else there:>13}")
    if given.json:
        Path(given.json).write_text(json.dumps([(kind, way, dict(found), there) for kind, way, found, there, _ in rows]))
    for what in wrong:
        print(f"PROBLEM  {what}")
    if wrong:
        sys.exit(f"{len(wrong)} problems")
    print("Every request has one line, and the log agrees with the table.")


if __name__ == "__main__":
    main()
