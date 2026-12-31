#!/usr/bin/env python3
"""A disk stops answering under the real server, and whoever doesn't need that disk has to be able to go on.

    python3 hemolith/program/checks/hanging.py [--program HEMOLITH] [--only WORDS]

The disks are pretend, as in both.py. That one tries every kind of failure at every step, with a few clients. This one has crowds. Four
servers run at the same time, each with a disk that hangs until this script says otherwise:

  crowds   Two databases are on that disk, and far more writes wait for it than can run at once. A third database is on a good disk. Its
           reads and writes all work meanwhile, and so does /manage.
  reads    A few writes wait for the disk. Reads of the same database still work, because what they need is in memory.
  users    The server's own users are on that disk. A crowd of changes to them waits, and every database goes on.
  closing  The disk starts to hang when nobody uses the database. The server has to write to it once more as it closes the database.

Each of them ends with SIGTERM while the disk still hangs. The server gives up on it after `stop_time_ms` and a little more, says in its
log what it was waiting for, and ends with an error. After a new start on a healthy disk, every write that was answered as saved is there
once, and every other one is there once or not at all, until it's sent again.

It takes about 40 seconds. The last lines say how long the disk kept people waiting past their time limit.
"""

import argparse
import collections
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import both
from both import HANG, HANG_FLUSH, HANG_WRITE, Bad, Disks, need
from real import Real, Refused, build, uuid7

# What's on the disk that hangs.
ON_IT = {"crowds": ("data/databases/1", "data/databases/2"), "reads": ("data/databases/1",), "users": ("data/users",), "closing": ("data/databases/1",)}
CROWD = 90      # Writes that wait at once. More than the 64 that can run.
LIMIT = 1.0     # Their time limit, in seconds.
SLACK = 2.0     # Seconds past a time limit that an answer may come, because a busy machine can stand still for a moment.
STOP = 1.0      # `stop_time_ms`, in seconds.
GIVE_UP = 5.0   # How long the server waits after that. See ending.blood in hemolith/server.
CLOSE, CLOSE_EACH = 20.0, 1.0    # How long the databases get to close, and how much more for each. See program.blood.
GONE = (*both.GONE, Refused)


class Write:
    """One write that adds a row, and what's known about it."""

    def __init__(self, n, action=None):
        self.n, self.id, self.action = n, uuid7(), action
        self.could, self.took, self.code = {0, 1}, None, None

    def send(self, client, limit=LIMIT):
        started = time.monotonic()
        try:
            if self.action:
                client.manage(self.action, role=f"r{self.n}")
            else:
                client.ask("insert into T set n = $n", {"n": self.n}, database=client.database, write_id=self.id, time_limit_ms=int(limit * 1000))
            self.could, self.code = {1}, "saved"
        except Refused as e:
            self.code = e.code
            if not e.maybe_done:
                self.could = {0}
        except both.GONE:
            self.code = "no answer"
        self.took = time.monotonic() - started
        return self


