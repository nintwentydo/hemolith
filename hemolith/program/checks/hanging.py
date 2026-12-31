#!/usr/bin/env python3
"""A disk stops answering under the real server, and whoever doesn't need that disk has to be able to go on.

    python3 hemolith/program/checks/hanging.py [--program HEMOLITH] [--only WORDS]

The disks are pretend, as in both.py. That one tries every kind of failure at every step, with a few clients. This one has crowds. Ten
servers run at the same time, each with a disk that hangs until this script says otherwise:

  crowds   Two databases are on that disk, and far more writes wait for it than can run at once. A third database is on a good disk. Its
           reads and writes all work meanwhile, and so does /manage.
  reads    A few writes wait for the disk. Reads of the same database still work, because what they need is in memory.
  back     The disk works again after a while, and the server never stops. Everyone who waited hears how it went, the answers match the
           rows, and the next writes work.
  users    The server's own users are on that disk. A crowd of changes to them waits, and every database goes on.
  making   The disk hangs just as a new database on it gets its name. Whoever asks for another one is told in time that it can't have its turn.
  closing  The disk starts to hang when nobody uses the database. The server has to write to it once more as it closes the database.
  reads_untested, closing_untested
           The same on a file system that Hemolith wasn't tested on. The last line has to say what to copy before the next start, because
           another disk could have failed meanwhile, and nobody would know.
  hurried_untested
           The same again, and a second signal comes while the server waits for the rest of a request. Then it doesn't clear the logs, and the
           disk only holds it up once it closes the databases.
  logs     Only the server's own log is on that disk. Nobody has to wait for it, and the end only waits for a moment.

Apart from `back`, each of them ends with SIGTERM while the disk still hangs. The server gives up on it after `stop_time_ms` and a little more, says in its
log what it was waiting for, and ends with an error. Nobody is told that a write was saved while its disk hangs, and nobody loses their
connection before SIGTERM. After a new start on a healthy disk, every row that was there before is still there once, and so is every write
that was answered as saved. Every other one is there once or not at all, until it's sent again.
A write that ran out of time isn't there, and its answer has to be sure of that.

It takes about 40 seconds. The last lines say how long the disk kept people waiting past their time limit.
"""

import argparse
import collections
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import both
from both import HANG, HANG_FLUSH, HANG_WRITE, Bad, Disks, need
from real import ANY_DISK, BTRFS, Incomplete, Real, Refused, build, uuid7

# What's on the disk that hangs.
ON_IT = {"crowds": ("data/databases/1", "data/databases/2"), "reads": ("data/databases/1",), "reads_untested": ("data/databases/1",), "back": ("data/databases/1",), "users": ("data/users",), "closing": ("data/databases/1",), "closing_untested": ("data/databases/1",),
         "hurried_untested": ("data/databases/1",), "making": tuple(f"data/databases/{n}" for n in range(4, 9)),
         "logs": ("logs",)}
CROWD = 90      # Writes that wait at once. More than the 86 that can run.
LIMIT = 1.0     # Their time limit, in seconds.
SLACK = 2.0     # Seconds past a time limit that an answer may come, because a busy machine can stand still for a moment.
STOP = 1.0      # `stop_time_ms`, in seconds.
GIVE_UP = 5.0   # How long the server waits after that. See ending.blood in hemolith/server.
CLOSE, CLOSE_EACH = 20.0, 1.0    # How long the databases get to close, and how much more for each. See program.blood.
LAST_LINES = 2.0                 # And the last lines of its log.
FAILED_TO_CLOSE = "Ended without closing every database"
FAILED_TO_WAIT = "Ended without waiting for "
# What the last line says then about the files. On a file system that wasn't tested, another disk can have failed without anyone knowing.
ALL_IS_SAVED = "Everything that was answered as saved is saved."
COPY_FIRST = "First copy the server's whole folder to another disk. Then restart the computer if you can"
# How a write that waits for the disk can be refused. All of these come before it's in the log, so it isn't there.
WHY = {"out_of_time", "too_busy", "management_busy", "stopping"}


