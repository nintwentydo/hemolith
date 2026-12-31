#!/usr/bin/env python3
"""The server starts while a disk doesn't answer, with many databases, and after each way that it can have ended.

    python3 hemolith/program/checks/starting.py [--program HEMOLITH] [--only WORDS] [--against OLDER]

The pretend disks are the ones of both.py and hanging.py.

  stuck     Two of three databases are on a disk that hangs from the first moment. The server listens after five seconds, and the third
            database works. Requests to the other two hear that they're being opened, and never that they don't exist. One is removed and
            made again meanwhile. Once the disk answers, the other one has every row, and the new one has only its own.
  crowded   Five are on such a disk, which is more than the server looks after at once. The healthy sixth has to open all the same, a bit
            later.
  stopping  One is on such a disk, and SIGTERM comes once the server listens. It ends with an error, and nothing is lost.
  early     The same, and SIGTERM comes before it listens.
  twenty    Twenty databases on good disks, each with a full log to play back. It shows how long the start took and how much memory. With
            --against it does the same with an older server, takes turns with it, and fails if this one is slower or takes more than half
            as much memory again. Four logs are played back at once, so it does take a little more.
            It also starts where Linux allows only as many open files as the server says it needs.
  faster    A server that's told to stop clears its logs, so the next start has much less to do than after a kill.
  cleared   After a clean stop, every database's log has been cleared. Then the power goes at one step after another while it's stopping,
            and every row has to be there each time.
  hurry     The disk hangs while the first logs are cleared. A second SIGTERM, or ten seconds, means that no more of them are begun, also
            if that second one came while a request still ran. Every row is there too.
"""

import argparse
import collections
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
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import both
import hanging
from both import HANG_FLUSH, HANG_OPEN, HANG_WRITE, Bad, need
from hanging import ALL_IS_SAVED, CLOSE, CLOSE_EACH, FAILED_TO_CLOSE, SLACK, Hanging
from real import Real, Refused, build

OPEN = 5.0            # How long the server waits for its databases. See program.blood.
ALL = HANG_FLUSH | HANG_WRITE | HANG_OPEN
KEEPERS = 4           # How many databases are looked after at once. See keep.blood.
CLEAR = 10.0          # How long they have to begin clearing their logs. See program.blood.
MANY, ROWS, TIMES, CUTS = 20, 400, 7, 16
hanging.ON_IT.update(stuck=("data/databases/1", "data/databases/2"), crowded=tuple(f"data/databases/{n}" for n in range(1, KEEPERS + 2)), stopping=("data/databases/1",), early=("data/databases/1",), cleared=("data/databases",), hurry=("data/databases",))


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
    h.server.start(waits=False)
    took = time.monotonic() - began
    h.need_hanging(databases)
    need(OPEN - 0.1 < took < OPEN + SLACK, f"it took {took:.1f} s until the server listened, and it should give the disk {OPEN:.0f} s")
    return took


def stuck(h):
    (h.folder / "disks/data/databases/nobodys").mkdir()
    took = start_on_hanging_disk(h, 2)
    need("Can't tell yet whether everything in" in h.server.log(), f"the log doesn't say that it couldn't look at every folder: {h.server.log()[-600:]}")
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
            need("don't belong to any database on the server's list: nobodys" in h.server.log(), f"the next start doesn't name the folder that nobody knows: {h.server.log()[-600:]}")
            one, two = h.client("one"), h.client("two")
        need(one.value("select count(*) as n from T", database="one") == 50, "rows of 'one' are missing")
        need(two.ask("select n from T order by n", database="two")["rows"] == [[7], [8]], "the new 'two' doesn't have just its own rows")
    return f"the server listened after {took:.1f} s, and the third database had {went}"


