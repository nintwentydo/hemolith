#!/usr/bin/env python3
"""Everything at once, for a long time: many clients use the real server while this watches whether anything grows without an end.

    python3 hemolith/program/checks/long.py [--program HEMOLITH] [--seconds 60] [--kills 6] [--clients 12] [--ids 0.1] [--seed N]

Clients add customers with orders and lines, change them, move lines about, and delete customers with everything that hangs from them.
Others follow links, read slowly, or leave in the middle of a request. One looks for the nearest vectors, and one changes the structure of
the tables all the time, those of the clients too. A manager makes and removes users, roles and databases. The log goes to a pipe, as it
does in a container.

First the server stays up, and everyone stops for a moment again and again. Each time, nothing is going on and there's about as much
data as before, so there should be about as many open files, threads, memory and disk space as before. If something seems to grow, it goes
on for longer to be sure. Then the server is killed or stopped again and again, always while somebody waits for a write, and what it uses
is compared after every start too. Every fourth time, everything is exported and loaded into a new folder, and the server goes on with that.

What has to be true throughout:

  - Each client's rows are exactly what its answers said, with every field. A write that got no answer is there whole or not at all. Then
    it's sent again with its ID, and happens once.
  - A purchase's total is always the sum of its lines, in every answer, whoever changes them meanwhile.
  - A deleted customer's purchases and lines are gone. `changed` only counts the customer.
  - A search finds exactly the nearest rows, and a change to the structure is there with all of its rows or not at all.
  - What was exported and loaded is all there. A write from before that is refused, because nobody could tell whether it's in the export.
  - The users, roles and databases are the ones whose changes were answered. Only the last change can be either way after a kill.
  - Nobody loses a connection or is refused, except while the server is being stopped.
  - The server says nothing odd, and it doesn't end by itself.
"""

import argparse
import collections
import http.client
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import statistics
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

from real import Incomplete, Real, Refused, build, threads, uuid7

STRUCTURE = """
create table Customer (number int unique, region text, pad text);
create table Purchase (number int unique, customer references Customer inverse purchases on delete cascade, total int);
create table Line (number int unique, purchase references Purchase inverse lines on delete cascade, quantity int, pad text);
create table Place (number int unique);
create table Road (number int unique, origin references Place inverse ways_out on delete cascade, destination references Place inverse ways_in on delete cascade, from origin to destination);
create index on Customer (region);
create table Text (number int unique, words text);
create table Photo (number int unique, looks vector(8, euclidean) optional);
create table Shift (number int unique, amount int, name text);
create table Stage (at int)
"""
LONG = 800_000  # bytes
STEP = 16.8  # MB. How much a file grows at a time.
PLACES = 40
SHIFTS = 400
TOTALS = "select number, total, sum(quantity from lines) as there from Purchase"
REGIONS = "select purchase.customer.region, sum(quantity) as n from Line group by purchase.customer.region"
PATIENCE = 60  # Seconds. The server gives up on a request after 30, and may need a moment to say so.
GONE = (ConnectionError, http.client.HTTPException, Incomplete, TimeoutError, OSError)
# How much more a quiet server may have than it had before, and for how much of what it had. Anything that grows gets past it sooner or later.
SPARE = {"files": (1, 0), "threads": (1, 0), "memory MB": (12, 0.05), "log files MB": (16, 0), "data files MB": (16, 0)}

problems, problems_lock = [], threading.Lock()


def problem(text):
    with problems_lock:
        problems.append(text)
        if len(problems) <= 20:
            print("PROBLEM ", text, flush=True)


class Machine(threading.Thread):
    """Notes when the server's threads want a processor and don't get one, so that nobody looks for a slow answer in the wrong place."""

    def __init__(self, server):
        super().__init__(daemon=True)
        self.server, self.waits = server, collections.deque(maxlen=60)

    def run(self):
        before, since, pid, last = {}, {}, None, time.monotonic()
        while True:
            time.sleep(1)
            now = time.monotonic()
            late, last = now - last - 1, now
            if pid != self.server.process.pid:
                before, since, pid = {}, {}, self.server.process.pid
            try:
                here = {task: (state, ran) for task, (state, ran, _) in threads(pid).items()}
            except OSError:
                continue  # It's between two starts.
            for task, (state, ran) in here.items():
                since[task] = since.get(task, 0) + 1 + late if state == "R" and before.get(task) == ran else 0
                before[task] = ran
            self.waits.append((max(since.values(), default=0), late))

    def story(self):
        waited, late = (max(which, default=0) for which in zip(*self.waits)) if self.waits else (0, 0)
        return f"In the last minute, a thread of the server wanted a processor for {waited:.0f} s without getting one, and this check itself was held up for {late:.0f} s"


class Pause:
    """Lets everyone stop at a moment when they have nothing under way."""

    def __init__(self):
        self.lock, self.is_on, self.working, self.is_over = threading.Condition(), False, 0, False

    def step(self):
        """Before each piece of work. False once it's over."""
        with self.lock:
            self.working -= 1
            self.lock.notify_all()
            self.lock.wait_for(lambda: self.is_over or not self.is_on)
            self.working += 1
            return not self.is_over

    def stop_all(self, timeout=120):
        with self.lock:
            self.is_on = True
            if not self.lock.wait_for(lambda: self.working == 0, timeout):
                raise SystemExit("someone is still waiting for an answer after two minutes")

    def go_on(self):
        with self.lock:
            self.is_on = False
            self.lock.notify_all()

    def finish(self):
        with self.lock:
            self.is_over = True
            self.lock.notify_all()


