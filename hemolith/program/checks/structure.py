#!/usr/bin/env python3
"""Changes the structure of tables that have rows, on the real server.

    python3 hemolith/program/checks/structure.py [--program HEMOLITH] [--rows 200000] [--cuts 12] [--seed 1]

What the rows should be is worked out here, in Python. It looks at five things:

  - refusals: which rows a refusal names, and that a login that can't read them only gets the number
  - carry_on: reads and writes from other connections while a change goes through every row
  - out_of_time and client_left: a change that's cut short leaves everything as it was, and works later with the same ID
  - cuts: the power goes at any moment. Afterwards there's all of a change or nothing, and all of it if the server had said so
"""

import argparse
import itertools
import json
import random
import re
import socket
import sys
import threading
import time
import traceback
from decimal import Decimal

from again import Bad, body, need
from databases import make_user
from real import Incomplete, Real, Refused, build, uuid7

GRADES = ("low", "mid", "high")


def fill(client, rows, table="Item"):
    """Adds rows, a thousand in each request."""
    for at in range(0, len(rows), 1000):
        client.ask(";".join(f"insert into {table} set " + ", ".join(f"{k} = {written(v)}" for k, v in row.items() if v is not None) for row in rows[at:at + 1000]))


def written(value):
    return f"'{value}'" if isinstance(value, str) else str(value)


def some_rows(count, rng):
    return [{"n": n, "amount": rng.randrange(1000), "name": None if n % 7 == 3 else f"name {n % 5000}", "grade": rng.choice(GRADES)} for n in range(count)]


ITEM = "create table Item (n int unique, amount int, name text optional, grade enum('low', 'mid', 'high'))"


class TooLittle(Bad):
    """Nothing went wrong, but it didn't see enough to show anything. That's no answer about the server, so nobody may take it for one."""


def refused(client, query, **more):
    try:
        client.ask(query, **more)
    except Refused as e:
        return e
    raise Bad(f"this worked, and it shouldn't have: {query}")


# --- What a refusal says ---

def refusals(program, a):
    with Real(program).start() as server:
        c = server.client()
        c.ask("create table Thing (n int, a int optional, b int optional, grade enum('low', 'mid', 'high'), long text optional)")
        for n in range(30):
            c.ask(f"insert into Thing set n = {n}, grade = '{GRADES[n % 3]}'" + (f", a = {n % 12}" if n % 2 else "") + (f", b = {n}" if n % 5 else ""))
        ids = [id for id, in c.ask("select id from Thing order by n")["rows"]]

        def rows(is_wrong):
            return [ids[n] for n in range(30) if is_wrong(n)]

        # Each request, its code, the rows it's about, and where in the request it says so.
        cases = [
            ("alter table Thing alter column a drop optional", "does_not_fit", rows(lambda n: n % 2 == 0), "a drop"),
            ("alter table Thing alter column b drop optional, alter column a drop optional", "does_not_fit", rows(lambda n: n % 5 == 0), "b drop"),
            ("alter table Thing alter column grade drop value 'mid'", "does_not_fit", rows(lambda n: n % 3 == 1), "'mid'"),
            ("alter table Thing add check (n < 12)", "check_failed", rows(lambda n: n >= 12), None),
            ("alter table Thing add check (0 / (n - 4) = 0)", "divide_by_zero", rows(lambda n: n == 4), None),
        ]
        create = {"allow": "structure", "database": "shop"}
        c.manage("create_role", role="builder")
        c.manage("grant", role="builder", permissions=[create])
        builder = make_user(server, c, "bo", ["builder"])
        for query, code, wrong, place in cases:
            for who in (c, builder):
                e = refused(who, query)
                need((e.status, e.code) == (409, code), f"{query}: {e}")
                m = e.error["details"]["misfits"]
                need(m["table"] == "Thing" and m["count"] == len(wrong), f"{query}: {m}, and it's {len(wrong)} rows")
                need(m.get("first", []) == (sorted(wrong)[:10] if who is c else []), f"{query}: {m}")
                need(who is c or not any(id in json.dumps(e.error) for id in ids), f"someone who can't read Thing was told an ID: {e.error}")
                need("position" in e.error if place else True, f"{query}: {e.error}")
                need(place is None or query[e.error["position"]["start"]:].startswith(place), f"{query}: it points at the wrong change: {e.error}")
        # Two rows with the same value clash, and nothing is ever the same as something that's missing.
        clash = {}
        for n in range(1, 30, 2):
            clash.setdefault(n % 12, []).append(ids[n])
        pairs = sorted([min(lot), id] for lot in clash.values() for id in lot if id != min(lot))
        for who in (c, builder):
            e = refused(who, "alter table Thing add unique (a)")
            m = e.error["details"]["misfits"]
            need((e.status, e.code, m["count"]) == (409, "unique_clash", len(pairs)), f"{e.error}, and it's {len(pairs)} pairs")
            need(sorted(m.get("pairs", [])) == (pairs[:10] if who is c else []), f"{m}, and it's {pairs}")
        c.ask("alter table Thing alter column a type decimal(2)")
        need([v for v, in c.ask("select a from Thing order by n")["rows"]] == [f"{n % 12}.00" if n % 2 else None for n in range(30)], "the numbers changed")
        need(not server.odd_lines(), server.odd_lines())
        return f"{2 * len(cases) + 2} refusals"


