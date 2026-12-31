#!/usr/bin/env python3
"""Makes the disk under the users, the list of databases or the databases themselves fail, while someone changes them. Then the server
ends, and starts again.

    python3 hemolith/program/checks/users.py [--program HEMOLITH] [--seconds 40] [--at-once 4] [--seed N] [--only WORDS]

  answers     This keeps every state that the server's answers leave possible. "Done" and "there's no such user" both rule some out,
              and "nobody knows whether it was saved" adds one. After each ending, what's there has to be one of them: the names,
              and that the password it should have works. A disk that failed for a while must never leave a server that doesn't start,
              nor a database that's on the list and can't be used. While only the users' disk fails, another database goes on.
  no rush     A disk that fails for a moment is given time. Everyone who asks meanwhile is refused, and that must not use up the
              openings that a small database gets, because after those only a new start helps.
  given up    When a disk has failed too often, the server refuses to go on by itself. It has to say what to do, and that has to work.
"""

import argparse
import collections
import http.client
import os
import random
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from real import Client, Real, Refused, build

SAYING = threading.Lock()


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def after(state, action, name, password):
    """The state after this change, or the code that it should be refused with."""
    users, databases = dict(state[0]), set(state[1])
    if action == "create_user":
        if name in users:
            return "name_taken"
        users[name] = password
    elif action == "replace_password":
        if name not in users:
            return "unknown_user"
        users[name] = password
    elif action == "remove_user":
        if name not in users:
            return "unknown_user"
        del users[name]
    elif action == "create_database":
        if name in databases:
            return "name_taken"
        databases.add(name)
    elif action == "remove_database":
        if name not in databases:
            return "unknown_database"
        databases.discard(name)
    return frozenset(users.items()), frozenset(databases)


class Known:
    """What the answers so far leave possible."""

    def __init__(self):
        self.possible, self.story, self.counts, self.passwords = {(frozenset(), frozenset())}, [], collections.Counter(), 0
        self.rows, self.maybe_rows = 0, 0  # in `shop`, which nobody makes or removes

    def note(self, what):
        self.story.append(what)

    def only(self, states, what):
        self.note(what)
        need(states, f"{what}, and that can't be. Before it: {'; '.join(self.story[-14:-1])}")
        self.possible = set(states)

    def change(self, client, rng):
        action = rng.choice(["create_user"] * 5 + ["remove_user"] * 5 + ["replace_password"] * 3 + ["create_database", "remove_database"])
        name = f"u{rng.randrange(5)}" if "database" not in action else f"d{rng.randrange(2)}"
        password, fields = None, {"database" if "database" in action else "user": name}
        if action in ("create_user", "replace_password"):
            self.passwords += 1
            password = fields["password"] = f"a-long-enough-password-{self.passwords}"
        would = {s: after(s, action, name, password) for s in self.possible}
        done = {to for to in would.values() if not isinstance(to, str)}
        asked = f"{action} {name}"
        try:
            client.manage(action, **fields)
        except Refused as e:
            if e.code == "management_busy" and not e.maybe_done:
                self.counts["too busy"] += 1
                self.note(f"{asked}: too busy")
            elif e.maybe_done:
                self.counts["nobody knew"] += 1
                self.note(f"{asked}: nobody knows")
                self.possible |= done
            elif e.code in ("name_taken", "unknown_user", "unknown_database"):
                self.only([s for s, to in would.items() if to == e.code], f"{asked}: {e.code}")
            else:
                need(e.code == "not_saved", f"{asked}: {e}")
                self.counts["refused"] += 1
                self.note(f"{asked}: nothing changed")
        else:
            self.counts["done"] += 1
            self.only(done, f"{asked}: done")

    def look(self, client, surely=False):
        try:
            users = frozenset(u["name"] for u in client.manage("list_users")["users"]) - {"ann"}
            databases = frozenset(client.manage("list_databases")["databases"]) - {"shop"}
        except Refused as e:
            need(e.code in ("not_saved", "management_busy") and not e.maybe_done and not surely, f"listing: {e}")
            self.counts["refused"] += 1
            return
        self.only([s for s in self.possible if frozenset(n for n, _ in s[0]) == users and s[1] == databases], f"the lists: {sorted(users)} and {sorted(databases)}")

    def write_in_shop(self, client, may_fail):
        try:
            client.ask("insert into T set n = 1")
            self.rows += 1
            self.counts["rows in shop"] += 1
        except Refused as e:
            need(may_fail and e.code in ("database_unavailable", "database_stopped", "maybe_saved"), f"a write in a database whose disk works: {e}")
            self.maybe_rows += e.maybe_done

    def use_databases(self, client):
        """After a start on a disk that works, each database on the list can be used."""
        got = client.value("select count(*) as n from T")
        need(self.rows <= got <= self.rows + self.maybe_rows, f"shop has {got} rows. {self.rows} writes were done, and nobody knew about {self.maybe_rows}.")
        self.rows, self.maybe_rows = got, 0
        for name in sorted(set(client.manage("list_databases")["databases"]) - {"shop"}):
            table = f"T{time.monotonic_ns()}"
            client.ask(f"create table {table} (n int); insert into {table} set n = 7", database=name)
            need(client.value(f"select n from {table}", database=name) == 7, f"{name} doesn't keep a row")
            self.counts["databases used"] += 1

    def try_passwords(self, port):
        """Which of a user's possible passwords works says which state this is."""
        works = {}
        for name, password in {user for s in self.possible for user in s[0]}:
            status, _ = Client(port, name, password).send('{"database": "none", "query": "select 1"}')
            works[name, password] = status != 401
        self.only([s for s in self.possible if all(works[user] for user in s[0]) and not any(works[u] for u in works if u not in s[0])],
                  f"these logins work: {sorted(u for u in works if works[u])}")