class Person:
    """Someone who keeps doing something, and starts again when the server has been away."""

    def __init__(self, everyone, name, seed):
        self.all, self.name, self.random, self.counts = everyone, name, random.Random(f"{seed}/{name}"), collections.Counter()
        self.client, self.life, self.ready = None, None, None  # `ready` is the last start after which it had checked what's there

    def run(self):
        pause = self.all.pause
        with pause.lock:
            pause.working += 1
        try:
            while pause.step():
                now = self.all.life
                if now % 2:
                    time.sleep(0.01)  # The server is on its way out, or not there yet.
                    continue
                try:
                    if self.client is None or self.life != now:
                        self.hang_up()
                        self.life, self.client = now, self.all.server.client(timeout=PATIENCE)
                        self.back()
                        self.ready = now
                    self.work()
                except GONE as e:
                    self.lost(e)
                except Refused as e:
                    if e.code != "stopping":
                        raise
                    self.lost(e)
        except Exception as e:  # A check that crashes mustn't look like one that passed.
            problem(f"{self.name}: {type(e).__name__} {e}\n{traceback.format_exc()[-500:]}")
        finally:
            self.hang_up()
            with pause.lock:
                pause.working -= 1
                pause.lock.notify_all()

    def lost(self, why):
        """The only good reason is that the server has been stopped since this client connected."""
        self.hang_up()
        self.counts["cut off"] += 1
        if self.all.life == self.life:
            problem(f"{self.name}: no answer, and nobody stopped the server: {type(why).__name__} {why}\n         {self.all.machine.story()}")
            time.sleep(0.2)

    def hang_up(self):
        if self.client:
            self.client.close()
        self.client = None

    def back(self):
        pass


class Rows:
    """What one seller has: every row, with every field, apart from totals. A total is always worked out from the lines."""

    def __init__(self):
        self.customers, self.purchases, self.lines = {}, {}, {}  # number -> (region, pad), its customer, (purchase, quantity, pad)

    def copy(self):
        new = Rows()
        new.customers, new.purchases, new.lines = map(dict, (self.customers, self.purchases, self.lines))
        return new

    def of(self, customer):
        return [p for p, c in self.purchases.items() if c == customer]

    def lines_of(self, purchase):
        return [n for n, (p, _, _) in self.lines.items() if p == purchase]

    def remove(self, customer):
        gone = set(self.of(customer))
        del self.customers[customer]
        self.purchases = {p: c for p, c in self.purchases.items() if p not in gone}
        self.lines = {n: line for n, line in self.lines.items() if line[0] not in gone}

    def everything(self):
        """As the server should give it."""
        totals = collections.Counter()
        for p, quantity, _ in self.lines.values():
            totals[p] += quantity
        return (sorted([c, region, pad] for c, (region, pad) in self.customers.items()), sorted([p, c, totals[p]] for p, c in self.purchases.items()),
                sorted([n, *line] for n, line in self.lines.items()))

    def __len__(self):
        return len(self.customers) + len(self.purchases) + len(self.lines)


