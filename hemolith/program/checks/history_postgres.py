"""Workload 1 against Postgres, to show that the check finds faults in a database that's known to have them.

At `read committed` and `repeatable read`, Postgres lets two transactions miss what the other did. The check has to find lost updates or
write skew there. At `serializable` it may find nothing at all.

A read of several lists is one select for each, inside one transaction. Every place comes from counting. A transaction that Postgres
gives up on because of others didn't happen. Postgres runs in a container with no network, and is reached through a socket in a folder.
"""

import json
import os
import random
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import traceback
from pathlib import Path

from history_lists import COUNTING, Lists
from history_order import TOO_LITTLE, WRONG

IMAGE = "postgres:18-alpine"
LEVELS = ("read committed", "repeatable read", "serializable")
STRUCTURE = """
create table list (k int primary key);
create table link (value int, origin int references list, destination int references list, gone_at int, came_at int, cost int);
create index on link (origin);
create index on link (destination);
create table name (name int unique, value int)
"""
# What the check has to find when transactions don't act as if they ran one at a time.
NEEDED = ("a lost update", "write skew")
CLASH, GIVEN_UP = "23505", ("40001", "40P01")
# Fewer than these say nothing about a level, whatever the check makes of them.
LEAST = {"units that overlapped an earlier one": 100, "units that happened": 300, "links added": 100}
PATIENCE = 60  # seconds, for setting up and for the last reads


class Refused(Exception):
    def __init__(self, fields):
        super().__init__(f"{fields.get('C')}: {fields.get('M')}")
        self.code = fields.get("C")


class Connection:
    """The few messages of Postgres's protocol that this needs: log in with no password, send a text, read the rows as text."""

    def __init__(self, path, database):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(60)
        self.socket.connect(str(path))
        self.file, self.changed = self.socket.makefile("rb"), 0  # how many rows were put in since this was last set to 0
        words = b"".join(w.encode() + b"\0" for w in ("user", "postgres", "database", database)) + b"\0"
        self.socket.sendall(struct.pack("!ii", 8 + len(words), 196608) + words)
        self.read()

    def read(self):
        """The rows of everything up to the point where Postgres is ready for more."""
        rows, refused = [], None
        while True:
            head = self.file.read(5)
            if len(head) < 5:
                raise refused or ConnectionError("Postgres went away")
            kind, length = head[:1], struct.unpack("!i", head[1:])[0]
            body = self.file.read(length - 4)
            if kind == b"R" and struct.unpack("!i", body[:4])[0]:
                raise ConnectionError("Postgres wants a password")
            if kind == b"E":
                refused = Refused({part[:1].decode(): part[1:].decode() for part in body.split(b"\0") if part})
            if kind == b"D":
                row, at = [], 2
                for _ in range(struct.unpack("!h", body[:2])[0]):
                    size = struct.unpack("!i", body[at:at + 4])[0]
                    row.append(None if size < 0 else body[at + 4:at + 4 + size].decode())
                    at += 4 + max(size, 0)
                rows.append(row)
            if kind == b"C" and body.startswith(b"INSERT"):
                self.changed += int(body.rstrip(b"\0").split()[-1])
            if kind == b"Z":
                if refused:
                    raise refused
                return rows

    def ask(self, text):
        words = text.encode() + b"\0"
        self.socket.sendall(b"Q" + struct.pack("!i", 4 + len(words)) + words)
        return self.read()

    def close(self):
        self.file.close()
        self.socket.close()


def side(k, end, place):
    return f"(select coalesce(json_agg(json_build_array(value, {place}, cost) order by {place}, value), '[]') from link where {end} = {k})"