def a_day(server, known, rng):
    """Changes, with a disk that fails for a while. Then an ending, a new start, and a look at what's there."""
    server.start()
    client = server.client()
    known.look(client, surely=True)
    known.try_passwords(server.port)
    known.use_databases(client)
    known.note("— a new start")
    length = rng.randrange(6, 26)
    breaks, mends = rng.randrange(1, length), rng.randrange(2, length + 12)
    # These say which files and folders the failing flushes are of. The second is where every database's folder is.
    where = rng.choice(["users"] * 3 + ["databases"] * 2)
    for i in range(length):
        if i == breaks:
            odds = rng.choice([50, 90, 100, 100])
            server.fail_flush(f"{server.data}/{where}", lose=rng.random() < 0.5, always=odds)
            known.counts[f"{where} failed"] += 1
            known.note(f"— {odds} in 100 flushes in {where} fail")
        if i == mends:
            server.mend()
            known.note("— the disk works again")
        if i > breaks and rng.random() < 0.2:
            time.sleep(rng.random() * 0.7)
        known.change(client, rng) if rng.random() < 0.85 else known.look(client)
        known.write_in_shop(client, where == "databases" and i >= breaks)
    how = rng.choice(["kill", "plug", "stop"])
    if how != "stop" and rng.random() < 0.5:
        # So that a disk that works again only by now makes no difference to what the server said before.
        server.mend()
    known.counts[how] += 1
    known.note(f"— the end: {how}")
    if how == "plug":
        server.pull_plug(rng)
    else:
        code = server.stop() if how == "stop" else server.stop(9)
        need(code == (0 if how == "stop" else -9), f"it ended with {code}: {server.log()[-500:]}")
    need("trap" not in server.log(), f"it trapped: {server.log()[-500:]}")
    server.mend()


def answers(program, seconds, at_once, seed):
    until, counts = time.monotonic() + seconds, collections.Counter()

    def one(number):
        rng, known, days = random.Random(seed * 1000 + number), Known(), 0
        with Real(program, plug=True) as server:
            server.env["PLUG_SEED"] = str(seed * 1000 + number)
            server.start()
            server.client().ask("create table T (n int)")
            server.stop()
            try:
                while time.monotonic() < until:
                    a_day(server, known, rng)
                    days += 1
            except (Bad, SystemExit, OSError, http.client.HTTPException) as e:
                gone = "" if server.alive() else f" The server ended with {server.process.returncode}."
                raise Bad(f"day {days} of server {number}: {e!r}{gone}\n  The story: {'; '.join(known.story[-30:])}\n  The log: {server.log()[-700:]}") from None
        known.counts["days"] = days
        return known.counts

    with ThreadPoolExecutor(at_once) as pool:
        for job in [pool.submit(one, n) for n in range(at_once)]:
            counts += job.result()
    print(f"  {dict(counts)}")
    for what in ("nobody knew", "refused", "done", "kill", "plug", "stop", "rows in shop", "databases used", "users failed", "databases failed"):
        need(counts[what] > 0, f"this never happened: {what}")