class Seller(Person):
    """Has customers of its own, that nobody else changes. So it knows every row."""

    MOST = 8

    def __init__(self, everyone, i, seed):
        super().__init__(everyone, f"seller {i}", seed)
        self.i, self.next, self.rows = i, 0, Rows()
        self.pending = None  # the body of a write that got no answer yet, how many rows it changes, and all rows after it
        self.is_first = True  # nobody has tried that write yet
        self.exports = 0  # how many exports there had been when that write was made

    def number(self):
        self.next += 1
        return self.i * 10_000_000 + self.next

    def write(self, query, parameters, changed, after, has_id):
        body = {"database": "shop", "query": query, "parameters": parameters}
        if has_id:
            body["write_id"] = uuid7()
        self.pending, self.is_first, self.exports = (json.dumps(body), changed, after), True, self.all.exports
        if has_id and self.random.random() < 0.1:
            self.is_first = False
            leave(self.all.server, self.client.login, self.pending[0], self.random.choice((0, 0.001, 0.01)))
            self.counts["left, and sent it again"] += 1
        self.settle()

    def settle(self):
        body, changed, after = self.pending
        was_first, self.is_first = self.is_first, False
        status, got = self.client.send(body)
        answer = json.loads(got)
        if "error" in answer:
            e = Refused(status, answer["error"])
            if was_first and e.maybe_done is False:
                self.pending = None  # It changed nothing, so the next look mustn't find any of it.
                self.counts["refused, so it isn't there"] += 1
            raise e
        if status != 200 or list(answer)[-1] != "complete" or answer["complete"] is not True:
            problem(f"{self.name}: a {status} that isn't whole: {got[-200:]}")
        if type(answer["changed"]) is not int or answer["changed"] != changed:
            problem(f"{self.name}: it says it changed {answer['changed']} rows, and it's {changed}: {body[:300]}")
        self.rows, self.pending = after, None

    def back(self):
        """After a start. If a write got no answer, it's there whole or not at all, and sending it again makes sure that it's there."""
        if self.pending:
            body, changed, after = self.pending
            was_saved, has_id = self.compare(after) is after, "write_id" in body
            if has_id and self.exports != self.all.exports:
                # It's from before an export, and the loaded database can't tell whether it has that write. So it may not do it.
                if (code := json.loads(self.client.send(body)[1]).get("error", {}).get("code")) != "write_id_too_old":
                    if code == "stopping":
                        raise ConnectionError(code)
                    problem(f"{self.name}: a write from before the export got {code or 'done'}, and not write_id_too_old")
                body = json.dumps({**json.loads(body), "write_id": uuid7()})
                self.pending, self.exports, has_id = (body, changed, after), self.all.exports, not was_saved
                self.counts["refused after an export"] += 1
            if was_saved and not has_id:
                self.rows, self.pending = after, None
            else:
                self.settle()
            self.counts["settled after a kill"] += 1
        self.compare()

    def there(self):
        mine = {"a": self.i * 10_000_000, "b": (self.i + 1) * 10_000_000}
        return tuple(sorted(self.client.ask(f"select {fields} where number >= $a and number < $b", mine)["rows"])
                     for fields in ("number, region, pad from Customer", "number, customer.number as c, total from Purchase", "number, purchase.number as p, quantity, pad from Line"))

    def compare(self, other=None):
        """Which it is: the rows it knows, or the other ones that they could be."""
        there = self.there()
        self.counts["compared"] += 1
        for rows in (self.rows, other):
            if rows is not None and there == rows.everything():
                return rows
        want = self.rows.everything()
        for table, mine, theirs in zip(("customers", "purchases", "lines"), want, there):
            if mine != theirs:
                short = lambda rows: [[f[:20] if isinstance(f, str) else f for f in row] for row in rows][:3]
                problem(f"{self.name}: it should have {len(mine)} {table}, and {len(theirs)} are there. Only one of them has {short([r for r in theirs if r not in mine])} or {short([r for r in mine if r not in theirs])}"
                        + (", and a write that got no answer doesn't explain it" if other else ""))
        return None

    def work(self):
        r = self.random
        kind = r.random()
        has_id = self.all.is_killing or r.random() < self.all.ids
        now = self.rows.copy()
        if kind < 0.1:
            self.compare()
            return
        if not now.customers or len(now.customers) < self.MOST and kind < 0.35:
            c, region, pad = self.number(), r.choice(("north", "south")), "p" * r.choice((0, 30, 3000))
            now.customers[c] = region, pad
            query = ["insert into Customer set number = $c, region = $region, pad = $pad"]
            for _ in range(r.randint(1, 4)):
                p = self.number()
                now.purchases[p] = c
                lines = {self.number(): (p, r.randint(1, 9), "l" * r.choice((0, 10, 600))) for _ in range(r.randint(0, 5))}
                now.lines.update(lines)
                query.append(f"insert into Purchase set number = {p}, customer = one(Customer where number = $c), total = {sum(q for _, q, _ in lines.values())}")
                query += [f"insert into Line set number = {n}, quantity = {q}, pad = '{text}', purchase = one(Purchase where number = {p})" for n, (_, q, text) in lines.items()]
            self.write("; ".join(query), {"c": c, "region": region, "pad": pad}, len(query), now, has_id)
            self.counts["added"] += 1
            return
        c = r.choice(list(now.customers))
        if kind < 0.55 or len(now.customers) >= self.MOST:
            if r.random() < 0.3:
                self.compare()  # because afterwards nobody can see whether something was missing
            now.remove(c)
            self.write("delete from Customer where number = $c", {"c": c}, 1, now, has_id)
            self.counts["deleted"] += 1
            return
        p = r.choice(now.of(c))
        if not now.lines_of(p):
            return
        n = r.choice(now.lines_of(p))
        _, q, pad = now.lines[n]
        if kind < 0.65 and len(now.of(c)) > 1:
            other = r.choice([o for o in now.of(c) if o != p])
            now.lines[n] = other, q, pad
            self.write("update Line set purchase = one(Purchase where number = $to) where number = $n; update Purchase set total = total - $q where number = $from; update Purchase set total = total + $q where number = $to",
                       {"n": n, "from": p, "to": other, "q": q}, 3, now, has_id)
            self.counts["moved"] += 1
            return
        more, pad = r.randint(1, 5), "c" * r.choice((0, 50, 2000))
        now.lines[n] = p, q + more, pad
        self.write("update Line set quantity = quantity + $more, pad = $pad where number = $n; update Purchase set total = total + $more where number = $p",
                   {"n": n, "p": p, "more": more, "pad": pad}, 2, now, has_id)
        self.counts["changed"] += 1


def leave(server, login, body, after):
    """Sends all of a request and goes, without waiting for the answer."""
    with socket.create_connection(("127.0.0.1", server.port), timeout=60) as s:
        s.sendall(f"POST /query HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: {login}\r\nContent-Length: {len(body.encode())}\r\n\r\n{body}".encode())
        time.sleep(after)