def run(ask, wants):
    """Does what a client wants, one statement at a time, and gives the rows as Hemolith would."""
    if "make" in wants:
        ks = [wants["make"] * 10 + i for i in wants["members"]]
        ask("insert into list values " + ", ".join(f"({k})" for k in ks))
        return [[ks[0]]]
    if wants.get("claim"):
        ask("insert into name values ({}, {})".format(*wants["claim"]))
    for value, a, b, cost in wants.get("links", ()):
        ask(f"insert into link values ({value}, {a}, {b}, (select count(*) from link where origin = {a}) + 1, (select count(*) from link where destination = {b}) + 1, {cost})")

    def look(k):
        ((left, came),) = ask(f"select {side(k, 'origin', 'gone_at')}, {side(k, 'destination', 'came_at')}")
        return [k, 0, 0, json.loads(left), json.loads(came)]

    read = wants["read"]
    if "lists" in read:
        rows = [look(k) for k in read["lists"]]
        if read["names"]:
            names = ask(f"select name, value from name where name in ({', '.join(map(str, read['names']))}) order by name")
            rows = [[*row, [[int(x) for x in name] for name in names]] for row in rows]
        return rows
    if "group" in read:
        low = read["group"] * 10
        links = ask(f"select value, origin, destination, gone_at, came_at, cost from link where origin between {low} and {low + 9} order by value")
        links = [[int(x) for x in link] for link in links]
        return [[sum(link[5] for link in links), links, [look(int(k)) for (k,) in ask(f"select k from list where k between {low} and {low + 9} order by k")]]]
    if "every_name" in read:
        return [[int(x) for x in row] for row in ask("select name, value from name order by name")]
    return [[int(x) for x in row] for row in ask("select count(*), coalesce(sum(cost), 0) from link")]


class Someone(threading.Thread):
    def __init__(self, number, seed, path, database, level, lists, recorder, until):
        super().__init__(daemon=True)
        self.number, self.random, self.level, self.lists, self.recorder, self.until = number, random.Random(f"{seed}/{number}"), level, lists, recorder, until
        self.connection = Connection(path, database)

    def send(self, wants):
        """One transaction, and what came of it in the words that the check knows. Gives back the code if it was refused, or nothing."""
        line = {"what": "try", "unit": self.recorder.next_unit(), "client": self.number, "copy": 0, "wants": wants, "body": json.dumps(wants), "write_id": None, "server": 1,
                "sent": time.monotonic_ns()}
        try:
            self.connection.ask(f"begin isolation level {self.level}")
            self.connection.changed, code = 0, None
            rows = run(self.connection.ask, wants)
            self.connection.ask("commit")
            answer = {"rows": rows, "changed": self.connection.changed, "complete": True}
        except Refused as e:
            self.connection.ask("rollback")
            code = "unique_clash" if e.code == CLASH else "serialization_failure" if e.code in GIVEN_UP else f"postgres_{e}"
            answer = {"error": {"code": code, "settled": False, "maybe_done": False}}
        self.recorder.write(**line, answered=time.monotonic_ns(), answer=json.dumps(answer, separators=(",", ":")))
        return code

    def insist(self, wants, until):
        """Sends this until it works, and only again if Postgres gave up on it because of others. Gives back whether it worked."""
        while (code := self.send(wants)) == "serialization_failure" and time.monotonic() < until:
            pass
        if code not in (None, "serialization_failure"):
            raise RuntimeError(f"{wants} can't work: {code}")
        return code is None

    def run(self):
        try:
            while time.monotonic() < self.until:
                wants = self.lists.choose(self.random)
                if self.insist(wants, self.until) if "make" in wants else self.send(wants) is None:
                    self.lists.is_there(wants)
            self.recorder.write(what="client", did="finished", client=self.number, at=time.monotonic_ns())
        except BaseException:
            self.recorder.problem(f"client {self.number} crashed:\n{traceback.format_exc()}")
        finally:
            self.connection.close()