def no_rush(program, *_):
    with Real(program, (), plug=True) as server:
        server.start()
        c = server.client()
        server.fail_flush("/users/", always=100)
        for i in range(25):
            try:
                c.manage("create_user", user=f"u{i}", password="a-long-enough-password")
                raise Bad("a user was saved on a disk that doesn't work")
            except Refused:
                pass
        server.mend()
        started = time.monotonic()
        while True:
            try:
                c.manage("create_user", user="late", password="a-long-enough-password")
                break
            except Refused as e:
                need("kept failing" not in str(e), f"25 requests in a row were enough to give up on the disk: {e}")
                need(time.monotonic() - started < 90, f"the disk has worked for 90 s, and it's still {e}")
                time.sleep(0.1)
        print(f"  saved again {time.monotonic() - started:.1f} s after the disk worked")
        need(server.stop() == 0, "it didn't stop")


def until_refused(server, path, is_refused):
    """Starts the server on a flaky disk, over and over, until it won't use what's there any more."""
    server.fail_flush(path, always=80)
    for i in range(300):
        server.env["PLUG_SEED"] = str(i)
        server.begin()
        while server.alive() and "Listening" not in server.log():
            time.sleep(0.005)
        refused = is_refused()
        server.stop(9)
        if refused:
            print(f"  {path} was refused after {i} starts")
            server.mend()
            return
    raise Bad("it was never refused")


def given_up(program, *_):
    with Real(program, ("shop", "other"), plug=True) as server:
        server.start()
        c = server.client()
        c.manage("create_user", user="bob", password="a-long-enough-password")
        for name in ("shop", "other"):
            c.ask("create table T (n int); insert into T set n = 7", database=name)
        need(server.stop() == 0, "it didn't stop")

        # The small database. Without it there's no server.
        until_refused(server, "/users/", lambda: "machine_restarted=yes" in server.log())
        server.begin()
        need(server.process.wait(30) == 1, "it started, and nobody said that the computer was restarted")
        server.settings["machine_restarted"] = "yes"
        server.start()
        need([u["name"] for u in server.client().manage("list_users")["users"]] == ["ann", "bob"], "users are gone")
        del server.settings["machine_restarted"]
        need(server.stop() == 0, "it didn't stop")

        # One of the others. The rest has to go on.
        def others_work():
            need(server.find_port(), f"one bad database stopped the server: {server.log()}")
            need(server.client().ask("select n from T", database="other")["rows"] == [[7]], "the other database doesn't work")
            return "machine_restarted=yes" in server.log()

        until_refused(server, "/databases/1/", others_work)
        server.start()
        try:
            server.client().ask("select n from T", database="shop")
            raise Bad("a database whose disk failed too often was opened, and nobody said that the computer was restarted")
        except Refused as e:
            need(e.code == "database_unavailable" and "machine_restarted=yes" in str(e), f"it doesn't say what to do: {e}")
        need(server.stop() == 0, "it didn't stop")
        server.settings["machine_restarted"] = "yes"
        server.start()
        need(server.client().ask("select n from T", database="shop")["rows"] == [[7]], "a row is gone")
        del server.settings["machine_restarted"]
        need(server.stop() == 0, "it didn't stop")
        server.start()
        need(server.client().ask("select n from T", database="shop")["rows"] == [[7]], "it only worked once")


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--seconds", type=float, default=40)
    options.add_argument("--at-once", type=int, default=4)
    options.add_argument("--seed", type=int, default=random.randrange(1_000_000))
    options.add_argument("--only", default="")
    given = options.parse_args()
    program = Path(given.program or build()).resolve()
    checks = (answers, no_rush, given_up)
    if not any(given.only in check.__name__.replace("_", " ") for check in checks):
        sys.exit(f"nothing here is called {given.only}")
    print(f"seed {given.seed}", flush=True)
    problems = 0
    for check in checks:
        name = check.__name__.replace("_", " ")
        if given.only not in name:
            continue
        print(name, flush=True)
        started = time.monotonic()
        try:
            check(program, given.seconds, given.at_once, given.seed)
            print(f"  fine, in {time.monotonic() - started:.0f} s", flush=True)
        except (Bad, SystemExit) as e:
            problems += 1
            print(f"PROBLEM  {e}", flush=True)
        except Exception:
            problems += 1
            print(f"PROBLEM  {name} broke: {traceback.format_exc()}", flush=True)
    sys.exit(f"{problems} problems" if problems else 0)


if __name__ == "__main__":
    main()