def crowded(h):
    """The healthy database has the highest number, so every keeper goes to the bad disk first."""
    k = Clearing(h, KEEPERS + 2)
    k.add(20)
    healthy = k.names[-1]
    took = start_on_hanging_disk(h, KEEPERS)
    c, began = h.client(healthy), time.monotonic()

    def is_open():
        try:
            return bool(c.ask("select n from T", database=healthy))
        except Refused as e:
            need(e.code == "database_unavailable", f"'{healthy}' got {e.code}, '{e.error['message']}'")
    need(hanging.until(is_open), f"'{healthy}' is on a good disk, and it still wasn't open 30 s after the server listened: {h.server.log()[-600:]}")
    opened = time.monotonic() - began
    h.need_hanging(KEEPERS + 1)
    got = h.client(healthy).ask("select n from T order by n", database=healthy)["rows"]
    need([n for (n,) in got] == k.rows[healthy], f"'{healthy}' has {len(got)} rows, and {len(k.rows[healthy])} were saved")
    for name in k.names[:-1]:
        refused(f"a read of '{name}'", "database_unavailable", "is being opened", lambda: h.client(name).ask("select n from T", database=name))
    h.disks.mend()
    k.wait("once the disk was back")
    need(h.server.stop() == 0, "it didn't stop cleanly once the disk was back")
    k.start("after that stop")
    return f"the server listened after {took:.1f} s, and the one healthy database was open {opened:.1f} s later"


