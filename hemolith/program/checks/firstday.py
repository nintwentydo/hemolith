#!/usr/bin/env python3
"""What someone meets on a bad first day with the server: the wrong permissions, a port that's taken, a clock that jumps.

    python3 hemolith/program/checks/firstday.py [--program HEMOLITH] [--only WORDS]

Each time the server has to say what's wrong in words that help, and name the file if it's about one. It never harms what's there: once
the trouble is gone, every row is there and the server works.

  nothing    There's no server in the folder yet, there's a file instead, or the folder can't be made.
  port       Another program has the port.
  denied     Each file and folder in turn can't be read, or can't be written.
  read_only  The whole disk can't be written to.
  twice      A second server, a command or a link on files that a server is using.
  copied     The files of a running server are copied and opened elsewhere. A copy opens as things were at one moment, or not at all.
  clock      The time of day jumps back and forth. clock.c does that to one server only.
  threads    Linux allows only a few threads.

It can't run as root, who may read and write everything. It takes about half a minute.
"""

import argparse
import collections
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from real import Real, Refused, build, uuid7

DAY = 86_400
HOURS = 3_600_000  # in milliseconds


class Bad(Exception):
    """The server did something it shouldn't have."""


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def ran(program, *words, before=(), timeout=30):
    """Runs a command that has to end by itself, and gives back its exit code and what it said."""
    p = subprocess.run([*map(str, before), program, *map(str, words)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
    return p.returncode, p.stdout.strip()


def names(text, want):
    """Whether these words are in it. A path has to be the whole path, and not a part of a longer one."""
    return re.search(r"(?<![\w/.-])" + re.escape(str(want)) + r"(?![\w/-]|\.\w)", text) if isinstance(want, Path) else want in text


def says(what, got, *wants):
    code, text = got
    need(code == 1, f"{what}: it ended with {code} and said: {text[-400:]}")
    for want in wants:
        need(names(text, want), f"{what}: it doesn't say '{want}'. It says: {text[-400:]}")
    need("panic" not in text and "trap" not in text and len(text.splitlines()) <= 3, f"{what}: {text[-600:]}")


def filled(program, databases=("shop", "other")):
    """A server with a row in each database, 1 in the first and 2 in the second, that has been stopped."""
    server = Real(program, databases, cache_mb=8)
    server.start()
    c = server.client()
    for n, name in enumerate(databases, 1):
        c.ask(f"create table T (n int unique); insert into T set n = {n}", database=name)
    c.close()
    need(server.stop() == 0, "it didn't stop cleanly")
    return server


def still_right(server, what, databases=("shop", "other")):
    server.start()
    c = server.client()
    for n, name in enumerate(databases, 1):
        need(c.ask("select n from T", database=name)["rows"] == [[n]], f"{what}: '{name}' doesn't have its row any more")
    c.close()
    need(server.stop() == 0, f"{what}: it didn't stop cleanly afterwards")
    code, listed = ran(server.program, "databases", server.data)
    need(code == 0 and sorted(listed.split()) == sorted(databases), f"{what}: these databases are there now: {listed}")


def nothing(program, base):
    says("no such folder", ran(program, "serve", base / "nope", "port=0"), "There's no server in", base / "nope", "hemolith setup")
    (base / "file").write_text("x")
    for verb in (("serve", base / "file", "port=0"), ("setup", base / "file", "ann"), ("databases", base / "file")):
        says(f"{verb[0]} on a file", ran(program, *verb), base / "file")
    need((base / "file").read_text() == "x", "it changed a file that isn't its own")
    (base / "shut").mkdir(mode=0o500)
    says("a folder in one that can't be written to", ran(program, "setup", base / "shut/data", "ann"), base / "shut/data", "Permission denied")
    (base / "empty").mkdir()
    says("an empty folder", ran(program, "serve", base / "empty", "port=0"), "There's no server in", "hemolith setup")
    need(not [p for p in (base / "empty").iterdir() if p.name != "lock"], "it made files in an empty folder that nobody set up")


def port(program, base):
    with filled(program) as server, socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        number = other.getsockname()[1]
        says("the port is taken", ran(program, "serve", server.data, f"port={number}", "cache_mb=8"), f"127.0.0.1:{number}", "in use")
        still_right(server, "the port was taken")


def denied(program, base):
    with filled(program) as server:
        everything = [server.data, *sorted(server.data.rglob("*"))]
        for path in everything:
            name = path.relative_to(server.data)
            if path.name.startswith("database."):
                continue  # the mark, that only has a name and nothing in it
            mode = path.stat().st_mode & 0o777
            # A folder with 0600 can be listed, and nothing in it can be opened.
            for less in ((0, 0o600) if path.is_dir() else (0, 0o400)):
                path.chmod(less)
                try:
                    what = f"{name} has the mode {less:o}"
                    if str(name).startswith("databases"):
                        # One database is in trouble, or all of them. The server runs, and says which file it is.
                        server.start()
                        c, number = server.client(), name.parts[1] if len(name.parts) > 1 else None
                        for k, database in enumerate(("shop", "other"), 1):
                            try:
                                got = c.ask("select n from T", database=database)["rows"]
                            except Refused as e:
                                got, said = e.code, e.error["message"]
                            is_shut = number in (None, str(k))
                            need(got == ("database_unavailable" if is_shut else [[k]]), f"{what}: a read of '{database}' gave {got}")
                            need(not is_shut or str(server.data) not in said, f"{what}: whoever uses the database is told where the server's folder is: {said}")
                        until = time.monotonic() + 5
                        while not any("Permission denied" in line and names(line, name) for line in server.log().splitlines()):
                            need(time.monotonic() < until, f"{what}: the log doesn't name it. It says: {server.log()[-500:]}")
                            time.sleep(0.02)
                        c.close()
                        need((code := server.stop()) == 0, f"{what}: it didn't stop cleanly, but with {code}. It says: {server.log()[-500:]}")
                    else:
                        says(what, ran(program, "serve", server.data, "port=0", "cache_mb=8"), "Permission denied", path)
                finally:
                    path.chmod(mode)
        still_right(server, "every file was denied once")


def read_only(program, base):
    with filled(program) as server:
        def shut(at):
            return ("unshare", "--map-root-user", "--mount", "sh", "-c", 'mount --bind "$0" "$0" && mount -o remount,ro,bind "$0" && exec "$@"', at)
        says("a disk that can't be written to", ran(program, "serve", server.data, "port=0", "cache_mb=8", before=shut(server.data)), "Read-only file system", server.data)
        says("setup on one", ran(program, "setup", base / "new", "ann", before=shut(base)), "Read-only file system", base / "new")
        still_right(server, "the disk was read-only")


def twice(program, base):
    with filled(program) as server:
        server.start()
        link = base / "link"
        link.symlink_to(server.data)
        for what, words in (("a second server", ("serve", server.data, "port=0")), ("one through a link", ("serve", link, "port=0")), ("a command", ("databases", server.data)),
                            ("making a database", ("create-database", server.data, "new")), ("setup", ("setup", server.data, "bob"))):
            says(what, ran(program, *words), "another server or command is using this folder")
        need(server.client().value("select n from T") == 1, "the first server lost its row")
        need(server.stop() == 0, "the first server didn't stop cleanly")
        # Another server's folder, with this one's database in it.
        two = base / "two"
        shutil.copytree(server.data, two, symlinks=True)
        shutil.rmtree(two / "databases/1")
        (two / "databases/1").symlink_to(server.data / "databases/1")
        server.start()
        with Real(program, there=(base, server.passwords), cache_mb=8) as second:
            second.data = two
            second.start()
            try:
                got = second.client().ask("select n from T")["rows"]
            except Refused as e:
                got = e.code
            need(got == "database_unavailable", f"two servers opened the same database, and the second one read {got}")
            need("this database is already open" in second.log(), f"the second server doesn't say why it can't open that database: {second.log()[-400:]}")
            need(second.client().value("select n from T", database="other") == 2, "the second server's own database doesn't work")
            need(second.stop() == 0, "the second server didn't stop cleanly")
        need(server.stop() == 0, "the first server didn't stop cleanly")
        still_right(server, "a second server was there")


def copied(program, base):
    """One client writes rows in order, so a copy is right if it has all of them up to some moment. The files are copied in any order,
    with pauses, as a slow copy would."""
    rng, went, over, done = random.Random(1), collections.Counter(), threading.Event(), [0]
    texts = {}
    with Real(program, cache_mb=8, log_mb=1) as server:
        server.start()
        c = server.client()
        c.ask("create table T (n int unique, words text); create table Last (n int); insert into Last set n = 0")
        trouble = []

        def write():
            try:
                me, pad = server.client(), random.Random(2)
                while not over.is_set():
                    n = done[0] + 1
                    more = f"; delete from T where n = {n - 200}" if n > 200 else ""
                    texts[n] = f"{n} " * pad.randrange(1, 2000)
                    me.ask(f"insert into T set n = {n}, words = $w; update Last set n = {n} where true{more}", {"w": texts[n]})
                    done[0] = n
            except Exception as e:
                trouble.append(e)
        writer = threading.Thread(target=write)
        writer.start()
        try:
            while done[0] < 300 and not trouble:
                time.sleep(0.01)
            for k in range(8):
                to = base / f"copy-{k}"
                files = [p for p in server.data.rglob("*") if p.is_file()]
                # The logs first, the logs last, or any order.
                files.sort(key=lambda p: (p.name.startswith("log") == bool(k % 3), str(p)))
                if k % 3 == 2:
                    rng.shuffle(files)
                first = done[0]
                for p in files:
                    q = to / "data" / p.relative_to(server.data)
                    q.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(p, q)
                    time.sleep(rng.choice((0, 0, 0.02, 0.1)))
                last = done[0] + 1
                with Real(program, there=(to, server.passwords), cache_mb=8, log_mb=1) as copy:
                    try:
                        copy.start()
                    except SystemExit as e:
                        need("Can't open" in str(e) and copy.process.poll() == 1, f"copy {k} didn't start: {e}")
                        went["didn't start"] += 1
                        continue
                    d, until, top = copy.client(), time.monotonic() + 30, None
                    while True:
                        try:
                            # Each answer has to be right, also if the next question is refused.
                            top = d.value("select n from Last")
                            need(first <= top <= last, f"copy {k} says that the last row is {top}, and it was copied between {first} and {last}")
                            rows = d.ask("select n, words from T order by n")["rows"]
                            break
                        except Refused as e:
                            need(e.code == "database_unavailable", f"copy {k}: {e.code} {e.error['message']}")
                            if "being opened" not in e.error["message"] and "going to try again" not in e.error["message"]:
                                rows = None
                                break
                            need(time.monotonic() < until, f"copy {k} was still being opened after 30 s: {copy.log()[-400:]}")
                            time.sleep(0.02)
                    need(copy.stop() == 0, f"copy {k} didn't stop cleanly: {copy.log()[-400:]}")
                    if rows is None:
                        need("Database 1 can't be opened" in copy.log(), f"copy {k} was refused, and the log doesn't say why: {copy.log()[-400:]}")
                        went["refused"] += 1
                        continue
                    need(rows == [[n, texts[n]] for n in range(max(1, top - 199), top + 1)],
                         f"copy {k} opened with a mix: the last row is {top}, there are {len(rows)} from {[n for n, _ in rows[:1]]} to {[n for n, _ in rows[-1:]]}, and it was copied between {first} and {last}")
                    went["opened"] += 1
        finally:
            over.set()
            writer.join()
        need(not trouble, f"the first server refused a write: {trouble}")
        c = server.client()  # The other one may have been quiet for so long that the server hung up.
        top = c.value("select n from Last")
        need(top == done[0], "the first server lost its last write")
        need(c.ask("select n, words from T order by n")["rows"] == [[n, texts[n]] for n in range(max(1, top - 199), top + 1)], "the first server's rows aren't what was written")
        need(server.stop() == 0, "the first server didn't stop cleanly")
    return ", ".join(f"{n} {what}" for what, n in went.items())


def clock(program, base):
    library = base / "libclock.so"
    subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-o", library, Path(__file__).with_name("clock.c"), "-ldl"], check=True)
    with Real(program, cache_mb=8) as server, open(base / "shift", "w+b", buffering=0) as shift:
        def jump(days):
            os.pwrite(shift.fileno(), struct.pack("q", int(days * DAY)), 0)
        jump(0)
        server.env = {"LD_PRELOAD": str(library), "CLOCK_SHIFT": str(base / "shift")}
        server.start()
        c = server.client()
        c.ask("create table T (n int unique, at timestamp default now())")
        there = []

        def write(id=None, n=None, want=("saved",)):
            """Sends a write, and looks at what became of it. The first answer can still be known after more than a day, or not any more. However
            wrong the clock is, a write that's still known gets its first answer again. Otherwise an app would send it with another ID."""
            n = n or len(there) + 1
            try:
                reply = c.ask("insert into T set n = $n", {"n": n}, **({"write_id": id} if id else {}))
                need(reply["changed"] == 1, f"it's {when}, and a write says that it changed {reply['changed']} rows")
                got = "saved"
            except Refused as e:
                got = e.code
            need(got in want, f"it's {when}, and a write got {got} rather than {' or '.join(want)}")
            if got == "saved" and n not in there:
                there.append(n)
            need(sorted(x for (x,) in c.ask("select n from T")["rows"]) == there, f"it's {when}, and the rows aren't {there}")
            return n
        when, first = "the right time", uuid7()
        n = write(first)
        fine, new, old = "saved", "write_id_too_new", "write_id_too_old"
        for days, when, mine, again in ((-0.125, "three hours early", (fine,), (fine,)), (-2, "two days early", (new,), (fine,)), (0, "right again", (fine,), (fine,)),
                                        (2, "two days late", (old,), (fine, old)), (0, "right again after that", (fine,), (fine, old))):
            jump(days)
            for restarted in (False, True):
                if restarted:
                    need(server.stop() == 0, f"it's {when}, and the server didn't stop cleanly")
                    server.start()
                    c = server.client()
                write()  # without an ID
                write(uuid7(), n=len(there) + 1, want=mine)
                write(first, n=n, want=again)
        c.close()
        need(server.stop() == 0, "it didn't stop cleanly")


def threads(program, base):
    with filled(program) as server:
        for most in (2, 5, 60):
            says(f"{most} threads allowed", ran(program, "serve", server.data, "port=0", "cache_mb=8", before=("unshare", "--map-root-user", "prlimit", f"--nproc={most}")), "threads", "Lower the number of connections")
        still_right(server, "there weren't enough threads")


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="the server, or it's built first")
    options.add_argument("--only", default="", help="only the ones with this in their name")
    given = options.parse_args()
    if os.geteuid() == 0:
        sys.exit("Root may read and write everything, so run this as someone else.")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    chosen = [w for w in (denied, clock, copied, twice, nothing, port, read_only, threads) if given.only in w.__name__]
    if not chosen:
        sys.exit(f"There's nothing with '{given.only}' in its name.")
    problems, began = 0, time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hemolith-firstday-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(4) as pool:
        base = Path(base).resolve()
        program = Path(given.program or build(into=base)).resolve()

        def one(what):
            mine = base / what.__name__
            mine.mkdir()
            return what(program, mine)
        for what, job in [(w, pool.submit(one, w)) for w in chosen]:
            try:
                more = job.result()
                print(f"{what.__name__}: fine{f', {more}' if more else ''}", flush=True)
            except (Exception, SystemExit) as e:  # A check that crashes mustn't look like one that passed.
                problems += 1
                print(f"PROBLEM  {what.__name__}: {e if isinstance(e, Bad) else f'{type(e).__name__} {e}'}", flush=True)
    print(f"It took {time.monotonic() - began:.0f} s.")
    if problems:
        sys.exit(f"{problems} problems")
    print("It said what was wrong each time, and nothing was harmed.")


if __name__ == "__main__":
    main()