class Rewriter(Person):
    """Writes one long text over and over, up to four times a second. That's what fills the log, so a log that nobody tidies up shows. After
    a kill, the text is the old one or the new one, and never some of each."""

    def __init__(self, everyone, seed):
        super().__init__(everyone, "rewriter", seed)
        self.could = [0]  # which of its texts can be there

    @staticmethod
    def text(n):
        return (f"{n} " * (LONG // len(f"{n} ") + 1))[:LONG]

    def back(self):
        rows = self.client.ask("select number, words from Text")["rows"]
        there = [n for n in self.could if rows == [[1, self.text(n)]]]
        if not there:
            problem(f"{self.name}: it should have one of its texts {self.could}, and there's {[(number, len(words), words[:20], words[-20:]) for number, words in rows][:3]}")
            there = self.could[-1:]
        self.could = there

    compare = back

    def work(self):
        if self.random.random() < 0.1:
            self.compare()
        now = self.could[-1]
        self.could = [now, now + 1]
        try:
            changed = self.client.ask("update Text set words = $words where number = 1", {"words": self.text(now + 1)})["changed"]
        except Refused as e:
            if e.maybe_done is False:
                self.could = [now]
            raise
        if changed != 1:
            problem(f"{self.name}: it says it changed {changed} rows, and there's one")
        self.could = [now + 1]
        self.counts["long texts"] += 1
        time.sleep(0.2)


class Reader(Person):
    def work(self):
        r, ask = self.random, self.client.ask
        kind = r.random()
        if kind < 0.4:
            for number, total, there in ask(TOTALS)["rows"]:
                if total != there:
                    problem(f"{self.name}: purchase {number} has a total of {total}, and its lines add up to {there}")
        elif kind < 0.6:
            # What the sums have to be is only known when everyone stops. See `whole`.
            rows = ask(REGIONS)["rows"]
            if len({region for region, _ in rows}) != len(rows) or not {region for region, _ in rows} <= {"north", "south"}:
                problem(f"{self.name}: lines lead to these regions: {rows}")
        else:
            start = r.randrange(PLACES)
            # Two roads leave each place. Three steps from anywhere, no road can come twice, so there are 2 * 2 * 2 ways.
            got = ask("select count(*) as n from paths(Road, 3) where start.number = $s and hops = 3", {"s": start})["rows"]
            if got != [[8]]:
                problem(f"{self.name}: from place {start} there are {got} ways of three steps, not 8")
        self.counts["read"] += 1


class Finder(Person):
    """Has photos that nobody else changes, each with a vector, and asks which are nearest to somewhere."""

    MOST = 150

    def __init__(self, everyone, seed):
        super().__init__(everyone, "finder", seed)
        self.next, self.could = 0, [{}]  # which photos can be there: number -> vector, or None

    def back(self):
        there = {n: looks and [float(x) for x in looks] for n, looks in self.client.ask("select number, looks from Photo")["rows"]}
        if there not in self.could:
            problem(f"{self.name}: it should have {' or '.join(str(len(one)) for one in self.could)} photos, and there are {len(there)}, or they look different")
        self.could = [there]

    compare = back

    def somewhere(self):
        # Whole numbers, so that every distance is exact and two are the same only if they really are.
        return [self.random.randint(-3, 3) for _ in range(8)]

    def work(self):
        r, now = self.random, self.could[-1]
        if r.random() < 0.6:
            here = self.somewhere()
            square = lambda number: sum((a - b) ** 2 for a, b in zip(now[number], here))
            want = sorted((square(n), n) for n, looks in now.items() if looks)[:5]
            got = self.client.ask("select number, distance(looks, $here) as far from Photo where looks is not null order by distance(looks, $here), number limit 5", {"here": str(here)})["rows"]
            if [n for n, _ in got] != [n for _, n in want] or any(abs(float(far) - math.sqrt(d)) > 1e-5 for (_, far), (d, _) in zip(got, want)):
                problem(f"{self.name}: the nearest to {here} are {[[n, math.sqrt(d)] for d, n in want]}, and it says {got}")
            self.counts["nearest"] += 1
            return
        after = dict(now)
        if len(now) >= self.MOST:
            gone = r.sample(sorted(now), 50)
            query = "; ".join(f"delete from Photo where number = {n}" for n in gone)
            for n in gone:
                del after[n]
        elif now and r.random() < 0.5:
            n = r.choice(sorted(now))
            after[n] = None if r.random() < 0.2 else self.somewhere()
            query = f"update Photo set looks = {written(after[n])} where number = {n}"
        else:
            new = range(self.next, self.next + r.randint(1, 10))
            self.next = new.stop
            after.update((n, self.somewhere()) for n in new)
            query = "; ".join(f"insert into Photo set number = {n}, looks = {written(after[n])}" for n in new)
        self.could = [now, after]
        try:
            self.client.ask(query)
        except Refused as e:
            if e.maybe_done is False:
                self.could = [now]
            raise
        self.could = [after]


def written(looks):
    return f"'{looks}'" if looks else "null"


class Builder(Person):
    """Changes the structure, over and over: of a table that it knows every row of, and of one that the sellers use."""

    # What each stage changes, and then which fields a row has and what's in them. The last one leads to the first again.
    STAGES = [
        ("alter table Shift drop unique (number, name), drop check (amount >= 0), drop column grade with data", "amount, name", lambda n: [n % 50, f"name {n % 90}"]),
        ("alter table Shift alter column amount type decimal(2)", "amount, name", lambda n: [f"{n % 50}.00", f"name {n % 90}"]),
        ("alter table Shift add column grade enum('low', 'high') default 'low', add check (amount >= 0)", "amount, name, grade", lambda n: [f"{n % 50}.00", f"name {n % 90}", "low"]),
        ("create index on Shift (name); create index on Shift (grade, amount); create index on Line (quantity)", "amount, name, grade", lambda n: [f"{n % 50}.00", f"name {n % 90}", "low"]),
        ("alter table Shift add unique (number, name), alter column amount type int", "amount, name, grade", lambda n: [n % 50, f"name {n % 90}", "low"]),
        ("drop index on Shift (name); drop index on Shift (grade, amount); drop index on Line (quantity)", "amount, name, grade", lambda n: [n % 50, f"name {n % 90}", "low"]),
    ]

    def __init__(self, everyone, seed):
        super().__init__(everyone, "builder", seed)
        self.could = [0]  # which stages it can be at

    def back(self):
        at = self.client.value("select at from Stage")
        if at not in self.could:
            problem(f"{self.name}: the structure should be at stage {self.could}, and it's at {at}")
        self.could = [at]
        _, fields, row = self.STAGES[at]
        if (there := self.client.ask(f"select number, {fields} from Shift order by number")["rows"]) != [[n, *row(n)] for n in range(SHIFTS)]:
            problem(f"{self.name}: at stage {at}, these rows aren't what they should be: {[got for n, got in enumerate(there) if got != [n, *row(n)]][:3]}, of {len(there)}")
        # An index may answer this one, and it's the same with none.
        if (there := self.client.value("select count(*) as n from Shift where name = 'name 7'")) != len(range(7, SHIFTS, 90)):
            problem(f"{self.name}: at stage {at}, {there} rows are called 'name 7', and it's {len(range(7, SHIFTS, 90))}")

    compare = back

    def work(self):
        now = self.could[-1]
        then = (now + 1) % len(self.STAGES)
        self.could = [now, then]
        try:
            # In the same request as the change, so this says after a kill whether the change was made.
            self.client.ask(f"{self.STAGES[then][0]}; update Stage set at = {then} where true")
        except Refused as e:
            if e.maybe_done is False:
                self.could = [now]
            raise
        self.could = [then]
        self.compare()
        self.counts["structure changes"] += 1
        time.sleep(0.2)


class Slow(Person):
    """Asks for a lot, reads it slowly, and goes before the end."""

    def work(self):
        r = self.random
        body = json.dumps({"database": "shop", "query": "select start.number, list(number from edges) as route from paths(Road, 10)", "time_limit_ms": 30_000})
        s = socket.create_connection(("127.0.0.1", self.all.server.port), timeout=60)
        with s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            head = f"POST /query HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: {self.client.login}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            kind = r.randrange(4)
            if kind == 0:
                s.sendall(head[:r.randrange(1, len(head))])
            elif kind == 1:
                s.sendall(head + body.encode()[:r.randrange(len(body))])
            else:
                s.sendall(head + body.encode())
                got = b""
                while b'"rows":[[' not in got and (more := s.recv(1000)):
                    got += more
                if b'"rows":[[' not in got:
                    if b'"stopping"' not in got and got[:13] != b"HTTP/1.1 200 "[:len(got)]:
                        problem(f"{self.name}: this isn't the start of an answer with rows: {got[:300]}")
                    raise ConnectionError(f"only this came: {got[:300]}")
                before, until = self.all.commits(), time.monotonic() + r.choice((0.1, 1, 3))
                while time.monotonic() < until:
                    # All of it is several megabytes, so it can't have ended yet.
                    if not s.recv(1000):
                        raise ConnectionError("the answer ended early")
                    time.sleep(0.01)
                kind = 3 if self.all.commits() > before else 4
            time.sleep(r.random() * 0.1)
        self.counts[("half a head", "half a body", "", "slow while others write", "slow")[kind]] += 1


class Manager(Person):
    """Makes and removes users, roles and databases. Everything of its own has a name that starts with `t`."""

    KINDS = ("user", "role", "database")

    def __init__(self, everyone, seed):
        super().__init__(everyone, "manager", seed)
        self.made, self.has, self.doing = 0, {kind: set() for kind in self.KINDS}, None
        # Each role, user and database whose permissions, roles or rows were answered as saved. And the names that were there from the start.
        self.filled, self.others = set(), None

    def do(self, verb, kind, name, **more):
        """Makes or removes something, and remembers it. Until there's an answer, it could be either way."""
        self.doing = kind, name
        try:
            answer = self.client.manage(f"{verb}_{kind}", **{kind: name}, **more)
        except Refused as e:
            if e.maybe_done is False:
                self.doing = None
            raise
        (self.has[kind].add if verb == "create" else self.has[kind].remove)(name)
        self.filled.discard((kind, name))
        self.doing = None
        return answer

    def there(self):
        lists = {kind: [x if isinstance(x, dict) else {"name": x} for x in self.client.manage(f"list_{kind}s")[f"{kind}s"]] for kind in self.KINDS}
        for kind, inside in (("role", "permissions"), ("user", "roles")):
            for x in lists[kind]:
                if (kind, x["name"]) in self.filled and len(x[inside]) != 1:
                    problem(f"{self.name}: the {inside} of {x['name']} were saved, and now they're {x[inside]}")
        names = {kind: [x["name"] for x in all_of] for kind, all_of in lists.items()}
        others = {kind: sorted(name for name in all_of if not name.startswith("t")) for kind, all_of in names.items()}
        self.others = self.others or others
        if others != self.others or any(len(set(all_of)) != len(all_of) for all_of in names.values()):
            problem(f"{self.name}: at first the lists had {self.others}, and now they have {names}")
        return {kind: {name for name in all_of if name.startswith("t")} for kind, all_of in names.items()}

    def compare(self):
        there = self.there()
        for kind in self.KINDS:
            wrong = there[kind] ^ self.has[kind]
            if self.doing and self.doing[0] == kind:
                wrong.discard(self.doing[1])
            if wrong:
                problem(f"{self.name}: by the answers it got, these are the {kind}s: {sorted(self.has[kind])}. And these are there: {sorted(there[kind])}")
        self.counts["lists compared"] += 1
        self.has, self.doing = there, None

    def back(self):
        self.compare()
        for name in sorted(self.has["database"]):
            if ("database", name) in self.filled:
                self.look_inside(name)
        for kind in self.KINDS:
            for name in sorted(self.has[kind]):
                self.do("remove", kind, name)

    def look_inside(self, base):
        if (rows := self.client.ask("select n from T", database=base)["rows"]) != [[1]]:
            problem(f"{self.name}: the only row of {base} is {rows}")

    def work(self):
        self.made += 1
        manage, n = self.client.manage, self.made
        role, user, base = f"tr{n}", f"tu{n}", f"td{n}"
        self.do("create", "role", role)
        manage("grant", role=role, permissions=[{"allow": "read", "database": "shop", "all_tables": True}])
        self.filled.add(("role", role))
        password = self.do("create", "user", user)["password"]
        manage("give_role", user=user, role=role)
        self.filled.add(("user", user))
        self.all.server.passwords[user] = password
        theirs = self.all.server.client(user, timeout=PATIENCE)
        try:
            theirs.ask("select count(*) as n from Customer")
            try:
                theirs.ask("delete from Customer where true")
                problem("a user who may only read deleted every customer")
            except Refused as e:
                if e.code == "stopping":
                    raise
                if (e.status, e.code) != (403, "missing_permission"):
                    problem(f"a user who may only read tried to delete every customer, and that was refused with {e}")
        finally:
            theirs.close()
            del self.all.server.passwords[user]
        if self.random.random() < 0.3:
            self.do("create", "database", base)
            self.client.ask("create table T (n int); insert into T set n = 1", database=base)
            self.filled.add(("database", base))
            self.look_inside(base)
            self.do("remove", "database", base)
            self.counts["databases"] += 1
        if self.random.random() < 0.2:
            self.compare()
        self.do("remove", "user", user)
        self.do("remove", "role", role)
        self.counts["users"] += 1
        time.sleep(0.02)


def look(server):
    """What the server has now."""
    pid, found = server.process.pid, collections.Counter()
    for f in Path(f"/proc/{pid}/fd").iterdir():
        try:
            found[os.readlink(f).split(":")[0].replace(str(server.data), "")] += 1
        except OSError:
            pass
    status = Path(f"/proc/{pid}/status").read_text()
    number = lambda name: int(status.split(f"{name}:")[1].split()[0])
    sizes = collections.Counter()
    for path in server.data.rglob("*"):
        try:
            if path.is_file():
                sizes["log" if path.name.startswith("log") else "data"] += path.stat().st_blocks * 512
        except FileNotFoundError:
            pass  # A removed database's files go bit by bit.
    return {"files": sum(found.values()), "threads": number("Threads"), "memory MB": number("VmRSS") / 1024, "log files MB": sizes["log"] / 1e6, "data files MB": sizes["data"] / 1e6,
            "databases": len(list((server.data / "databases").iterdir()))}, found


def growing(looks):
    """What's still growing, once a server has got used to its work, which the first third is for. The rest is in three parts. Something
    grows if the last part has more than the one before it, and clearly more than the first. The middle one of each part counts, so that a
    single odd look doesn't."""
    rest = looks[len(looks) // 3:]
    third = len(rest) // 3
    if not third:
        return []
    found = []
    for what, (spare, part) in SPARE.items():
        first, middle, last = (statistics.median(look[what] for look in some) for some in (rest[:third], rest[third:-third], rest[-third:]))
        if last > middle and last - first > max(spare, part * first):
            found.append(f"{what}: {', '.join(f'{one[what]:.0f}' for one in looks)}")
    return found


def most_log(given):
    """How many MB the log files can take. `shop` has two, each of which can get to twice the limit before a write waits. A file grows 16
    MiB at a time. The small database's log stays under 20 MB."""
    return 2 * STEP * math.ceil(2 * given.log_mb / 16) + 20


def too_big(looks, given):
    """What takes more of the disk than it ever should, however steady it is. A file grows 16 MiB at a time, so one that grows slowly
    stands still for minutes in between, and `growing` can't see it. The rows are about as many all the time and fit in one step. What a
    slow reader still needs of the long texts takes a few more. The IDs of writes are kept for a day, so they get a little room for each
    second."""
    most = {"log files MB": most_log(given), "data files MB": 4 * STEP + 0.01 * given.seconds}
    return [f"{what}: {max(look[what] for look in looks):.0f}, and {limit:.0f} is plenty" for what, limit in most.items() if looks and max(look[what] for look in looks) > limit]


def quiet(server, people):
    """Waits until the server is done with everything that was under way. Nobody has a connection then, and only `shop` is left."""
    for p in people:
        p.hang_up()
    until = time.monotonic() + 30
    while True:
        time.sleep(0.3)
        now, found = look(server)
        if found["socket"] <= 1 and now["databases"] == 1:
            return now, found
        if time.monotonic() > until:
            problem(f"30 seconds after everyone stopped, the server still has {found['socket']} sockets and the folders of {now['databases']} databases")
            return now, found


def whole(server, sellers):
    """When everyone has stopped: whether all rows together are the sellers' rows, and lead where they should."""
    try:
        compare_all(server, sellers)
    except Refused as e:  # Nobody else is there and every row is, so there's nothing to refuse. A row that leads nowhere is one reason.
        problem(f"a question about all of the rows was refused with {e}")


def compare_all(server, sellers):
    c, sums = server.client(timeout=PATIENCE), collections.Counter()
    for s in sellers:
        for p, quantity, _ in s.rows.lines.values():
            sums[s.rows.customers[s.rows.purchases[p]][0]] += quantity
    for table in ("Customer", "Purchase", "Line"):
        there, want = c.value(f"select count(*) as n from {table}"), sum(len(getattr(s.rows, table.lower() + "s")) for s in sellers)
        if there != want:
            problem(f"there are {there} rows in {table}, and every client's together are {want}")
    if sorted(there := c.ask(REGIONS)["rows"]) != sorted(map(list, sums.items())):
        problem(f"the lines of each region add up to {there}, and it should be {dict(sums)}")
    if sorted(there := c.ask(TOTALS)["rows"]) != (want := sorted([p, total, total] for s in sellers for p, _, total in s.rows.everything()[1])):
        problem(f"the purchases have these totals: {sorted(there)[:5]}, and it should be {want[:5]}")
    # Nobody ever changes the places and roads.
    if sorted(c.ask("select number from Place")["rows"]) != [[i] for i in range(PLACES)]:
        problem("some of the places are gone, or not what they were")
    if sorted(c.ask("select number, origin.number as a, destination.number as b from Road")["rows"]) != [[i * 2 + k, i, (i + 1 + k) % PLACES] for i in range(PLACES) for k in (0, 1)]:
        problem("some of the roads are gone, or not what they were")
    c.close()


class Piped(Real):
    """A server whose log goes through a pipe, and that has only stopped once all of the log has been read."""

    def __init__(self, *given, **more):
        super().__init__(*given, **more)
        self.pipe, self.read = True, set()

    def follow(self, pipe, path):
        super().follow(pipe, path)
        os.close(pipe)
        self.read.add(path)

    def stop(self, *given, **more):
        code = super().stop(*given, **more)
        until = time.monotonic() + 30
        while self.log_path not in self.read:
            if time.monotonic() > until:
                raise SystemExit("PROBLEM  the server has ended, and its log hasn't")
            time.sleep(0.01)
        return code


class Everyone:
    def __init__(self, server, given, seed):
        self.server, self.ids, self.pause, self.is_killing, self.machine = server, given.ids, Pause(), False, Machine(server)
        self.exports = 0
        self.life = 0  # It's odd from just before the server is told to end until it has started again.
        self.machine.start()
        self.sellers = [Seller(self, i + 1, seed) for i in range(given.clients)]
        self.people = [*self.sellers, *(Reader(self, f"reader {i}", seed) for i in range(3)), *(Slow(self, f"slow {i}", seed) for i in range(4)), Finder(self, seed), Builder(self, seed), Rewriter(self, seed), Manager(self, seed)]
        self.threads = [threading.Thread(target=p.run, daemon=True) for p in self.people]

    def commits(self):
        return sum(s.counts["added"] + s.counts["deleted"] + s.counts["changed"] + s.counts["moved"] for s in self.sellers)

    def rest(self):
        """Lets everyone stop, looks at the server, and lets them go on."""
        manager, until = self.people[-1], time.monotonic() + 60
        while manager.ready != self.life and time.monotonic() < until and self.server.alive():
            time.sleep(0.02)  # Nobody else can remove the databases that it had when the server ended.
        self.pause.stop_all()
        now, found = quiet(self.server, self.people)
        if not any(s.pending for s in self.sellers):
            whole(self.server, self.sellers)
        self.pause.go_on()
        return now, found

    def go_on_from_an_export(self):
        """Exports everything, loads it into a new folder, and puts that in the place of the old one."""
        s = self.server
        new, users = s.folder / "loaded", s.folder / "users.json"
        steps, exports = [], []
        for name in s.command("databases", s.data).stdout.split():
            exports.append(s.folder / f"exported {name}")
            steps += [("export", s.data, name, exports[-1]), ("full-check", exports[-1]), ("load", new, name, exports[-1])]
        for step in [*steps, ("export-users", s.data, users), ("load-users", new, users)]:
            if (ran := s.command(*step, works=False)).returncode:
                raise SystemExit(f"PROBLEM  {step[0]} ended with {ran.returncode}: {ran.stdout[-300:]}{ran.stderr[-300:]}")
        for old in (s.data, *exports):
            shutil.rmtree(old)
        users.unlink()
        new.rename(s.data)
        self.exports += 1

    def end_server(self, how, is_exported=False):
        """Ends it while somebody waits for a write, and starts it again."""
        until = time.monotonic() + 10
        while not any(s.pending for s in self.sellers) and time.monotonic() < until:
            pass
        self.life += 1
        if not self.server.alive():
            problem(f"the server had ended by itself, with {self.server.process.returncode}: {self.server.log()[-300:]}")
        code = self.server.stop(how)
        if code != (0 if how == signal.SIGTERM else -how):
            problem(f"{how.name} ended it with {code}: {self.server.log()[-300:]}")
        self.say_odd_lines()
        if is_exported:
            self.go_on_from_an_export()
        self.server.start()
        self.life += 1

    def say_odd_lines(self):
        log = self.server.log()
        for line in self.server.odd_lines() + re.findall(r"^.* request=.* status=500 .*$", log, re.M):
            problem(f"the server said: {line}")
        if self.server.process.returncode == 0 and not log.endswith("\n"):
            problem(f"the server's last words were cut off: {log[-300:]}")


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--seconds", type=float, default=60, help="how long the server stays up, before the kills")
    options.add_argument("--rounds", type=int, default=12)
    options.add_argument("--kills", type=int, default=6)
    options.add_argument("--clients", type=int, default=12)
    options.add_argument("--ids", type=float, default=0.1, help="how many of the writes have an ID while the server stays up. Each is kept for a day, so these do take room.")
    options.add_argument("--log-mb", type=int, default=4)
    options.add_argument("--preload", help="a library to put between the server and Linux, such as one with a steady disk")
    options.add_argument("--seed", type=int, default=None)
    given = options.parse_args()
    seed = given.seed if given.seed is not None else random.randrange(10 ** 9)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    print(f"seed {seed}", flush=True)
    if given.preload:
        os.environ["LD_PRELOAD"] = given.preload  # for the commands that make the folder and the database
    with tempfile.TemporaryDirectory(prefix="hemolith-long-", dir=os.environ.get("CHECK_FOLDER")) as base:
        os.environ["CHECK_FOLDER"] = base  # The server's folder goes with this one, even if setting it up fails.
        program = given.program or build(into=base)
        started = time.monotonic()
        with Piped(program, ("shop",), cache_mb=8, log_mb=given.log_mb) as server:
            run(server, given, seed)
    if problems:
        sys.exit(f"{len(problems)} problems")
    print(f"Nothing grew, and every row was right after {given.kills} endings. It took {time.monotonic() - started:.0f} s.")


def run(server, given, seed):
    rng = random.Random(seed)
    server.env = {"LD_PRELOAD": given.preload} if given.preload else {}
    server.start()
    c = server.client()
    c.ask(STRUCTURE)
    c.ask("; ".join(f"insert into Place set number = {i}" for i in range(PLACES)))
    c.ask("; ".join(f"insert into Road set number = {i * 2 + k}, origin = one(Place where number = {i}), destination = one(Place where number = {(i + 1 + k) % PLACES})" for i in range(PLACES) for k in (0, 1)))
    c.ask("insert into Text set number = 1, words = $words", {"words": Rewriter.text(0)})
    c.ask("insert into Stage set at = 0; " + "; ".join(f"insert into Shift set number = {n}, amount = {n % 50}, name = 'name {n % 90}'" for n in range(SHIFTS)))
    c.close()
    everyone = Everyone(server, given, seed)
    for t in everyone.threads:
        t.start()

    def long_texts():
        return sum(p.counts["long texts"] for p in everyone.people) * LONG / 1e6

    def watch(rounds, before, texts=0):
        """Looks this many times, and up to twice as often if something seems to grow. `before` is what comes before each look. On a busy
        machine it goes on, up to three times as long, until there have been `texts` MB of long texts."""
        looks, last = [], None
        while len(looks) < rounds or growing(looks) and len(looks) < 2 * rounds or long_texts() < texts and len(looks) < 3 * rounds:
            before()
            # A server that never gets quiet again takes half a minute at each look, and two of those say enough.
            if not server.alive() or len(problems) >= 20 or sum("after everyone stopped" in p for p in problems) >= 2:
                break
            now, last = everyone.rest()
            looks.append(now)
            print(f"  quiet {len(looks)}: " + ", ".join(f"{k} {v:.0f}" for k, v in now.items()) + f", rows {sum(len(s.rows) for s in everyone.sellers)}", flush=True)
        for text in too_big(looks, given):
            problem(f"too big: {text}")
        for text in growing(looks):
            problem(f"still growing: {text}. Open now: {dict(last.most_common(6))}")
        return looks

    def end_and_work():
        # The first one is always a kill, so that even a short run has one.
        endings = everyone.life // 2 + 1
        everyone.end_server(signal.SIGTERM if everyone.life and rng.random() < 0.25 else signal.SIGKILL, is_exported=endings % 4 == 0)
        time.sleep(0.3 + 1.5 * rng.random())

    enough = 1.2 * most_log(given)
    looks = watch(given.rounds, lambda: time.sleep(given.seconds / given.rounds), enough)
    if server.alive() and len(problems) < 20 and long_texts() < enough:
        problem(f"only {long_texts():.0f} MB of long texts went into the log, so a log that nobody tidies up wouldn't show")
    everyone.is_killing = True
    if given.kills and server.alive() and len(problems) < 20:
        print("  Now the endings.", flush=True)
        watch(given.kills, end_and_work)
    everyone.pause.finish()
    for t in everyone.threads:
        t.join(120)
        if t.is_alive():
            raise SystemExit("PROBLEM  someone is still waiting, two minutes after the end")
    if not server.alive():
        return problem(f"the server ended by itself, with {server.process.returncode}:\n{server.log()[-2000:]}")
    # Twice, because the last things that were saved have to be there after another start too.
    for is_again in (False, True):
        for p in (*everyone.sellers, *everyone.people[-4:]):
            p.life, p.client = everyone.life, server.client(timeout=PATIENCE)
            try:
                p.back()
                p.compare()
            except Refused as e:  # Nothing is wrong with the disk, and nobody else is there.
                problem(f"{p.name}: after the end, a question about their own rows was refused with {e}")
            p.hang_up()
        whole(server, everyone.sellers)
        if not server.alive() or (code := server.stop()) != 0:
            problem(f"it didn't stop cleanly, but with {server.process.returncode}: {server.log()[-300:]}")
        everyone.say_odd_lines()
        if not is_again:
            server.start()
    counts = sum((p.counts for p in everyone.people), collections.Counter())
    print("  " + ", ".join(f"{k}: {n}" for k, n in sorted(counts.items())))
    wanted = ["added", "deleted", "changed", "moved", "read", "slow while others write", "half a body", "users", "databases", "long texts", "nearest", "structure changes"]
    wanted += ["left, and sent it again"] if given.ids else []
    wanted += ["cut off", "settled after a kill"] if given.kills >= 3 else []
    if given.kills >= 4 and not everyone.exports:
        problem("it never went on from an export, so this shows less than it says")
    for what in wanted:
        if not counts[what]:
            problem(f"'{what}' never happened, so this shows less than it says")
    if len(looks) < 9:
        problem("there were too few quiet moments to see anything grow")


if __name__ == "__main__":
    main()
