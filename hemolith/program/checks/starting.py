#!/usr/bin/env python3
"""The server starts while a disk doesn't answer, with many databases, and after each way that it can have ended.

    python3 hemolith/program/checks/starting.py [--program HEMOLITH] [--only WORDS] [--against OLDER]

The pretend disks are the ones of both.py and hanging.py.

  stuck     Two of three databases are on a disk that hangs from the first moment. The server listens after five seconds, and the third
            database works. Requests to the other two hear that they're being opened, and never that they don't exist. One is removed and
            made again meanwhile. Once the disk answers, the other one has every row, and the new one has only its own.
  stopping  One is on such a disk, and SIGTERM comes once the server listens. It ends with an error, and nothing is lost.
  early     The same, and SIGTERM comes before it listens.
  twenty    Twenty databases on good disks, each with a full log to play back. It shows how long the start took and how much memory. With
            --against it does the same with an older server, takes turns with it, and fails if this one is slower or takes more than half
            as much memory again. Four logs are played back at once, so it does take a little more.
            It also starts where Linux allows only as many open files as the server says it needs.
  cleared   A server that's told to stop clears its logs, so the next start has much less to do than after a kill. Then the power goes at
            any moment while it clears them, again and again, and every row has to be there each time.
  hurry     Its disk is slow. A second SIGTERM means that nobody wants to wait for the logs, so it ends sooner. Every row is there too.
"""

import argparse
import http.client
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import both
import hanging
from both import HANG_FLUSH, HANG_OPEN, HANG_WRITE, Bad, need
from hanging import CLOSE, CLOSE_EACH, SLACK, Hanging
from real import Real, Refused, build

OPEN = 5.0            # How long the server waits for its databases. See program.blood.
ALL = HANG_FLUSH | HANG_WRITE | HANG_OPEN
MANY, ROWS, TIMES = 20, 400, 7
hanging.ON_IT.update(stuck=("data/databases/1", "data/databases/2"), stopping=("data/databases/1",), early=("data/databases/1",))


def health(server):
    c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        c.request("GET", "/health")
        got = c.getresponse()
        return got.status, got.read()
    finally:
        c.close()


def refused(what, code, words, do):
    try:
        got = do()
    except Refused as e:
        need(e.code == code and words in e.error["message"] and not e.maybe_done, f"{what}: it got {e.code}, '{e.error['message']}'")
        return
    raise Bad(f"{what}: it worked and gave {got}")


def start_on_hanging_disk(h, databases):
    """Every one of these has its own keeper waiting for the disk. The folder isn't looked at by anyone else until the disk is back."""
    need(h.server.stop() == 0, "it didn't stop cleanly on a healthy disk")
    h.hang(ALL)
    began = time.monotonic()
    h.server.start()
    took = time.monotonic() - began
    h.need_hanging(databases)
    need(OPEN - 0.1 < took < OPEN + SLACK, f"it took {took:.1f} s until the server listened, and it should give the disk {OPEN:.0f} s")
    return took