class Hanging:
    """A server with one disk that can hang."""

    def __init__(self, base, program, library, name):
        self.name, self.folder = name, base / name
        (self.folder / "disks").mkdir(parents=True)
        both.SPLITS[name] = {"names": ("the disk that hangs", "nothing"), "paths": ((), ON_IT[name], ())}
        self.disks = Disks(self.folder / "control", name)
        env = {"LD_PRELOAD": str(library), "DISKS_ROOT": str(self.folder / "disks"), "DISKS_JOURNAL": str(self.folder / "journal"), "DISKS_CONTROL": str(self.folder / "control")}

        def command(*words):
            ran = subprocess.run([program, *map(str, words)], env={**os.environ, **env}, capture_output=True, text=True, timeout=120)
            need(ran.returncode == 0, f"{words}: {ran.stderr}")
            return ran.stdout.strip()
        data = self.folder / "disks/data"
        passwords = {"ann": command("setup", data, "ann")}
        self.names = ("one", "two", "three")
        for database in self.names:
            command("create-database", data, database)
        self.server = Real(program, there=(self.folder / "disks", passwords), cache_mb=8, log_mb=1, connections=250, stop_time_ms=int(STOP * 1000))
        self.server.env = env
        self.server.folder = self.folder
        self.server.start()
        self.clients = []
        for database in self.names:
            self.client(database).ask("create table T (n int unique); " + "; ".join(f"insert into T set n = {n}" for n in range(-50, 0)), database=database)
        self.waiting = []
        self.late = []

    def client(self, database):
        c = self.server.client(timeout=60)
        c.database = database
        self.clients.append(c)
        return c

    def hang(self, what=HANG_FLUSH):
        self.disks.break_it(1, HANG, hangs=what)

    def crowd(self, database, count, first=0, action=None):
        """Sends this many writes at once, each from a client of its own, and doesn't wait for them."""
        writes = [Write(first + i, action) for i in range(count)]
        clients = [self.client(database) for _ in writes]
        threads = [threading.Thread(target=w.send, args=(c,), daemon=True) for w, c in zip(writes, clients)]
        for t in threads:
            t.start()
        self.waiting.append((database, writes, threads))
        return writes

    def go_on(self, database, seconds, what=("read", "write"), first=1000):
        """Eight clients use a database that nothing is wrong with. Every one of their requests has to work, and in time."""
        until, done, worst, writes = time.monotonic() + seconds, collections.Counter(), collections.Counter(), []

        def one(i):
            c, n = self.client(database), 0
            while time.monotonic() < until:
                for kind in what:
                    started = time.monotonic()
                    if kind == "read":
                        rows = c.ask("select count(*) as n from T where n < 0", database=database, time_limit_ms=2000)["rows"]
                        need(rows == [[50]], f"{self.name}: a read of '{database}' gave {rows}")
                    else:
                        w = Write(first + i * 10_000 + n)
                        n += 1
                        w.send(c, 2.0)
                        need(w.code == "saved", f"{self.name}: a write to '{database}', which is on a good disk, got {w.code} after {w.took:.1f} s")
                        writes.append(w)
                    took = time.monotonic() - started
                    need(took < 2 + SLACK, f"{self.name}: a {kind} of '{database}' took {took:.1f} s")
                    done[kind] += 1
                    worst[kind] = max(worst[kind], took)
        with ThreadPoolExecutor(8) as pool:
            for job in [pool.submit(one, i) for i in range(8)]:
                job.result()
        self.waiting.append((database, writes, []))
        return " and ".join(f"{done[kind]} {kind}s, the slowest {worst[kind] * 1000:.0f} ms" for kind in what)

    def still_waiting(self):
        return sum(t.is_alive() for _, _, threads in self.waiting for t in threads)

    def stop(self, wants, longest, is_waiting=True):
        """SIGTERM while the disk hangs. With `is_waiting`, somebody waits for it already."""
        need(bool(self.disks[1].hanging) == is_waiting, f"{self.name}: {self.disks[1].hanging} threads wait for the disk, so stopping now shows something else")
        started = time.monotonic()
        self.server.process.send_signal(signal.SIGTERM)
        try:
            code = self.server.process.wait(longest + 10)
        except subprocess.TimeoutExpired:
            raise Bad(f"{self.name}: it still hadn't ended {longest + 10:.0f} s after SIGTERM. Its log ends with: {self.server.log()[-600:]}") from None
        took, log = time.monotonic() - started, self.server.log()
        need(self.disks[1].hanging, f"{self.name}: nothing waited for the disk, so this shows nothing")
        need(took < longest + SLACK, f"{self.name}: it took {took:.1f} s to end after SIGTERM")
        need(code == 1, f"{self.name}: it ended with {code}, and it can't know whether all is well")
        for want in wants:
            need(want in log, f"{self.name}: the log doesn't say '{want}'. It ends with: {log[-600:]}")
        need("panic" not in log and "trap" not in log, f"{self.name}: {log[-600:]}")
        for *_, threads in self.waiting:
            for t in threads:
                t.join(30)
                need(not t.is_alive(), f"{self.name}: the server has ended, and a client still waits")
        return took

    def look(self):
        """Starts again on a healthy disk, and compares what's there with every answer. Then sends everything again."""
        self.disks.mend()
        self.disks.forget()
        self.server.start()
        for database, writes, _ in self.waiting:
            c = self.client(database)
            if writes and writes[0].action:
                there = collections.Counter(role["name"] for role in c.manage("list_roles")["roles"])
                count = lambda w: there[f"r{w.n}"]
            else:
                there = collections.Counter(n for (n,) in c.ask("select n from T where n >= 0", database=database)["rows"])
                count = lambda w: there[w.n]
            for w in writes:
                need(count(w) in w.could, f"{self.name}: write {w.n} to '{database}' got '{w.code}', and it's there {count(w)} times")
                if w.took is not None:
                    self.late.append(w.took - LIMIT)
            if writes and not writes[0].action:
                for w in writes:
                    first = w.code
                    w.send(c, 20)
                    need(w.code == "saved", f"{self.name}: write {w.n} to '{database}' got '{first}', and sent again on a healthy disk it got '{w.code}'")
                n = c.value("select count(*) as n from T where n >= 0", database=database)
                mine = {w.n for name, ws, _ in self.waiting if name == database for w in ws if not w.action}
                need(n == len(mine), f"{self.name}: '{database}' has {n} rows from {len(mine)} writes")
        need(self.server.stop() == 0, f"{self.name}: it didn't stop cleanly on a healthy disk")

    def close(self):
        for c in self.clients:
            c.close()
        self.server.__exit__()