class Container:
    """Postgres in a container that goes away at the end, and after ten minutes even if this script is killed."""

    def __enter__(self):
        self.folder = Path(tempfile.mkdtemp(prefix="pg-", dir=os.environ.get("CHECK_FOLDER")))
        self.folder.chmod(0o777)  # Postgres runs as another user. The image makes its usual folder its own, so this can't be that one.
        self.name, self.path = f"hemolith-histories-{os.getpid()}", self.folder / ".s.PGSQL.5432"
        try:
            subprocess.run(["docker", "run", "-d", "--rm", "--network", "none", "--memory", "1g", "--name", self.name, "--tmpfs", "/var/lib/postgresql", "-v", f"{self.folder}:/sockets",
                            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "--entrypoint", "timeout", IMAGE, "600", "docker-entrypoint.sh", "postgres", "-c", "listen_addresses=", "-c", "unix_socket_directories=/var/run/postgresql,/sockets", "-c", "fsync=off"],
                           check=True, capture_output=True, text=True, timeout=120)
            until = time.monotonic() + 120
            # It starts once to set itself up, and that server goes away again.
            while "init process complete" not in self.log() or not self.is_up():
                if time.monotonic() > until:
                    raise RuntimeError(f"Postgres didn't start:\n{self.log()[-2000:]}")
                time.sleep(0.1)
        except BaseException:
            self.__exit__()
            raise
        return self

    def log(self):
        ran = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True, timeout=60)
        return ran.stdout + ran.stderr

    def is_up(self):
        try:
            Connection(self.path, "postgres").close()
            return True
        except (OSError, Refused):
            return False

    def __exit__(self, *_):
        subprocess.run(["docker", "rm", "-f", "-v", self.name], capture_output=True, timeout=120)
        shutil.rmtree(self.folder, ignore_errors=True)


def record(path, level, clients, seconds, seed, recorder):
    database = level.replace(" ", "_")
    c = Connection(path, "postgres")
    c.ask(f"create database {database}")
    c.close()
    c = Connection(path, database)
    c.ask(STRUCTURE)
    c.close()
    lists = Lists(COUNTING, walks=False)
    first = Someone(0, seed, path, database, level, lists, recorder, 0)
    for wants in lists.set_up():
        if not first.insist(wants, time.monotonic() + PATIENCE):
            raise RuntimeError(f"Setting up never worked: {wants}")
        lists.is_there(wants)
    threads = [Someone(n, seed, path, database, level, lists, recorder, time.monotonic() + seconds) for n in range(1, clients + 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(seconds + PATIENCE * 2)
        if t.is_alive():
            recorder.problem(f"client {t.number} is still waiting, long after the end.")
    for wants in lists.last_reads():
        if not first.insist(wants, time.monotonic() + PATIENCE):
            recorder.problem(f"The last look at {wants} got no whole answer.")
    first.connection.close()
    recorder.finish()


def is_enough(level, found):
    """Whether the check found what it has to at this level, and the run rests on enough. A weak level only breaks the order. Anything else
    that's wrong is about the run or about this file, and doesn't show that the check works."""
    if any(found.counts[what] < least for what, least in LEAST.items()):
        return False
    if level == "serializable":
        return not found.problems
    return any(kind.startswith(NEEDED) for _, kind, _ in found.problems) and not found.verdicts() & {TOO_LITTLE, WRONG}


def show(levels, clients, seconds, seed, folder, make_recorder, check, keep):
    """Runs each level, and gives back whether the check found what it has to and nothing else."""
    signal.signal(signal.SIGTERM, lambda *_: exit(1))  # so that the container goes too
    good = True
    with Container() as postgres:
        for level in levels:
            path = folder / f"history-postgres-{level.replace(' ', '-')}-{seed}-{os.getpid()}.jsonl"
            recorder = make_recorder(path, workload="lists", seed=seed, seconds=seconds, clients=clients, level=level, also=["serialization_failure"])
            try:
                record(postgres.path, level, clients, seconds, seed, recorder)
            finally:
                recorder.close()
            history, found = check(path)
            kinds = {}
            for verdict, kind, _ in found.problems:
                kinds[verdict, kind] = kinds.get((verdict, kind), 0) + 1
            c = found.counts
            print(f"{level}: {c['units']} transactions, {c['units that overlapped an earlier one']} overlapped, {c['refused with serialization_failure']} given up on, {c['links added']} links")
            for (verdict, kind), n in sorted(kinds.items()):
                print(f"  found {n}: {verdict}: {kind}")
            is_right = not recorder.problems and is_enough(level, found)
            if level == "serializable" or not is_right:
                found.show()
            print("  as it should be" if is_right else f"PROBLEM  at {level}, this isn't what the check has to find", flush=True)
            good &= is_right
            if is_right and not keep:
                path.unlink()
            else:
                print(f"  The history is in {path}")
    return good