class Write:
    """One write that adds a row, or a role, and what's known about it."""

    def __init__(self, n, action=None):
        self.n, self.id, self.action = n, uuid7(), action
        self.could, self.took, self.code, self.ended, self.trouble = {0, 1}, None, None, None, None
        self.is_settled, self.is_sure, self.late, self.client = False, False, 0, None

    def send(self, client, limit=LIMIT):
        self.client, started = client, time.monotonic()
        try:
            if self.action:
                client.manage(self.action, role=f"r{self.n}")
            else:
                answer = client.ask("insert into T set n = $n", {"n": self.n}, database=client.database, write_id=self.id, time_limit_ms=int(limit * 1000))
                need(answer["changed"] == 1, f"write {self.n} says that it changed {answer['changed']} rows")
            self.could, self.code = {1}, "saved"
        except Refused as e:
            self.code, self.is_settled, self.is_sure = e.code, bool(e.settled), not e.maybe_done
            if self.is_sure:
                self.could = {0}
        except (ConnectionError, Incomplete, http.client.IncompleteRead):
            self.code = "no answer"
        except Exception as e:  # Such as an answer that makes no sense. Whoever waits for this thread has to hear of it.
            self.code, self.trouble = "trouble", f"{type(e).__name__} {e}"
        self.ended = time.monotonic()
        self.took = self.ended - started
        self.late = self.took - limit
        return self

    def ran_out(self):
        """Whether it ran out of time. That's only checked before it changes anything, so its answer has to be sure."""
        return self.code == "out_of_time" and self.is_sure


def until(is_so, seconds=30):
    """Waits until something is so. False if that takes too long."""
    end = time.monotonic() + seconds
    while not is_so():
        if time.monotonic() > end:
            return False
        time.sleep(0.02)
    return True