def early(h):
    """SIGTERM while it still waits for its databases. By then it has said that their caches may not fit in this computer's memory."""
    need(h.server.stop() == 0, "it didn't stop cleanly on a healthy disk")
    # Each cache fits by itself, or the database isn't opened. The memory is only taken once there are pages to keep.
    h.server.settings["cache_mb"] = int(re.search(r"MemTotal: +(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024 * 2 // 5
    h.hang(ALL)
    h.server.begin()
    h.need_hanging(1)
    said = h.server.log()
    need(not h.server.find_port(), "it listened already, so this shows nothing")
    need("Warning: 3 databases with cache_mb=" in said, f"it opens databases, and hasn't said yet that their caches may not fit: '{said[-500:]}'")
    ended = h.stop(("Told to stop before it listened.", FAILED_TO_CLOSE, ALL_IS_SAVED), CLOSE + len(h.names) * CLOSE_EACH)
    return f"it was told to stop before it listened, and ended {ended:.1f} s after that"


def stopping(h):
    took = start_on_hanging_disk(h, 1)
    ended = h.stop((FAILED_TO_CLOSE, ALL_IS_SAVED), CLOSE + len(h.names) * CLOSE_EACH)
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


def one_start(base, program, passwords, n, how=signal.SIGKILL):
    """How long until it listens, how long until every database can be used, and the most memory it had by then."""
    folder = base / f"start-{n}"
    # As fast as the file system can: these are about a gigabyte, and there are many starts.
    subprocess.run(["cp", "-r", "--reflink=auto", base / "many", folder], check=True)
    server = Real(program, there=(folder, passwords), cache_mb=8, log_mb=4)
    try:
        began = time.monotonic()
        server.start(waits=False)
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
        # A clean stop clears twenty logs, which takes longer than all the rest.
        need(server.stop(how) == (0 if how == signal.SIGTERM else -how), "it didn't stop as it should")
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
            listened, took, most = found[name][-1]
            print(f"  {name}: listened after {listened * 1000:.0f} ms, open after {took * 1000:.0f} ms, {most:.0f} MB", flush=True)
    # The server makes room for 3 files for each connection, 144 more, 4 for each database and 48 more databases. That has to be enough.
    few = base / "few-files"
    few.write_text(f"#!/bin/sh\nexec prlimit --nofile={3 * 200 + 144 + 4 * (MANY + 48) + 40} {program} \"$@\"\n")
    few.chmod(0o755)
    one_start(base, few, passwords, "few", signal.SIGTERM)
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
    server.start(waits=False)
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


def faster(program, _):
    databases, rows = ("one", "two", "three", "four"), 20_000
    with with_table(program, databases, plug=True) as server:
        add(server, databases, 0, rows)
        need(server.stop(signal.SIGKILL) == -signal.SIGKILL, "it ended by itself before it was killed")
        after_kill = work_to_open(server)
        need_rows(server, databases, rows, "after a kill")
        add(server, databases, rows, rows)
        need(server.stop() == 0, "it didn't stop cleanly")
        after_stop = work_to_open(server)
        need_rows(server, databases, 2 * rows, "after a clean stop")
        need(server.stop() == 0, "it didn't stop cleanly at the end")
    # What's left is reading both log files to their end, which every start does. If the stop didn't clear them, the second start would take
    # longer than the first, because there are twice as many rows by then.
    need(after_stop < after_kill * 0.7, f"a start after a clean stop took {after_stop:.2f} s of processor time, and after a kill {after_kill:.2f} s")
    return f"with {rows} new rows in each of {len(databases)} databases, the next start took {after_stop:.2f} s of processor time after a clean stop, and {after_kill:.2f} s after a kill"


class Clearing:
    """Databases on a pretend disk, each with rows of its own, and which of them had their logs cleared."""

    def __init__(self, h, count):
        self.h, self.names = h, [*h.names, *(f"d{i}" for i in range(len(h.names), count))]
        for name in self.names[len(h.names):]:
            h.client("one").manage("create_database", database=name)
            h.client(name).ask("create table T (n int unique)", database=name)
        self.rows = {name: list(range(-50, 0)) if name in h.names else [] for name in self.names}
        self.next = {name: 1_000_000 * (i + 1) for i, name in enumerate(self.names)}

    def add(self, count):
        """Adds rows to every database. No two databases ever get the same ones."""
        def one(name):
            c, new = self.h.client(name), range(self.next[name], self.next[name] + count)
            for at in range(0, count, 100):
                c.ask("; ".join(f"insert into T set n = {n}" for n in new[at:at + 100]), database=name)
            self.next[name] += count
            self.rows[name] += new
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, self.names))
        # Upkeep leaves a note in the log after the last write. Once that's done, only clearing a log writes to it.
        need(hanging.until(self.h.is_idle), "the server kept writing with nobody there")
        self.before = self.logs()

    def logs(self):
        folder = self.h.folder / "disks/data/databases"
        return {name: [(f.name, f.stat().st_mtime_ns) for f in sorted((folder / str(i + 1)).glob("log*"))] for i, name in enumerate(self.names)}

    def cleared(self, written=()):
        """The databases that had their logs cleared since the last rows. That leaves a note in the log file that wasn't used before, and closing
        a database doesn't touch either. Those in `written` had another write since, so one of their two files has changed anyway."""
        now = self.logs()
        need(all(len(files) == 2 for files in now.values()), f"there should be two log files for each database: {now}")
        changed = {name: sum(a != b for a, b in zip(now[name], self.before[name])) for name in self.names}
        return [name for name in self.names if changed[name] > (name in written)]

    def wait(self, when):
        need(hanging.until(lambda: health(self.h.server) == (200, b'{"status":"up"}'), 60), f"{when}, some database still couldn't be used a minute after the start: {self.h.server.log()[-600:]}")

    def start(self, when):
        self.h.disks.forget()
        self.h.server.start()
        self.wait(when)
        for name in self.names:
            got = [n for (n,) in self.h.client(name).ask("select n from T order by n", database=name)["rows"]]
            lost, extra = sorted(set(self.rows[name]) - set(got)), sorted(set(got) - set(self.rows[name]))
            need(got == self.rows[name], f"{when}, '{name}' has {len(got)} rows, and {len(self.rows[name])} were saved. Lost: {lost[:5]}. Never written: {extra[:5]}")

    def tell(self):
        self.h.server.process.send_signal(signal.SIGTERM)

    def end(self, wants, when):
        code = self.h.server.process.wait(60)
        need(code == wants, f"{when}, it ended with {code}: {self.h.server.log()[-600:]}")