def crowds(h):
    h.hang()
    first, second = h.crowd("one", CROWD), h.crowd("two", CROWD)
    time.sleep(LIMIT + 1)
    held = h.still_waiting()
    need(held > 40, f"only {held} writes wait for the disk, so nothing is crowded")
    went = h.go_on("three", 6)
    h.client("three").manage("create_role", role="meanwhile")
    need(h.still_waiting() > 40, "the crowd went away while the third database was busy")
    got = collections.Counter(w.code or "no answer yet" for w in first + second)
    took = h.stop(("Still waiting for ", "in database number 1", "in database number 2", "Ended without waiting for "), STOP + GIVE_UP)
    return f"{2 * CROWD} writes to two databases on a disk that hangs ({', '.join(f'{k}: {n}' for k, n in got.items())}). A third database had {went}. Ended {took:.1f} s after SIGTERM"


def reads(h):
    h.go_on("one", 0.2, ("read",))  # so that it's in memory
    h.hang(HANG_FLUSH | HANG_WRITE)
    h.crowd("one", 10)
    time.sleep(LIMIT)
    need(h.still_waiting() > 0, "no write waits for the disk")
    went = h.go_on("one", 4, ("read",))
    took = h.stop(("Still waiting for ", "in database number 1", "Ended without waiting for "), STOP + GIVE_UP)
    return f"10 writes wait for the disk, and the same database had {went}. Ended {took:.1f} s after SIGTERM"


def users(h):
    h.hang()
    h.crowd("three", CROWD, action="create_role")
    time.sleep(LIMIT + 1)
    held = h.still_waiting()
    need(held > 0, "no change to the users waits for the disk")
    went = " and ".join(h.go_on(d, 2, first=k * 1_000_000) for k, d in enumerate(("one", "three"), 1))
    took = h.stop(("Still waiting for ", "Ended without waiting for "), STOP + GIVE_UP)
    return f"{held} changes to users wait for the disk, and two databases had {went}. Ended {took:.1f} s after SIGTERM"


def closing(h):
    c = h.client("one")
    writes = [Write(i).send(c, 5) for i in range(50)]
    h.waiting.append(("one", writes, []))
    # Any upkeep that these called for is over by then.
    time.sleep(1)
    h.hang(HANG_FLUSH | HANG_WRITE)
    longest = CLOSE + len(h.names) * CLOSE_EACH
    took = h.stop(("Ended without closing every database",), longest, is_waiting=False)
    return f"nobody used the database when its disk began to hang. Ended {took:.1f} s after SIGTERM"


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="the server, or it's built first")
    options.add_argument("--only", default="", help="only the ones with this in their name")
    given = options.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    problems, late, began = 0, [], time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hemolith-hanging-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(4) as pool:
        base = Path(base).resolve()
        program = Path(given.program or build(into=base)).resolve()
        library = base / "libdisks.so"
        subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-o", library, Path(__file__).with_name("disks.c"), "-ldl"], check=True)

        def one(what):
            h = Hanging(base, program, library, what.__name__)
            try:
                went = what(h)
                h.look()
                return went, h.late
            except GONE as e:
                raise Bad(f"{what.__name__}: {type(e).__name__} {e}\n         The server's log ends with: {h.server.log()[-600:]}") from None
            finally:
                h.disks.mend()
                h.close()
        for what, job in [(w, pool.submit(one, w)) for w in (crowds, reads, users, closing) if given.only in w.__name__]:
            try:
                went, more = job.result()
                late += more
                print(f"{what.__name__}: {went}", flush=True)
            except Bad as e:
                problems += 1
                print(f"PROBLEM  {e}", flush=True)
    if late and max(late) > SLACK:
        print(f"KNOWN    a write waits for a disk that hangs without end, whatever its time limit. The longest here was {max(late):.0f} s past it.")
    print(f"It took {time.monotonic() - began:.0f} s.")
    if problems:
        sys.exit(f"{problems} problems")
    print("Whoever didn't need the disk went on.")


if __name__ == "__main__":
    main()