class Hanging:
    """A server with one disk that can hang."""

    def __init__(self, base, program, library, name):
        self.name, self.folder, self.clients, self.server, self.disks = name, base / name, [], None, None
        (self.folder / "disks").mkdir(parents=True)
        both.SPLITS[name] = {"names": ("the disk that hangs", "nothing"), "paths": ((), ON_IT[name], ())}
        self.disks = Disks(self.folder / "control", name)
        env = {"LD_PRELOAD": str(library), "DISKS_ROOT": str(self.folder / "disks"), "DISKS_JOURNAL": str(self.folder / "journal"), "DISKS_CONTROL": str(self.folder / "control")}
        if name.endswith("_untested"):
            env["DISKS_KIND"] = BTRFS

        def command(*words):
            ran = subprocess.run([program, *map(str, words)], env={**os.environ, **env}, capture_output=True, text=True, timeout=120)
            need(ran.returncode == 0, f"{words}: {ran.stderr}")
            return ran.stdout.strip()
        data = self.folder / "disks/data"
        passwords = {"ann": command("setup", data, "ann", ANY_DISK)}
        self.names = ("one", "two", "three")
        for database in self.names:
            command("create-database", data, database, ANY_DISK)
        self.server = Real(program, there=(self.folder / "disks", passwords), cache_mb=8, log_mb=1, connections=230, stop_time_ms=int(STOP * 1000))
        self.server.env = env
        # This is where its log goes.
        self.server.folder = self.folder / "disks/logs" if name == "logs" else self.folder
        self.server.folder.mkdir(exist_ok=True)
        self.server.start()
        self.waiting, self.late, self.told = [], [], None
        for database in self.names:
            self.client(database).ask("create table T (n int unique); " + "; ".join(f"insert into T set n = {n}" for n in range(-50, 0)), database=database)
        self.roles = collections.Counter(self.roles_there())

    def client(self, database):
        c = self.server.client(timeout=60)
        c.database = database
        self.clients.append(c)
        return c

    def roles_there(self):
        return [role["name"] for role in self.client("one").manage("list_roles")["roles"]]

    def hang(self, what=HANG_FLUSH):
        self.disks.break_it(1, HANG, hangs=what)

    def need_hanging(self, threads):
        need(until(lambda: self.disks[1].hanging >= threads), f"{self.name}: {self.disks[1].hanging} threads wait for the disk, not {threads}, so this shows nothing")

    def crowd(self, database, clients, first=0, action=None):
        """Sends a write from each of these clients at once, or from this many new ones, and doesn't wait for them."""
        clients = clients if isinstance(clients, list) else [self.client(database) for _ in range(clients)]
        writes = [Write(first + i, action) for i in range(len(clients))]
        threads = [threading.Thread(target=w.send, args=(c,), daemon=True) for w, c in zip(writes, clients)]
        for t in threads:
            t.start()
        self.waiting.append((database, writes, threads))
        return writes

    def go_on(self, database, seconds, what=("read", "write"), first=1000, hanging=0):
        """Eight clients use a database that nothing is wrong with. Every one of their requests has to work, and in time. All the while,
        at least this many threads wait for the other disk."""
        # If they never do, it's said at the end. A server that lets one database have everything fails the requests below, and that says more.
        until(lambda: self.disks[1].hanging >= hanging)
        end, done, worst, writes = time.monotonic() + seconds, collections.Counter(), collections.Counter(), []

        def one(i):
            c, n = self.client(database), 0
            while n == 0 or time.monotonic() < end:
                for kind in what:
                    started = time.monotonic()
                    if kind == "read":
                        try:
                            rows = c.ask("select count(*) as n from T where n < 0", database=database, time_limit_ms=2000)["rows"]
                        except Refused as e:
                            raise Bad(f"{self.name}: a read of '{database}', which needs nothing from the disk that hangs, got {e.code}") from None
                        need(rows == [[50]], f"{self.name}: a read of '{database}' gave {rows}")
                    else:
                        w = Write(first + i * 10_000 + n).send(c, 2.0)
                        need(w.code == "saved", f"{self.name}: a write to '{database}', which needs nothing from the disk that hangs, got {w.trouble or w.code} after {w.took:.1f} s")
                        writes.append(w)
                    took = time.monotonic() - started
                    need(took < 2 + SLACK, f"{self.name}: a {kind} of '{database}' took {took:.1f} s")
                    done[kind] += 1
                    worst[kind] = max(worst[kind], took)
                n += 1
        with ThreadPoolExecutor(8) as pool:
            for job in [pool.submit(one, i) for i in range(8)]:
                job.result()
        need(self.disks[1].hanging >= hanging, f"{self.name}: {self.disks[1].hanging} threads wait for the other disk afterwards, not {hanging}, so this shows nothing")
        self.waiting.append((database, writes, []))
        return " and ".join(f"{done[kind]} {kind}s, the slowest {worst[kind] * 1000:.0f} ms" for kind in what)

    def still_waiting(self):
        return sum(t.is_alive() for _, _, threads in self.waiting for t in threads)

    def stop(self, wants, least, is_waiting=True, is_hurried=False):
        """SIGTERM while the disk hangs. With `is_waiting`, somebody waits for it already. `least` is how long the server has to give it.
        `is_hurried` sends another one while the server waits for its requests."""
        need(bool(self.disks[1].hanging) == is_waiting, f"{self.name}: {self.disks[1].hanging} threads wait for the disk, so stopping now shows something else")
        most = least + LAST_LINES + SLACK
        self.told = time.monotonic()
        self.server.process.send_signal(signal.SIGTERM)
        if is_hurried:
            # Linux makes one signal out of two that nobody has read yet.
            need(until(lambda: "Stopping" in self.server.log()), f"{self.name}: the server doesn't say that it's stopping")
            self.server.process.send_signal(signal.SIGTERM)
        try:
            code = self.server.process.wait(most + 10)
        except subprocess.TimeoutExpired:
            raise Bad(f"{self.name}: it still hadn't ended {most + 10:.0f} s after SIGTERM. Its log ends with: {self.server.log()[-600:]}") from None
        took, log = time.monotonic() - self.told, self.server.log()
        need(self.disks[1].hanging, f"{self.name}: nothing waited for the disk, so this shows nothing")
        need(code == 1, f"{self.name}: it ended with {code}, and it can't know whether all is well")
        need(least - 0.1 < took < most, f"{self.name}: it took {took:.1f} s to end after SIGTERM, and that should be {least:.0f} to {most:.0f} s")
        for want in wants:
            need(want in log, f"{self.name}: the log doesn't say '{want}'. It ends with: {log[-600:]}")
        # The last two of them are about the end.
        need(not wants or log.endswith("\n") and all(want in log.splitlines()[-1] for want in wants[-2:]), f"{self.name}: {wants[-2:]} aren't both in the last line. The log ends with: {log[-600:]!r}")
        need("panic" not in log and "trap" not in log, f"{self.name}: {log[-600:]}")
        for database, writes, threads in self.waiting:
            for t in threads:
                t.join(30)
                need(not t.is_alive(), f"{self.name}: the server has ended, and a client still waits")
            for w in writes if threads else ():
                what = f"{self.name}: write {w.n} to '{database}', which waits for the disk that hangs,"
                need(w.code and not w.trouble, f"{what} got {w.trouble or 'no end at all'}")
                need(w.code != "saved", f"{what} was answered as saved")
                need(w.code not in ("no answer", "stopping") or w.ended >= self.told, f"{what} got '{w.code}' before anyone stopped the server")
                need(not w.is_settled, f"{what} got '{w.code}' as its final answer, and it's saved when it's sent again")
                need(w.code == "no answer" or w.code in WHY and w.could == {0}, f"{what} got '{w.code}', and {'it may be' if 1 in w.could else 'it isn' + chr(39) + 't'} there")
        return took

    def look(self):
        """Starts again on a healthy disk, and compares what's there with every answer. Then sends everything again."""
        self.disks.mend()
        self.disks.forget()
        # So that the server has something to say before it listens. SIGTERM has to work all the same.
        (self.folder / "disks/data/databases/nobodys").mkdir()
        self.server.start()
        need("don't belong to any database on the server's list: nobodys" in self.server.log(), f"{self.name}: the server doesn't say that nobody knows a folder")
        for w in (w for _, writes, _ in self.waiting for w in writes):
            self.late.append(w.late)
        self.compare("after the start")
        for database, writes, _ in self.waiting:
            c = self.client(database)
            for w in writes:
                if not w.action:
                    before = w.code
                    w.send(c, 20)
                    need(w.code == "saved", f"{self.name}: write {w.n} to '{database}' got '{before}', and sent again on a healthy disk it got '{w.trouble or w.code}'")
        self.compare("after every write was sent again")
        need(self.server.alive(), f"{self.name}: it ended by itself on a healthy disk, with {self.server.process.returncode}")
        code = self.server.stop()
        need(code == 0, f"{self.name}: on a healthy disk it should have ended with 0, and it was {code}")

    def compare(self, when):
        """Every row of every database and every role, not only the ones that this script changed last."""
        for database in self.names:
            could = {n: {1} for n in range(-50, 0)} | {w.n: w.could for name, writes, _ in self.waiting if name == database for w in writes if not w.action}
            there = collections.Counter(n for (n,) in self.client(database).ask("select n from T", database=database)["rows"])
            wrong = {n: there[n] for n in could.keys() | there.keys() if there[n] not in could.get(n, {0})}
            need(not wrong, f"{self.name}, {when}: '{database}' has these rows this many times, and it shouldn't: {dict(list(wrong.items())[:5])}")
        could = {name: {n} for name, n in self.roles.items()} | {f"r{w.n}": w.could for _, writes, _ in self.waiting for w in writes if w.action}
        there = collections.Counter(self.roles_there())
        wrong = {name: there[name] for name in could.keys() | there.keys() if there[name] not in could.get(name, {0})}
        need(not wrong, f"{self.name}, {when}: these roles are there this many times, and they shouldn't be: {dict(list(wrong.items())[:5])}")

    def close(self):
        if self.disks:
            self.disks.mend()
        for c in self.clients:
            c.close()
        if self.server:
            self.server.__exit__()

    def is_idle(self):
        """Whether the server has left the disk alone for a second."""
        before = self.disks.all.step
        time.sleep(1)
        return self.disks.all.step == before