def stuck(h):
    took = start_on_hanging_disk(h, 2)
    touched = h.disks[1].hits
    need(health(h.server) == (200, b'{"status":"partly_up"}'), f"/health said {health(h.server)} while two databases can't be used")
    one, two = h.client("one"), h.client("two")
    for name, c in (("one", one), ("two", two)):
        refused(f"a read of '{name}'", "database_unavailable", "is being opened", lambda: c.ask("select n from T", database=name))
        refused(f"a write to '{name}'", "database_unavailable", "is being opened", lambda: c.ask("insert into T set n = 1", database=name))
        refused(f"making '{name}' again", "name_taken", "", lambda: c.manage("create_database", database=name))
    refused("a read of one that was never there", "unknown_database", "", lambda: one.ask("select n from T", database="four"))
    data = h.folder / "disks/data/databases"
    before = {f: (f.stat().st_size, f.stat().st_mtime_ns) for f in (data / "1").iterdir()}
    went = h.go_on("three", 2)
    two.manage("remove_database", database="two")
    refused("a read of 'two' after it was removed", "unknown_database", "", lambda: two.ask("select n from T", database="two"))
    two.manage("create_database", database="two")
    two.ask("create table T (n int unique); insert into T set n = 7; insert into T set n = 8", database="two")
    need(h.disks[1].hits == touched, "someone else went to the folders of 'one' or 'two' while they were being opened")
    need((data / "2").exists(), "the files of the old 'two' went while the server was still opening them")
    need({f: (f.stat().st_size, f.stat().st_mtime_ns) for f in (data / "1").iterdir()} == before, "someone wrote to the files of 'one'")
    until = time.monotonic() + 5
    while not all(f"Database {n} is still being opened" in h.server.log() for n in (1,)):
        need(time.monotonic() < until, f"the log doesn't say that a database is still being opened: {h.server.log()[-600:]}")
        time.sleep(0.05)
    h.disks.mend()
    mended = time.monotonic()
    while health(h.server) != (200, b'{"status":"up"}') or (data / "2").exists():
        need(time.monotonic() < mended + 20, f"20 s after the disk is back, /health says {health(h.server)}, and the old 'two' has files: {(data / '2').exists()}")
        time.sleep(0.02)
    for again in (False, True):
        if again:
            need(h.server.stop() == 0, "it didn't stop cleanly once the disk was back")
            h.server.start()
            one, two = h.client("one"), h.client("two")
        need(one.value("select count(*) as n from T", database="one") == 50, "rows of 'one' are missing")
        need(two.ask("select n from T order by n", database="two")["rows"] == [[7], [8]], "the new 'two' doesn't have just its own rows")
    return f"the server listened after {took:.1f} s, and the third database had {went}"


def early(h):
    """SIGTERM while it still waits for its databases."""
    need(h.server.stop() == 0, "it didn't stop cleanly on a healthy disk")
    h.hang(ALL)
    h.server.begin()
    h.need_hanging(1)
    need(not h.server.find_port(), "it listened already, so this shows nothing")
    ended = h.stop(("Told to stop before it listened.", "Ended without closing every database"), CLOSE + len(h.names) * CLOSE_EACH)
    return f"it was told to stop before it listened, and ended {ended:.1f} s after that"


def stopping(h):
    took = start_on_hanging_disk(h, 1)
    ended = h.stop(("Ended without closing every database",), CLOSE + len(h.names) * CLOSE_EACH)
    return f"it listened after {took:.1f} s, and ended {ended:.1f} s after SIGTERM"


def many(base, program):
    """A folder with twenty databases that each have a full log, as the server leaves them when it's killed."""
    server = Real(program, [f"d{i}" for i in range(MANY)], cache_mb=8, log_mb=4)
    with server:
        server.start()

        def fill(i):
            c = server.client(timeout=60)
            c.ask("create table T (n int unique, words text)", database=f"d{i}")
            for at in range(0, ROWS, 20):
                c.ask("; ".join(f"insert into T set n = {n}, words = '{'w' * 4000}'" for n in range(at, at + 20)), database=f"d{i}")
            c.close()
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(fill, range(MANY)))
        server.process.kill()
        server.process.wait()
        shutil.copytree(server.folder, base / "many")
        return dict(server.passwords)


def one_start(base, program, passwords, n):
    """How long until it listens, how long until every database can be used, and the most memory it had by then."""
    folder = base / f"start-{n}"
    shutil.copytree(base / "many", folder)
    server = Real(program, there=(folder, passwords), cache_mb=8, log_mb=4)
    try:
        began = time.monotonic()
        server.start()
        listened = time.monotonic() - began
        c = server.client(timeout=60)
        while health(server) != (200, b'{"status":"up"}'):
            need(time.monotonic() < began + 60, f"a minute after the start, some database still can't be used: {server.log()[-600:]}")
            time.sleep(0.002)
        took = time.monotonic() - began
        most = int(re.search(r"VmHWM:\s+(\d+)", Path(f"/proc/{server.process.pid}/status").read_text())[1]) / 1024
        for i in range(MANY):
            got = c.value("select count(*) as n from T", database=f"d{i}")
            need(got == ROWS, f"database d{i} has {got} rows, and {ROWS} were saved")
        c.close()
        need(server.stop() == 0, "it didn't stop cleanly")
        return listened, took, most
    finally:
        server.__exit__()
        shutil.rmtree(folder, ignore_errors=True)


