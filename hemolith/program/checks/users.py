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
"""

import argparse
import collections
import http.client
import random
import sys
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

    def change(self, client, rng, actions=("create_user",) * 5 + ("remove_user",) * 5 + ("replace_password",) * 3 + ("create_database", "remove_database"), name=None):
        action = rng.choice(actions)
        name = name or (f"u{rng.randrange(5)}" if "database" not in action else f"d{rng.randrange(2)}")
        password, fields = None, {"database" if "database" in action else "user": name}
        if action in ("create_user", "replace_password"):
            self.passwords += 1
            password = fields["password"] = f"a-long-enough-password-{self.passwords}"
        would = {s: after(s, action, name, password) for s in self.possible}
        done = {to for to in would.values() if not isinstance(to, str)}
        asked, began = f"{action} {name}", client.server.journal_size()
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
                if "database" in action:
                    self.counts[IN_DOUBT] += 1
                    # A list that sounds certain now is only found out later, by what turns out to be there.
                    if rng.random() < 0.7:
                        self.look(client)
            elif e.code in ("name_taken", "unknown_user", "unknown_database"):
                self.only([s for s, to in would.items() if to == e.code], f"{asked}: {e.code}")
            else:
                need(e.code == "not_saved", f"{asked}: {e}")
                self.counts["refused"] += 1
                self.note(f"{asked}: nothing changed")
        else:
            client.server.saved("users", began)
            self.counts["done"] += 1
            self.only(done, f"{asked}: done")

    def database(self):
        """The name of a database that's surely there."""
        return min(frozenset.intersection(*(s[1] for s in self.possible)), default=None)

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
        began = client.server.journal_size()
        try:
            client.ask("insert into T set n = 1")
            client.server.saved("databases/1", began)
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


ENDINGS = ("kill", "plug", "stop")
IN_DOUBT = "nobody knew about a database"


def a_day(server, known, rng, how):
    """A new start, a look at what's there, and changes with a disk that fails for a while. It ends with `how`."""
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
            leaves_doubt = where == "users" and rng.random() < 0.7
            if leaves_doubt and not known.database():
                known.change(client, rng, ("create_database",))
            odds = rng.choice([50, 90, 100, 100])
            server.fail_flush(f"{server.data}/{where}", lose=rng.random() < 0.5, always=odds)
            known.counts[f"{where} failed"] += 1
            known.note(f"— {odds} in 100 flushes in {where} fail")
            if leaves_doubt:
                # Only the first save on a broken disk leaves anyone in doubt. After that, everything's refused for a while. A new database
                # saves its number first, and nobody has to know about that one. So this removes one.
                known.change(client, rng, ("remove_database",), known.database())
        if i == mends:
            server.mend()
            known.note("— the disk works again")
        if i > breaks and rng.random() < 0.2:
            time.sleep(rng.random() * 0.7)
        known.change(client, rng) if rng.random() < 0.85 else known.look(client)
        known.write_in_shop(client, where == "databases" and i >= breaks)
    if how != "stop" and rng.random() < 0.5:
        # So that a disk that works again only by now makes no difference to what the server said before.
        server.mend()
    known.counts[how] += 1
    known.note(f"— the end: {how}")
    if how == "plug":
        server.pull_plug(rng)
    else:
        # The disk may still be failing. Then it can't close everything properly, and has to say so.
        wrong = server.stop_after_trouble(("users", "databases/1")) if how == "stop" else None if (code := server.stop(9)) == -9 else f"it ended with {code}"
        need(wrong is None, wrong)
    need("trap" not in server.log(), f"it trapped: {server.log()[-500:]}")
    server.mend()


def answers(program, seconds, at_once, seed):
    until, counts = time.monotonic() + seconds, collections.Counter()

    def one(number):
        rng, known, days, endings = random.Random(seed * 1000 + number), Known(), 0, []
        with Real(program, plug=True) as server:
            server.env["PLUG_SEED"] = str(seed * 1000 + number)
            server.start()
            server.client().ask("create table T (n int)")
            server.stop()
            try:
                # Every kind of ending comes up, and enough databases in doubt, however slow the computer is.
                while time.monotonic() < until or endings or days == 0 or (known.counts[IN_DOUBT] < 6 and time.monotonic() < until + 300):
                    endings = endings or rng.sample(ENDINGS, len(ENDINGS))
                    a_day(server, known, rng, endings.pop())
                    days += 1
            except (Bad, SystemExit, OSError, http.client.HTTPException) as e:
                gone = "" if server.alive() else f" The server ended with {server.process.returncode}."
                raise Bad(f"day {days} of server {number}: {e!r}{gone}\n  The story: {'; '.join(known.story[-30:])}\n  The log: {server.log()[-700:]}") from None
        known.counts["days"], known.counts["badly closed"] = days, server.badly_closed
        return known.counts

    with ThreadPoolExecutor(at_once) as pool:
        for job in [pool.submit(one, n) for n in range(at_once)]:
            counts += job.result()
    print(f"  {dict(counts)}")
    need(counts[IN_DOUBT] >= 6 * at_once, f"only {counts[IN_DOUBT]} times, {IN_DOUBT}")
    for what in ("nobody knew", "refused", "done", "kill", "plug", "stop", "rows in shop", "databases used", "users failed", "databases failed", "badly closed"):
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
                need("won't try it again" not in str(e), f"25 requests in a row were enough to give up on the disk: {e}")
                need(time.monotonic() - started < 90, f"the disk has worked for 90 s, and it's still {e}")
                time.sleep(0.1)
        print(f"  saved again {time.monotonic() - started:.1f} s after the disk worked")
        need(server.stop() == 0, "it didn't stop")


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--seconds", type=float, default=40)
    options.add_argument("--at-once", type=int, default=4)
    options.add_argument("--seed", type=int, default=random.randrange(1_000_000))
    options.add_argument("--only", default="")
    given = options.parse_args()
    program = Path(given.program or build()).resolve()
    checks = (answers, no_rush)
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