def fill(h):
    """Sends writes to two databases on the disk that hangs, until no more of them get a turn. Some run out of time before they get as far
    as the disk, most of all on a busy machine. Then their turns are free again, and a third database could get by on one of those."""
    writes, held = {name: h.crowd(name, CROWD) for name in ("one", "two")}, []
    for again in range(1, 11):
        time.sleep(LIMIT + 1)
        held.append(h.still_waiting())
        # A whole crowd can run out of time by chance. So two in a row have to change nothing.
        if held[-3:] == 3 * held[-1:]:
            return writes["one"] + writes["two"]
        for name, sent in writes.items():
            last = {id(w.client): w for w in sent}
            writes[name] = sent + h.crowd(name, [w.client for w in last.values() if w.code], first=again * 1000)
    raise Bad(f"{h.name}: after ten crowds, more writes still get a turn. After each, this many had one: {held}. So this shows nothing")


def crowds(h):
    h.hang()
    writes = fill(h)
    early = [w.n for w in writes if w.code == "saved"]
    need(not early, f"{h.name}: {len(early)} writes to a database on the disk that hangs were answered as saved, such as {early[:3]}")
    held = h.still_waiting()
    need(held > 40, f"only {held} writes wait for the disk, so nothing is crowded")
    went = h.go_on("three", 6, hanging=2)
    h.client("three").manage("create_role", role="meanwhile")
    h.roles["meanwhile"] = 1
    need(h.still_waiting() > 40, "the crowd went away while the third database was busy")
    got = collections.Counter(w.code or "no answer yet" for w in writes)
    took = h.stop(("Still waiting for ", "in database number 1", "in database number 2", FAILED_TO_WAIT, ALL_IS_SAVED), STOP + GIVE_UP)
    return f"{len(writes)} writes to two databases on a disk that hangs ({', '.join(f'{k}: {n}' for k, n in got.items())}). A third database had {went}. Ended {took:.1f} s after SIGTERM"