def twenty(base, program, against):
    passwords = many(base, program)
    programs = [("this one", program)] + ([("the older one", Path(against).resolve())] if against else [])
    found = {name: [] for name, _ in programs}
    for n in range(TIMES):
        for name, which in programs if n % 2 else reversed(programs):
            found[name].append(one_start(base, which, passwords, f"{n}-{name[:4].strip()}"))
    # Each connection needs 2 files, and the server keeps room for 144, 4 for each database and 48 more databases. That has to be enough.
    few = base / "few-files"
    few.write_text(f"#!/bin/sh\nexec prlimit --nofile={2 * 200 + 144 + 4 * (MANY + 48) + 40} {program} \"$@\"\n")
    few.chmod(0o755)
    one_start(base, few, passwords, "few")
    middle = {name: tuple(statistics.median(x) for x in zip(*all_of)) for name, all_of in found.items()}
    said = ", ".join(f"{name} listened after {listened * 1000:.0f} ms, had everything open after {took * 1000:.0f} ms, and took {most:.0f} MB" for name, (listened, took, most) in middle.items())
    if against:
        (_, took, most), (_, took_before, most_before) = middle["this one"], middle["the older one"]
        need(took <= took_before * 1.05 + 0.005, f"it starts later than before: {said}")
        need(most <= most_before * 1.5, f"it takes far more memory than before: {said}")
    return said


def add(server, databases, first, count):
    """Adds this many small rows to each database, all at the same time."""
    def one(name):
        c = server.client(timeout=60)
        for at in range(first, first + count, 1000):
            c.ask("; ".join(f"insert into T set n = {n}" for n in range(at, min(at + 1000, first + count))), database=name)
        c.close()
    with ThreadPoolExecutor(len(databases)) as pool:
        list(pool.map(one, databases))