def cleared(h, rng):
    k = Clearing(h, 3)
    k.add(300)
    before = h.disks.all.step
    k.tell()
    k.end(0, "after a clean stop")
    steps = h.disks.all.step - before
    left = [name for name in k.names if name not in k.cleared()]
    need(not left, f"a clean stop didn't clear the logs of {left}")
    cuts, at = collections.Counter(), []
    for i in range(CUTS):
        k.start("after a power cut while it was stopping" if i else "after a clean stop")
        k.add(300)
        step = 1 + (i * steps + rng.randrange(steps)) // CUTS
        h.disks.all.stop_at = h.disks.all.step + step
        k.tell()
        code = h.server.process.wait(60)
        need(code in (0, -signal.SIGKILL) and (code == 0) != bool(h.disks.all.stopped), f"while it was stopping, at step {step} of {steps}, it ended with {code}: {h.server.log()[-600:]}")
        how = rng.choice(("all", "none", "some", "some"))
        gone, _ = both.cut_power(h.folder / "journal", h.folder / "disks", h.disks, ("none", how, "none"), rng)
        for f in h.folder.glob("journal*"):
            f.unlink()
        cuts[how] += code != 0
        at.append(step)
    k.start("after the last power cut")
    need(h.server.stop() == 0, "it didn't stop cleanly at the end")
    need(sum(cuts.values()) >= CUTS * 3 // 4, f"the power only went {sum(cuts.values())} times before it had ended, so this shows too little")
    return f"a clean stop cleared every log, in {steps} steps. Then the power went at {sum(cuts.values())} of them, and what wasn't safe went like this: {dict(cuts)}"


def hurry(h, _):
    """All the disks hang while the first few logs are cleared. Whatever hasn't begun by the time they're back tells if it was given up."""
    said = []

    def one(what, before, least, most):
        k.add(20)
        write = before()
        h.disks.mend()
        k.end(0, what)
        done = k.cleared(("one",) if write else ())
        need(least <= len(done) <= most, f"{what}, the logs of {len(done)} databases were cleared, and that should be {least} to {most} of {len(k.names)}: {done}")
        said.append(f"{what}, {len(done)}")
        if write:
            write[0].join(30)
            need(not write[0].is_alive() and write[1].code and not write[1].trouble, f"{what}, the write that waited for the disk got {write[1].trouble or 'no end at all'}")
            # Nobody may have heard whether it's there.
            row, could = write[1].n, write[1].could
            h.disks.forget()
            h.server.start()
            k.wait(what)
            got = h.client("one").value("select count(*) as n from T where n = $n", {"n": row}, database="one")
            need(got in could, f"{what}, the write that waited for the disk got '{write[1].code}', and it's there {got} times")
            if got:
                k.rows["one"].append(row)
                k.next["one"] = row + 1
            need(h.server.stop() == 0, f"{what}, it didn't stop cleanly the next time")
        k.start(what)

    def once():
        h.hang(HANG_FLUSH)
        k.tell()
        h.need_hanging(KEEPERS)

    def twice():
        once()
        k.tell()
        time.sleep(0.5)

    def late():
        once()
        time.sleep(CLEAR + 0.5)

    def with_a_request():
        """The second signal comes while a request still runs, so the server itself takes it."""
        h.hang(HANG_FLUSH)
        write = hanging.Write(k.next["one"])
        t = threading.Thread(target=write.send, args=(h.client("one"), 20), daemon=True)
        t.start()
        h.need_hanging(1)
        k.tell()
        # Linux makes one signal out of two that nobody has read yet.
        need(hanging.until(lambda: "Stopping" in h.server.log()), "the server doesn't say that it's stopping")
        k.tell()
        time.sleep(0.5)
        return t, write
    k = Clearing(h, 12)
    one("after one signal", once, 12, 12)
    one("after a second signal", twice, 1, KEEPERS)
    one(f"after more than {CLEAR:.0f} s", late, 1, KEEPERS)
    one("after two signals during a request", with_a_request, 0, 0)
    need(h.server.stop() == 0, "it didn't stop cleanly at the end")
    return f"of {len(k.names)} databases, this many had their logs cleared: " + "; ".join(said)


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

        def on_disks(what, *more):
            h = Hanging(base, program, library, what.__name__)
            try:
                went = what(h, *more)
                if what in (early, stopping):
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
        jobs = [("stuck", lambda: on_disks(stuck)), ("crowded", lambda: on_disks(crowded)), ("stopping", lambda: on_disks(stopping)), ("early", lambda: on_disks(early)),
                ("faster", lambda: on_good_disks(faster)),
                ("cleared", lambda: on_disks(cleared, random.Random(given.seed))), ("hurry", lambda: on_disks(hurry, None))]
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