def reads(h, advice=ALL_IS_SAVED):
    h.go_on("one", 0.2, ("read",))  # so that it's in memory
    h.hang(HANG_FLUSH | HANG_WRITE)
    h.crowd("one", 10)
    time.sleep(LIMIT)
    went = h.go_on("one", 4, ("read",), hanging=1)
    took = h.stop(("Still waiting for ", "in database number 1", FAILED_TO_WAIT, advice), STOP + GIVE_UP)
    return f"10 writes wait for the disk, and the same database had {went}. Ended {took:.1f} s after SIGTERM"


def reads_untested(h):
    return reads(h, COPY_FIRST)


def back(h):
    h.hang()
    writes = h.crowd("one", CROWD)
    time.sleep(LIMIT + 1)
    held = h.still_waiting()
    need(held > 20, f"back: only {held} writes wait for the disk, so nothing is crowded")
    h.disks.mend()
    works = time.monotonic()
    for t in h.waiting[0][2]:
        t.join(max(works + SLACK - time.monotonic(), 0))
    need(not h.still_waiting(), f"back: the disk has worked for {SLACK:.0f} s, and {h.still_waiting()} of the writes that waited for it still have no answer")
    took = time.monotonic() - works
    for w in writes:
        need(w.code == "saved" or w.ran_out(), f"back: write {w.n} waited for the disk, and once that worked it got {w.trouble or w.code}")
    got = collections.Counter(w.code for w in writes)
    h.compare("once the disk was back")
    went = h.go_on("one", 1)
    code = h.server.stop()
    need(code == 0, f"back: on a disk that works again it should have ended with 0, and it was {code}")
    return f"{held} writes waited, and all of them had an answer {took * 1000:.0f} ms after the disk was back ({', '.join(f'{k}: {n}' for k, n in got.items())}). Then the same database had {went}"


def users(h):
    h.hang()
    # Most of them wait a second for their turn. The first database is used meanwhile, and the others once they've been refused.
    h.crowd("three", CROWD, action="create_role")
    went = ", ".join(f"'{d}' had {h.go_on(d, 1.5, first=k * 1_000_000, hanging=1)}" for k, d in enumerate(h.names, 1))
    took = h.stop(("Still waiting for ", "to /manage", FAILED_TO_WAIT, ALL_IS_SAVED), STOP + GIVE_UP)
    return f"{CROWD} changes to users need the disk that hangs. Meanwhile {went}. Ended {took:.1f} s after SIGTERM"


def making(h):
    def make(name):
        c, began = h.client("one"), time.monotonic()
        try:
            c.manage("create_database", database=name)
            code = "saved"
        except Refused as e:
            code = "it may have happened" if e.maybe_done else e.code
        except (ConnectionError, Incomplete, http.client.IncompleteRead):
            code = "no answer"
        return code, time.monotonic() - began
    with ThreadPoolExecutor(6) as pool:
        # One of them gets the name. The others leave the files that were made for them to whoever comes next.
        got, folder = [code for code, _ in pool.map(make, ["same"] * 5)], h.folder / "disks/data/databases"
        for n in range(5):
            # Numbers 4 to 8 are on the disk that's going to hang, so the next one mustn't be.
            if not (folder / "8").exists():
                make(f"more{n}")
        left = len(list(folder.iterdir())) - len(h.client("one").manage("list_databases")["databases"])
        need(got.count("saved") == 1 and left > 0 and (folder / "8").exists(), f"making: five for the same name got {got}, and {left} are left, so this shows nothing")
        h.hang()
        stuck = pool.submit(make, "stuck")
        need(until(lambda: h.disks[1].hanging or stuck.done()) and not stuck.done(), "making: nothing waited for the disk, so this shows nothing")
        waiting = pool.submit(make, "late")
        need(until(waiting.done, LIMIT + SLACK), "making: another new database is still waiting for one whose disk hangs")
        code, took = waiting.result()
        need(code == "management_busy", f"making: another new database got '{code}'")
        went = ", ".join(f"'{d}' had {h.go_on(d, 1, first=k * 1_000_000, hanging=1)}" for k, d in enumerate(h.names, 1))
        ended = h.stop(("Still waiting for ", "to /manage", FAILED_TO_WAIT, ALL_IS_SAVED), STOP + GIVE_UP)
        need(stuck.result(30)[0] != "saved", "making: a database was made on a disk that hangs")
    return f"a new database hung as it got its name, and another one was told so after {took:.1f} s. Meanwhile {went}. Ended {ended:.1f} s after SIGTERM"


