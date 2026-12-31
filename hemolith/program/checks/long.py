#!/usr/bin/env python3
"""Everything at once, for a long time: many clients use the real server while this watches whether anything grows without an end.

    python3 hemolith/program/checks/long.py [--program HEMOLITH] [--seconds 60] [--kills 6] [--clients 12] [--ids 0.1] [--seed N]

Clients add customers with orders and lines, change them, move lines about, and delete customers with everything that hangs from them.
Others follow links, read slowly, or leave in the middle of a request. A manager makes and removes users, roles and databases. The log
goes to a pipe, as it does in a container.

First the server stays up, and everyone stops for a moment again and again. Each time, nothing is going on and there's about as much
data as before, so there should be about as many open files, threads, memory and disk space as before. Then come the kills.

What has to be true throughout:

  - Each client's rows are exactly what its answers said. A write that got no answer is sent again with its ID, and happens once.
  - An order's total is always the sum of its lines, in every answer, whoever changes them meanwhile.
  - A deleted customer's purchases and lines are gone. `changed` only counts the customer.
  - The server says nothing odd, and it doesn't end by itself.
"""

import argparse
import collections
import http.client
import json
import os
import random
import signal
import socket
import statistics
import sys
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
create index on Customer (region)
"""
PLACES = 40
GONE = (ConnectionError, http.client.HTTPException, Incomplete, TimeoutError, OSError)
# A quiet server may still have this much more than it had before. Anything that grows gets past it sooner or later.
SPARE = {"files": 0, "threads": 0, "memory MB": 4, "log files MB": 16, "data files MB": 16, "databases": 0}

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
        self.client = None

    def run(self):
        pause = self.all.pause
        with pause.lock:
            pause.working += 1
        try:
            while pause.step():
                try:
                    if self.client is None:
                        self.client = self.all.server.client()
                        self.back()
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
        self.hang_up()
        self.counts["cut off"] += 1
        if not self.all.is_killing:
            problem(f"{self.name}: no answer, and nobody stopped the server: {type(why).__name__} {why}\n         {self.all.machine.story()}")
        time.sleep(0.02)

    def hang_up(self):
        if self.client:
            self.client.close()
        self.client = None

    def back(self):
        pass


class Seller(Person):
    """Has customers of its own, that nobody else changes. So it knows every row."""

    MOST = 8

    def __init__(self, everyone, i, seed):
        super().__init__(everyone, f"seller {i}", seed)
        self.i, self.next = i, 0
        self.customers = {}  # number -> {purchase: {line: quantity}}
        self.pending = None  # the body of a write that got no answer, how many rows it changes, and the customers after it

    def number(self):
        self.next += 1
        return self.i * 10_000_000 + self.next

    def write(self, query, parameters, changed, after, has_id):
        body = {"database": "shop", "query": query, "parameters": parameters}
        if has_id:
            body["write_id"] = uuid7()
        self.pending = json.dumps(body), changed, after
        self.settle(self.random.random() < 0.1 and has_id)

    def settle(self, leaves=False):
        body, changed, after = self.pending
        if leaves:
            leave(self.all.server, self.client.login, body, self.random.choice((0, 0.001, 0.01)))
            self.counts["left, and sent it again"] += 1
        status, got = self.client.send(body)
        answer = json.loads(got)
        if status != 200:
            if answer["error"]["code"] in ("stopping", "too_busy"):
                raise ConnectionError(answer["error"]["code"])
            raise Refused(status, answer["error"])
        if answer["changed"] != changed:
            problem(f"{self.name}: it says it changed {answer['changed']} rows, and it's {changed}: {body[:300]}")
        self.customers, self.pending = after, None

    def back(self):
        if self.pending:
            self.settle()
            self.counts["settled after a kill"] += 1
        self.compare()

    def compare(self):
        rows = self.client.ask("select purchase.customer.number as c, purchase.number as p, number, quantity from Line where number >= $a and number < $b",
                               {"a": self.i * 10_000_000, "b": (self.i + 1) * 10_000_000})["rows"]
        want = sorted([c, p, n, q] for c, purchases in self.customers.items() for p, lines in purchases.items() for n, q in lines.items())
        if sorted(rows) != want:
            problem(f"{self.name}: it should have {len(want)} lines, and {len(rows)} are there. Only one of them has {[r for r in sorted(rows) if r not in want][:3]} or {[r for r in want if r not in rows][:3]}")
        self.counts["compared"] += 1

    def work(self):
        r = self.random
        kind = r.random()
        has_id = self.all.is_killing or r.random() < self.all.ids
        now = {c: {p: dict(lines) for p, lines in purchases.items()} for c, purchases in self.customers.items()}
        if kind < 0.1:
            return self.compare()
        if not now or len(now) < self.MOST and kind < 0.35:
            c = self.number()
            query, given, now[c] = ["insert into Customer set number = $c, region = $region, pad = $pad"], {"c": c, "region": r.choice(("north", "south")), "pad": "p" * r.choice((0, 30, 3000))}, {}
            for _ in range(r.randint(1, 4)):
                p = self.number()
                now[c][p] = {self.number(): r.randint(1, 9) for _ in range(r.randint(1, 5))}
                query.append(f"insert into Purchase set number = {p}, customer = one(Customer where number = $c), total = {sum(now[c][p].values())}")
                query += [f"insert into Line set number = {n}, quantity = {q}, pad = '{'l' * r.choice((0, 10, 600))}', purchase = one(Purchase where number = {p})" for n, q in now[c][p].items()]
            self.write("; ".join(query), given, len(query), now, has_id)
            self.counts["added"] += 1
            return
        c = r.choice(list(now))
        if kind < 0.55 or len(now) >= self.MOST:
            del now[c]
            self.write("delete from Customer where number = $c", {"c": c}, 1, now, has_id)
            self.counts["deleted"] += 1
            return
        p = r.choice(list(now[c]))
        n = r.choice(list(now[c][p])) if now[c][p] else None
        if n is None:
            return
        if kind < 0.65 and len(now[c]) > 1:
            other = r.choice([o for o in now[c] if o != p])
            q = now[c][other][n] = now[c][p].pop(n)
            self.write("update Line set purchase = one(Purchase where number = $to) where number = $n; update Purchase set total = total - $q where number = $from; update Purchase set total = total + $q where number = $to",
                       {"n": n, "from": p, "to": other, "q": q}, 3, now, has_id)
            self.counts["moved"] += 1
            return
        more = r.randint(1, 5)
        now[c][p][n] += more
        self.write("update Line set quantity = quantity + $more, pad = $pad where number = $n; update Purchase set total = total + $more where number = $p",
                   {"n": n, "p": p, "more": more, "pad": "c" * r.choice((0, 50, 2000))}, 2, now, has_id)
        self.counts["changed"] += 1


def leave(server, login, body, after):
    """Sends all of a request and goes, without waiting for the answer."""
    with socket.create_connection(("127.0.0.1", server.port), timeout=60) as s:
        s.sendall(f"POST /query HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: {login}\r\nContent-Length: {len(body.encode())}\r\n\r\n{body}".encode())
        time.sleep(after)


class Reader(Person):
    def work(self):
        r, ask = self.random, self.client.ask
        kind = r.random()
        if kind < 0.4:
            for number, total, there in ask("select number, total, sum(quantity from lines) as there from Purchase")["rows"]:
                if total != there:
                    problem(f"{self.name}: purchase {number} has a total of {total}, and its lines add up to {there}")
        elif kind < 0.6:
            # Line by line through two links, and straight from the purchases, in one request and so at one moment. A sum of no rows is 0.
            by_line = {region: n for region, n in ask("select purchase.customer.region, sum(quantity) as n from Line group by purchase.customer.region")["rows"]}
            if not by_line.keys() <= {"north", "south"}:
                problem(f"{self.name}: lines lead to these regions: {by_line}")
        else:
            start = r.randrange(PLACES)
            # Two roads leave each place. Three steps from anywhere, no road can come twice, so there are 2 * 2 * 2 ways.
            got = ask("select count(*) as n from paths(Road, 3) where start.number = $s and hops = 3", {"s": start})["rows"]
            if got != [[8]]:
                problem(f"{self.name}: from place {start} there are {got} ways of three steps, not 8")
        self.counts["read"] += 1


class Slow(Person):
    """Asks for a lot, reads it slowly, and goes before the end."""

    def work(self):
        r = self.random
        body = json.dumps({"database": "shop", "query": "select start.number, list(number from edges) as route from paths(Road, 10)", "time_limit_ms": 4000})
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
                until = time.monotonic() + r.choice((0.1, 1, 3))
                while time.monotonic() < until and s.recv(1000):
                    time.sleep(0.01)
            time.sleep(r.random() * 0.1)
        self.counts[("half a head", "half a body", "slow", "slow")[kind]] += 1


class Manager(Person):
    """Makes and removes users, roles and databases. Everything of its own has a name that starts with `t`."""

    def __init__(self, everyone, seed):
        super().__init__(everyone, "manager", seed)
        self.made = 0

    def back(self):
        for user in self.client.manage("list_users")["users"]:
            name = user["name"] if isinstance(user, dict) else user
            if name.startswith("t"):
                self.client.manage("remove_user", user=name)
        for role in self.client.manage("list_roles")["roles"]:
            name = role["name"] if isinstance(role, dict) else role
            if name.startswith("t"):
                self.client.manage("remove_role", role=name)
        for name in self.client.manage("list_databases")["databases"]:
            if name.startswith("t"):
                self.client.manage("remove_database", database=name)

    def work(self):
        self.made += 1
        manage, n = self.client.manage, self.made
        role, user, base = f"tr{n}", f"tu{n}", f"td{n}"
        manage("create_role", role=role)
        manage("grant", role=role, permissions=[{"allow": "read", "database": "shop", "all_tables": True}])
        password = manage("create_user", user=user)["password"]
        manage("give_role", user=user, role=role)
        self.all.server.passwords[user] = password
        theirs = self.all.server.client(user)
        try:
            theirs.ask("select count(*) as n from Customer")
            try:
                theirs.ask("delete from Customer")
                problem("a user who may only read deleted every customer")
            except Refused as e:
                if e.code == "stopping":
                    raise
        finally:
            theirs.close()
        if self.random.random() < 0.3:
            manage("create_database", database=base)
            self.client.ask("create table T (n int); insert into T set n = 1", database=base)
            manage("remove_database", database=base)
            self.counts["databases"] += 1
        manage("remove_user", user=user)
        manage("remove_role", role=role)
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
        if path.is_file():
            sizes["log" if path.name.startswith("log") else "data"] += path.stat().st_blocks * 512
    return {"files": sum(found.values()), "threads": number("Threads"), "memory MB": number("VmRSS") / 1024, "log files MB": sizes["log"] / 1e6, "data files MB": sizes["data"] / 1e6,
            "databases": len(list((server.data / "databases").iterdir()))}, found


def growing(looks):
    """What's still growing, after the first third. That's when even the least of the last looks is more than the most of those before."""
    if len(looks) < 6:
        return []
    rest = looks[len(looks) // 3:]
    before, after = rest[:len(rest) // 2], rest[len(rest) // 2:]
    return [f"{what}: {', '.join(f'{one[what]:.0f}' for one in looks)}" for what, spare in SPARE.items() if min(one[what] for one in after) > max(one[what] for one in before) + spare]


def quiet(server, people):
    """Waits until the server is done with everything that was under way. Nobody has a connection then."""
    for p in people:
        p.hang_up()
    until = time.monotonic() + 30
    while time.monotonic() < until:
        time.sleep(0.5)
        now, found = look(server)
        if not found["socket"] > 1 and now["databases"] <= 2:
            break
    return now, found


class Everyone:
    def __init__(self, server, given, seed):
        self.server, self.ids, self.pause, self.is_killing, self.machine = server, given.ids, Pause(), False, Machine(server)
        self.machine.start()
        self.sellers = [Seller(self, i + 1, seed) for i in range(given.clients)]
        self.people = [*self.sellers, *(Reader(self, f"reader {i}", seed) for i in range(3)), *(Slow(self, f"slow {i}", seed) for i in range(4)), Manager(self, seed)]
        self.threads = [threading.Thread(target=p.run) for p in self.people]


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
    rng = random.Random(seed)
    program = given.program or build()
    print(f"seed {seed}", flush=True)
    started = time.monotonic()
    if given.preload:
        os.environ["LD_PRELOAD"] = given.preload  # for the commands that make the folder and the database
    with Real(program, ("shop",), cache_mb=8, log_mb=given.log_mb) as server:
        server.pipe = True
        server.env = {"LD_PRELOAD": given.preload} if given.preload else {}
        server.start()
        c = server.client()
        c.ask(STRUCTURE)
        c.ask("; ".join(f"insert into Place set number = {i}" for i in range(PLACES)))
        c.ask("; ".join(f"insert into Road set number = {i * 2 + k}, origin = one(Place where number = {i}), destination = one(Place where number = {(i + 1 + k) % PLACES})" for i in range(PLACES) for k in (0, 1)))
        c.close()
        all_of_them = Everyone(server, given, seed)
        for t in all_of_them.threads:
            t.start()
        looks, last = [], None
        for i in range(given.rounds):
            time.sleep(given.seconds / given.rounds)
            if not server.alive() or len(problems) >= 20:
                break
            all_of_them.pause.stop_all()
            now, last = quiet(server, all_of_them.people)
            looks.append(now)
            print(f"  quiet {i + 1}: " + ", ".join(f"{k} {v:.0f}" for k, v in now.items()) + f", rows {sum(1 + len(p) + sum(map(len, p.values())) for s in all_of_them.sellers for p in s.customers.values())}", flush=True)
            all_of_them.pause.go_on()
        for text in growing(looks):
            problem(f"still growing: {text}. Open now: {dict(last.most_common(6))}")
        all_of_them.is_killing = True
        for _ in range(given.kills):
            time.sleep(0.3 + 2 * rng.random())
            if not server.alive():
                break
            if rng.random() < 0.25:
                if (code := server.stop()) != 0:
                    problem(f"SIGTERM ended it with {code}: {server.log()[-300:]}")
            else:
                server.stop(signal.SIGKILL)
            for line in server.odd_lines():
                problem(f"the server said: {line}")
            server.start()
        if not server.alive():
            problem(f"the server ended by itself, with {server.process.returncode}:\n{server.log()[-2000:]}")
        time.sleep(1)
        all_of_them.pause.finish()
        for t in all_of_them.threads:
            t.join(120)
            if t.is_alive():
                raise SystemExit("PROBLEM  someone is still waiting, two minutes after the end")
        if server.alive():
            c = server.client()
            for s in all_of_them.sellers:
                s.client = c
                s.back()
            there = sum(sum(map(len, p.values())) for s in all_of_them.sellers for p in s.customers.values())
            if (n := c.value("select count(*) as n from Line")) != there:
                problem(f"there are {n} lines, and every client's together are {there}")
            c.close()
            for line in server.odd_lines():
                problem(f"the server said: {line}")
            if server.stop() != 0:
                problem(f"it didn't stop cleanly: {server.log()[-300:]}")
        counts = sum((p.counts for p in all_of_them.people), collections.Counter())
        print("  " + ", ".join(f"{k}: {n}" for k, n in sorted(counts.items())))
        for what in ("added", "deleted", "changed", "moved", "read", "slow", "half a body", "users", "databases", "left, and sent it again") + (("cut off", "settled after a kill") if given.kills > 3 else ()):
            if not counts[what]:
                problem(f"'{what}' never happened, so this shows less than it says")
        if len(looks) < 6:
            problem("there were too few quiet moments to see anything grow")
    if problems:
        sys.exit(f"{len(problems)} problems")
    print(f"Nothing grew, and every row was right after {given.kills} endings. It took {time.monotonic() - started:.0f} s.")


if __name__ == "__main__":
    main()