# --- Everyone else, while a change is going on ---

SLOW = [
    "alter table Item alter column amount type decimal(2)",
    "create index on Item (name); create index on Item (grade, amount)",
    "alter table Item add check (amount >= 0)",
    "alter table Item alter column grade type enum('high', 'mid', 'low')",
    "alter table Item add unique (n, name), alter column amount type int",
]


def carry_on(program, a):
    """On a busy machine, a change can be over after two reads. Then it does everything again with more rows, up to four times as many."""
    for more in (1, 2, 4):
        try:
            return carry_on_with(program, some_rows(more * a.rows, random.Random(a.seed)))
        except TooLittle as e:
            print(f"carry_on, with {more * a.rows} rows: {e}", flush=True)
            last = e
    raise last


def carry_on_with(program, rows):
    with Real(program).start() as server:
        c = server.client(timeout=300)
        c.ask(ITEM)
        c.ask("create table Other (n int unique)")
        threads = [threading.Thread(target=fill, args=(server.client(timeout=300), rows[i::4])) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        total, wrong, over = sum(r["amount"] for r in rows if r["n"] < 1000), [], threading.Event()
        reads, writes, added = [], [], []

        def read():
            mine = server.client(timeout=300)
            while not over.is_set():
                began = time.monotonic()
                try:
                    (count, got), = mine.ask("select count(*) as c, sum(amount) as s from Item where n < 1000")["rows"]
                    if count != 1000 or Decimal(got) != total:
                        wrong.append(f"{count} rows with {got}, and it's {total}")
                except Exception as e:
                    wrong.append(f"a read got {e!r}")
                reads.append((began, time.monotonic()))

        def write():
            mine, n = server.client(timeout=300), len(rows)
            while not over.is_set():
                began = time.monotonic()
                try:
                    mine.ask(f"insert into Other set n = {n}; insert into Item set n = {n}, amount = 5, grade = 'mid'", write_id=uuid7())
                    added.append(n)
                except Exception as e:
                    wrong.append(f"a write got {e!r}")
                writes.append((began, time.monotonic()))
                n += 1

        others = [threading.Thread(target=f) for f in (read, read, read, write)]
        for t in others:
            t.start()
        changes, said = [], []
        for query in SLOW:
            began = time.monotonic()
            c.ask(query, time_limit_ms=240000)
            changes.append((query, began, time.monotonic()))
            time.sleep(0.2)
        over.set()
        for t in others:
            t.join()
        need(not wrong, f"{len(wrong)} went wrong, such as {wrong[:3]}")
        want = [[r["n"], r["amount"], r["name"], r["grade"]] for r in rows] + [[n, 5, None, "mid"] for n in added]
        need(c.ask("select n, amount, name, grade from Item order by n", row_limit=len(want) + 1)["rows"] == want, "the rows aren't what they were")
        need([n for n, in c.ask("select n from Other order by n")["rows"]] == added, "a write is missing or there twice")
        # The new indexes have to give what the rows say.
        for grade in GRADES:
            need(c.value(f"select count(*) as c from Item where grade = '{grade}' and amount = 5") == sum(1 for _, amount, _, g in want if (amount, g) == (5, grade)), f"the index on grade is wrong for {grade}")
        need(c.value("select count(*) as c from Item where name = 'name 8'") == sum(1 for r in want if r[2] == "name 8"), "the index on name is wrong")
        need(not server.odd_lines(), server.odd_lines())
        # Now that all of it is right, whether it shows anything.
        for query, began, ended in changes:
            inside = [e - b for b, e in reads if b >= began and e <= ended]
            held = [e - b for b, e in writes if b < ended and e > began]
            if len(inside) < 5 or not held:
                raise TooLittle(f"only {len(inside)} reads and {len(held)} writes during {query}, which took {ended - began:.2f} s, so this shows nothing")
            said.append(f"{ended - began:.2f} s with {len(inside)} reads (longest {max(inside):.2f} s), longest write {max(held):.2f} s: {query}")
        if len(added) < 5:
            raise TooLittle(f"only {len(added)} writes, so this shows nothing")
        return "\n    ".join([f"{len(reads)} reads and {len(writes)} writes", *said])


# --- Cut short ---

CHANGE = "alter table Item alter column amount type decimal(2), add unique (name, n); create index on Item (grade)"


def state(client):
    return client.ask("select n, amount, name, grade from Item order by n", row_limit=10**7)["rows"]


def before_and_after(rows):
    rows = sorted(rows, key=lambda r: r["n"])
    return tuple([[r["n"], amount(r["amount"]), r["name"], r["grade"]] for r in rows] for amount in (int, lambda v: f"{v}.00"))


def cut_short(program, a, cut, sender="ann"):
    """`cut(server, id, seconds)` starts the change and cuts it short after that long. It says whether it did.

    The change can be much quicker than the first time, so that most of the cuts come too late. Then it goes on, each time sooner than the
    soonest that was too late, until three were in time. It gives up after four times as many."""
    rng = random.Random(a.seed)
    rows = some_rows(a.rows // 4, rng)
    was, now = before_and_after(rows)
    with Real(program).start() as server:
        c = server.client(timeout=300)
        c.ask(ITEM)
        fill(c, rows)
        began = time.monotonic()
        need(c.ask(CHANGE) and state(c) == now, "the change itself is wrong")
        took, done, tried, too_late = time.monotonic() - began, 0, 0, 1.0
        c.ask("alter table Item alter column amount type int, drop unique (name, n); drop index on Item (grade)")
        need(state(c) == was, "changing it back is wrong")
        shares = [0.02, 0.1, 0.25, 0.4, 0.55]
        while tried < len(shares) or done < 3 and tried < 4 * len(shares):
            id, share = uuid7(), shares[tried] if tried < len(shares) else too_late * rng.random()
            tried += 1
            if not cut(server, id, took * share):
                too_late = min(too_late, share)
            else:
                done += 1
                need(state(c) == was, "it was cut short, and changed something")
                need(refused(c, "drop index on Item (grade)").code, "it was cut short, and left an index")
            c = server.client(timeout=300)
            first = server.client(sender, timeout=300).send(body(CHANGE, id))
            need(first[0] == 200 and state(c) == now, f"it was cut short, and then it got {first} with the same ID")
            need(server.client(sender).send(body(CHANGE, id)) == first, "it got another answer the third time")
            c.ask("alter table Item alter column amount type int, drop unique (name, n); drop index on Item (grade)")
        if done < 3:
            raise TooLittle(f"only {done} of {tried} were cut short, so this shows nothing")
        return f"{done} of {tried} were cut short, out of about {took:.2f} s"


def out_of_time(program, a):
    def cut(server, id, seconds):
        status, got = server.client(timeout=300).send(body(CHANGE, id, time_limit_ms=max(1, int(seconds * 1000))))
        if status == 200:
            return False
        error = json.loads(got)["error"]
        need(error["code"] == "out_of_time" and not error["settled"], f"it got {status} {error}")
        return True
    return cut_short(program, a, cut)


def start_and_leave(server, who, sent, seconds):
    """Sends a request and waits this long. Says whether it was still going."""
    s = socket.create_connection(("127.0.0.1", server.port))
    head = f"POST /query HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: {server.client(who).login}\r\nContent-Length: {len(sent)}\r\n\r\n"
    s.sendall(head.encode() + sent)
    s.settimeout(max(seconds, 0.001))
    try:
        return s, not s.recv(1)
    except TimeoutError:
        return s, True


def client_left(program, a):
    def cut(server, id, seconds):
        def ended():
            return re.findall(r'code=(\w+) .*user="leo"', server.log())

        if "leo" not in server.passwords:
            admin = server.client()
            admin.manage("create_role", role="builder")
            admin.manage("grant", role="builder", permissions=[{"allow": "structure", "database": "shop"}])
            make_user(server, admin, "leo", ["builder"])
        before = len(ended())
        s, was_going = start_and_leave(server, "leo", body(CHANGE, id).encode(), seconds)
        s.close()
        until = time.monotonic() + 20
        while len(ended()) == before:
            need(time.monotonic() < until, "the request never ended")
            time.sleep(0.01)
        # It can be saved already by the time anyone notices, and then the log says something else.
        return was_going and ended()[-1] == "client_left"
    return cut_short(program, a, cut, sender="leo")


# --- The power goes ---

def cuts(program, a):
    """Every cut is on a new server, so that each one has the change in its log when it opens again.

    A change can also be on the disk before the server says so. That moment is short, so two of five cuts wait for it, on a disk whose log takes
    longer to flush. Of the first two, one loses nothing and one loses everything, so that both of those happen."""
    seen = {"before": 0, "after": 0, "after a reply": 0}
    # How long the change took each time that nothing cut it short. It depends on what else the machine is doing.
    took = [0.05]

    def one(seed):
        rng = random.Random(seed)
        rows = some_rows(4000, rng)
        was, now = before_and_after(rows)
        with Real(program, plug=True) as server:
            in_flush = seed % 5 > 2
            if in_flush:
                server.env["PLUG_SLOW"] = "300 databases/1/log"
            server.start()
            c, answer = server.client(timeout=120), []
            c.ask(ITEM)
            fill(c, rows)

            def change():
                try:
                    answer.append(server.client(timeout=120).send(body(CHANGE, id))[0])
                except (OSError, Incomplete, ValueError):
                    pass
                except Exception as e:  # http.client has errors of its own for a connection that ends
                    answer.append(repr(e)) if "Disconnected" not in repr(e) and "IncompleteRead" not in repr(e) else None

            id = uuid7()
            t = threading.Thread(target=change)
            # Four of these run at once and share the list, so this has to be a copy.
            known = sorted(took)
            usual = known[len(known) // 2]
            began = time.monotonic()
            t.start()
            # Some wait for the reply and cut straight after it, to see whether it was true.
            if seed % 5 < 2:
                t.join()
                took.append(time.monotonic() - began)
            elif in_flush:
                server.wait_for_log("databases/1", id, lambda: not t.is_alive())
            else:
                time.sleep(rng.random() * 1.2 * usual)
            server.pull_plug(rng, {3: "none", 4: "all"}.get(seed % 10))
            t.join()
            # Whatever the server said before that has to be true, also if its answer was still on its way.
            said = list(answer)
            server.start()
            c = server.client(timeout=120)
            got = state(c)
            need(got in (was, now), f"seed {seed}: neither before nor after the change")
            need(said != [200] or got == now, f"seed {seed}: the server said it was done, and it's gone")
            seen["after a reply" if said == [200] else "after" if got == now else "before"] += 1
            # The same ID does it if it wasn't done, and only then.
            first = c.send(body(CHANGE, id))
            need(first[0] == 200 and state(c) == now, f"seed {seed}: with the same ID it got {first}")
            need(c.value("select count(*) as c from Item where grade = 'mid'") == sum(r["grade"] == "mid" for r in rows), f"seed {seed}: the new index is wrong")
            # And once more from the log, with the finished change in it.
            server.pull_plug(rng)
            server.start()
            need(state(server.client(timeout=120)) == now, f"seed {seed}: it's gone after a second cut")
            need(not server.odd_lines(), server.odd_lines())

    failed = []

    # Where a cut lands is partly luck. So it goes on until each kind has happened, up to four times as many.
    seeds, first = itertools.count(a.seed * 1000), a.seed * 1000

    def several():
        while (seed := next(seeds)) < first + a.cuts or not all(seen.values()) and not failed and seed < first + 4 * a.cuts:
            try:
                one(seed)
            except BaseException as e:  # A server that doesn't start ends its thread with SystemExit, and nobody would hear of it.
                failed.append(e)

    threads = [threading.Thread(target=several) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if failed:
        raise Bad(f"{len(failed)} of {len(failed) + sum(seen.values())} went wrong, such as this one: {failed[0]!r}")
    if not all(seen.values()):
        raise TooLittle(f"that's not enough of every kind to show anything: {seen}")
    return ", ".join(f"{n} {what}" for what, n in seen.items())


def main():
    ask = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument("--program")
    ask.add_argument("--rows", type=int, default=200_000)
    ask.add_argument("--cuts", type=int, default=12)
    ask.add_argument("--seed", type=int, default=1)
    ask.add_argument("--only", choices=[f.__name__ for f in ALL])
    a = ask.parse_args()
    program, ok = a.program or build(), True
    for part in ALL:
        if a.only in (None, part.__name__):
            began, mark, broke = time.monotonic(), "", ""
            try:
                said = part(program, a)
            except Exception as e:
                ok, mark, said = False, "PROBLEM  ", str(e) if isinstance(e, Bad) else traceback.format_exc()[-900:]
                broke = " broke" if isinstance(e, TooLittle) else ""  # plant_mistakes.py looks for this word
            print(f"{mark}{part.__name__}{broke}: {said} ({time.monotonic() - began:.0f} s)", flush=True)
    sys.exit(not ok)


ALL = [refusals, carry_on, out_of_time, client_left, cuts]

if __name__ == "__main__":
    main()