def closing(h, advice=ALL_IS_SAVED, is_hurried=False):
    c = h.client("one")
    writes = [Write(i).send(c, 5) for i in range(50)]
    h.waiting.append(("one", writes, []))
    need(all(w.code == "saved" for w in writes), "a write on a healthy disk wasn't saved")
    # These can call for upkeep, and that has to be over.
    need(until(h.is_idle), "the server never leaves its disk alone")
    h.hang(HANG_FLUSH | HANG_WRITE)
    if is_hurried:
        # The server gives a client two seconds for this.
        half = socket.create_connection(("127.0.0.1", h.server.port), 30)
        half.sendall(b"POST /query HTTP/1.1\r\n")
        time.sleep(0.2)
    took = h.stop((FAILED_TO_CLOSE, advice), CLOSE + len(h.names) * CLOSE_EACH, is_waiting=False, is_hurried=is_hurried)
    if is_hurried:
        with half:
            got = half.recv(4096)
        need(b'"stopping"' in got, f"{h.name}: the server wasn't waiting for the rest of a request, so this shows nothing. That one got {got!r}")
    return f"nobody used the database when its disk began to hang. Ended {took:.1f} s after SIGTERM"


def closing_untested(h):
    return closing(h, COPY_FIRST)


def hurried_untested(h):
    return closing(h, COPY_FIRST, is_hurried=True)


def logs(h):
    h.hang(HANG_WRITE)
    h.client("one").ask("select 1 as n from T limit 1", database="one")
    went = ", ".join(f"'{d}' had {h.go_on(d, 1.5, first=k * 1_000_000, hanging=1)}" for k, d in enumerate(h.names, 1))
    took = h.stop((), LAST_LINES)
    return f"the server's log is on the disk that hangs. {went}. Ended {took:.1f} s after SIGTERM"


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="the server, or it's built first")
    options.add_argument("--only", default="", help="only the ones with this in their name")
    given = options.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    chosen = [w for w in (crowds, reads, reads_untested, back, users, making, closing, closing_untested, hurried_untested, logs) if given.only in w.__name__]
    if not chosen:
        sys.exit(f"nothing here has '{given.only}' in its name")
    problems, late, began, open_now = 0, [], time.monotonic(), []
    with tempfile.TemporaryDirectory(prefix="hemolith-hanging-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(10) as pool:
        base = Path(base).resolve()
        program = Path(given.program or build(into=base)).resolve()
        library = base / "libdisks.so"
        subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-o", library, Path(__file__).with_name("disks.c"), "-ldl"], check=True)

        def one(what):
            h = Hanging.__new__(Hanging)
            open_now.append(h)
            try:
                h.__init__(base, program, library, what.__name__)
                went = what(h)
                h.look()
                return went, h.late
            except (*both.GONE, Refused) as e:
                raise Bad(f"{what.__name__}: {type(e).__name__} {e}\n         The server's log ends with: {h.server.log()[-600:]}") from None
            finally:
                h.close()
        try:
            for what, job in [(w, pool.submit(one, w)) for w in chosen]:
                try:
                    went, more = job.result()
                    late += more
                    print(f"{what.__name__}: {went}", flush=True)
                except Bad as e:
                    problems += 1
                    print(f"PROBLEM  {e}", flush=True)
        except BaseException:
            # Without their servers, the others end soon.
            pool.shutdown(wait=False, cancel_futures=True)
            for h in open_now:
                h.close()
            raise
    if late and max(late) > SLACK:
        print(f"KNOWN    a write waits for a disk that hangs without end, whatever its time limit. The longest here was {max(late):.0f} s past it.")
    print(f"It took {time.monotonic() - began:.0f} s.")
    if problems:
        sys.exit(f"{problems} problems")
    print("Whoever didn't need the disk went on.")


if __name__ == "__main__":
    main()