def need_rows(server, databases, count, when):
    c = server.client(timeout=60)
    for name in databases:
        got = c.ask("select count(*) as n, sum(n) as total from T", database=name)["rows"]
        need(got == [[count, count * (count - 1) // 2]], f"{when}, '{name}' has {got} as the number of its rows and their sum, and {count} were saved")
    c.close()


def work_to_open(server):
    """Starts it, and gives the processor time that it needed until every database could be used. A busy machine doesn't change that much."""
    server.start()
    until = time.monotonic() + 60
    while health(server) != (200, b'{"status":"up"}'):
        need(time.monotonic() < until, f"a minute after the start, some database still can't be used: {server.log()[-600:]}")
        time.sleep(0.002)
    fields = Path(f"/proc/{server.process.pid}/stat").read_text().rpartition(")")[2].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def with_table(program, databases, **more):
    server = Real(program, databases, cache_mb=32, log_mb=256, **more)
    server.start()
    c = server.client()
    for name in databases:
        c.ask("create table T (n int unique)", database=name)
    c.close()
    return server


def cleared(program, rng):
    databases, rows, cut = ("one", "two", "three", "four"), 20_000, 0
    with with_table(program, databases, plug=True) as server:
        add(server, databases, 0, rows)
        server.pull_plug(rng)
        after_kill = work_to_open(server)
        need_rows(server, databases, rows, "after a power cut")
        add(server, databases, rows, rows)
        began = time.monotonic()
        need(server.stop() == 0, "it didn't stop cleanly")
        took = time.monotonic() - began
        after_stop = work_to_open(server)
        need_rows(server, databases, 2 * rows, "after a clean stop")
        need(after_stop < after_kill / 2, f"a start after a clean stop took {after_stop:.2f} s of processor time, and after a power cut {after_kill:.2f} s")
        there = 2 * rows
        for _ in range(10):
            add(server, databases, there, 5000)
            there += 5000
            server.process.send_signal(signal.SIGTERM)
            time.sleep(rng.uniform(0, took))
            server.pull_plug(rng)
            cut += server.process.returncode == -signal.SIGKILL
            server.start()
            need_rows(server, databases, there, "after a power cut while it was stopping")
        need(cut >= 3, f"the power only went {cut} times before it had ended, so this shows too little")
        need(server.stop() == 0, "it didn't stop cleanly at the end")
    return f"with {rows} new rows in each of {len(databases)} databases, the next start took {after_stop:.2f} s of processor time after a clean stop, and {after_kill:.2f} s after a power cut. Then the power went {cut} times while it was stopping"


def hurry(program, _):
    databases = tuple(f"d{i}" for i in range(12))

    def one(signals):
        with with_table(program, databases, slow=(400, "databases/")) as server:
            add(server, databases, 0, 100)
            began = time.monotonic()
            for _ in range(signals):
                server.process.send_signal(signal.SIGTERM)
                time.sleep(0.3)
            code, took = server.process.wait(60), time.monotonic() - began
            need(code == 0, f"after {signals} signals it ended with {code}: {server.log()[-600:]}")
            server.start()
            need_rows(server, databases, 100, f"after {signals} signals")
            need(server.stop() == 0, "it didn't stop cleanly at the end")
            return took
    with ThreadPoolExecutor(2) as pool:
        calm, hurried = pool.map(one, (1, 2))
    need(hurried < calm * 0.75, f"it ended {calm:.1f} s after one signal, and {hurried:.1f} s after the first of two, so the second made no difference")
    return f"it ended {calm:.1f} s after SIGTERM, and {hurried:.1f} s after it with another one"


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="the server, or it's built first")
    options.add_argument("--only", default="", help="only the ones with this in their name")
    options.add_argument("--against", help="an older server to compare the start with")
    options.add_argument("--seed", type=int, default=1, help="for when the power goes in `cleared`")
    given = options.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-starting-", dir=os.environ.get("CHECK_FOLDER")) as base:
        base = Path(base).resolve()
        program = Path(given.program or build(into=base)).resolve()
        library = base / "libdisks.so"
        subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-Wall", "-Werror", "-o", library, Path(__file__).with_name("disks.c"), "-ldl"], check=True)

        def on_disks(what):
            h = Hanging(base, program, library, what.__name__)
            try:
                went = what(h)
                if what is not stuck:
                    h.look()
                return went
            except (*both.GONE, Refused, SystemExit) as e:  # The last one is a server that didn't start.
                raise Bad(f"{type(e).__name__} {e}\n         The server's log ends with: {h.server.log()[-600:]}") from None
            finally:
                h.close()

        def on_good_disks(what):
            try:
                return what(program, random.Random(given.seed))
            except (*both.GONE, Refused, SystemExit) as e:
                raise Bad(f"{type(e).__name__} {e}") from None
        jobs = [("stuck", lambda: on_disks(stuck)), ("stopping", lambda: on_disks(stopping)), ("early", lambda: on_disks(early)),
                ("cleared", lambda: on_good_disks(cleared)), ("hurry", lambda: on_good_disks(hurry))]
        with ThreadPoolExecutor(3) as pool:
            started = [(name, pool.submit(job)) for name, job in jobs if given.only in name]
            for name, job in started:
                try:
                    print(f"{name}: {job.result()}", flush=True)
                except Bad as e:
                    problems += 1
                    print(f"PROBLEM  {name}: {e}", flush=True)
        if given.only in "twenty":
            try:
                print(f"twenty: {twenty(base, program, given.against)}", flush=True)
            except Bad as e:
                problems += 1
                print(f"PROBLEM  twenty: {e}", flush=True)
    if problems:
        sys.exit(f"{problems} problems")
    print("A disk that doesn't answer only stops the databases that are on it, and every row was there after every start.")


if __name__ == "__main__":
    main()
