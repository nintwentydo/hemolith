#!/usr/bin/env python3
"""Runs the real server where it can't have much memory, as a service with `MemoryMax` or in a small container.

    python3 hemolith/program/checks/small.py [--program HEMOLITH] [--limit-mb 400] [--times 3] [--seed N]

It needs systemd, which has to let whoever runs this start something with `systemd-run --user`.

  seen      The limit can be on the server's own group of programs or on one around it. The server has to know of it either way. It warns
            that its caches could take more, and it does that before it opens any database, because Linux may stop it while it opens them.
            It refuses to open a database with a cache that can't fit at all.
  reached   Clients ask for more than fits while others write. Linux then stops the server at once, as `kill -9` does. After the next
            start, every write that was answered as saved is there once, and every other one is there once or not at all.

It takes about half a minute.
"""

import argparse
import collections
import os
import random
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from real import Incomplete, Real, Refused, build, uuid7

GONE = (ConnectionError, Incomplete, TimeoutError, OSError)
SLICES = []  # one for each server, because a limit that was set on one stays
STRUCTURE = """
create table Entry (writer int, number int, words text);
create table Place (number int unique);
create table Road (number int unique, origin references Place inverse ways_out, destination references Place inverse ways_in, from origin to destination)
"""
PLACES, ROADS = 100, 10
FIRST = 5  # So many writes of one client are saved before anyone asks for too much. On a busy machine there might be none otherwise.
# Every way of four roads, all of them in memory before the first one can be sent.
HUNGRY = "select start.number as a, end.number as b, list(number from edges) as route from paths(Road, 4) order by a desc, b, hops"

problems = []


def problem(text):
    problems.append(text)
    print("PROBLEM ", text, flush=True)


class Small(Real):
    """A server in a group of its own that can't have more memory than this. With `is_around`, the limit is on the group around that one."""

    def __init__(self, program, limit_mb, *given, is_around=False, **more):
        super().__init__(program, *given, **more)
        if limit_mb is None:
            return
        limits, group = ["-p", f"MemoryMax={limit_mb}M", "-p", "MemorySwapMax=0"], f"hemolithcheck{os.getpid()}n{len(SLICES)}.slice"
        SLICES.append(group)
        if is_around:
            subprocess.run(["systemctl", "--user", "--runtime", "set-property", group, f"MemoryMax={limit_mb}M", "MemorySwapMax=0"], check=True)
            limits = []
        wrapper = self.folder / "in-a-group"
        wrapper.write_text(f"#!/bin/sh\nexec systemd-run --user --scope --quiet --collect --slice={group} {' '.join(limits)} {shlex.quote(str(self.program))} \"$@\"\n")
        wrapper.chmod(0o755)
        self.program = wrapper


def seen(program, _):
    warning = "2 databases with cache_mb=300 can take 600 MB of memory for busy pages, and there's 500 MB here"
    for limit, is_around in ((None, False), (500, False), (500, True)):
        where = "without a limit" if limit is None else f"with a limit on {'the group around it' if is_around else 'its own group'}"
        with Small(program, limit, ("one", "two"), is_around=is_around, cache_mb=300) as server:
            server.begin()
            until = time.monotonic() + 60
            while server.alive() and not server.find_port() and time.monotonic() < until:
                time.sleep(0.02)
            is_listening = "Listening on" in server.log()
            if limit and is_listening and server.log().find(warning) > server.log().index("Listening on"):
                problem(f"{where}, the warning only comes once the databases are open: {server.log()[-500:]}")
            if (warning in server.log()) != bool(limit) or not limit and not is_listening:
                problem(f"{where}, the log says '{server.log()[-500:]}', and the server {'runs' if server.alive() else f'ended with {server.process.returncode}'}")
            # With a limit, Linux may have stopped it by now, and that's not what this is about.
            code = server.stop() if server.alive() else server.process.wait()
            if code != 0 and not (limit and code == -signal.SIGKILL):
                problem(f"{where}, it ended with {code}: {server.log()[-500:]}")
    with Small(program, 200, ("one",), cache_mb=300) as server:
        server.start()
        c = server.client()
        try:
            c.ask("create table T (n int)", database="one")
            problem("a database with a cache of 300 MB opened where there's only 200 MB")
        except Refused as e:
            if e.code != "database_unavailable":
                problem(f"a cache that can't fit was refused with {e}")
        c.close()
        why = "the cache is set to more than the 209715200 bytes of memory there are"
        until = time.monotonic() + 10
        while why not in server.log() and time.monotonic() < until:
            time.sleep(0.02)
        said = [line for line in server.log().splitlines() if "memory" in line]
        if why not in server.log() or (code := server.stop()) != 0:
            problem(f"it doesn't say that the cache can't fit, or it didn't stop: {server.log()[-500:]}")
    print(f"seen: the server knows of a limit on its own group and on one around it. It says: {said[0] if said else 'nothing'}", flush=True)


def reached(program, given):
    rng, took, ends = random.Random(given.seed), [], collections.Counter()
    with Small(program, given.limit_mb, cache_mb=16, connections=60) as server:
        server.start()
        c = server.client()
        c.ask(STRUCTURE)
        c.ask("; ".join(f"insert into Place set number = {i}" for i in range(PLACES)))
        c.ask("; ".join(f"insert into Road set number = {i * ROADS + k}, origin = one(Place where number = {i}), destination = one(Place where number = {rng.randrange(PLACES)})"
                        for i in range(PLACES) for k in range(ROADS)))
        c.close()
        could, text = {}, lambda w, n: f"{w}/{n} " * 60  # (writer, number) -> how many times it may be there, and what has to be in it
        saved, broken = [], []
        for turn in range(given.times):
            over, enough, began = threading.Event(), threading.Event(), time.monotonic()

            def write(i):
                try:
                    me = server.client(timeout=60)
                    for n in range(turn * 1_000_000, (turn + 1) * 1_000_000):
                        if over.is_set():
                            break
                        could[i, n] = {0, 1}
                        try:
                            me.ask("insert into Entry set writer = $w, number = $n, words = $words", {"w": i, "n": n, "words": text(i, n)}, write_id=uuid7())
                            could[i, n] = {1}
                            if n % 1_000_000 + 1 >= FIRST:
                                enough.set()
                        except Refused as e:
                            ends[e.code] += 1
                            if not e.maybe_done:
                                could[i, n] = {0}
                except GONE:
                    pass
                except Exception as e:  # An answer that makes no sense, for one. Nobody else would hear of it.
                    broken.append(f"a writer: {type(e).__name__} {e}")

            def eat():
                enough.wait(20)
                try:
                    me = server.client(timeout=60)
                    while not over.is_set():
                        try:
                            me.ask(HUNGRY)
                            ends["a whole answer"] += 1
                        except Refused as e:
                            ends[e.code] += 1
                except GONE:
                    pass
                except Exception as e:
                    broken.append(f"a reader: {type(e).__name__} {e}")
            threads = [threading.Thread(target=write, args=(i,), daemon=True) for i in range(6)] + [threading.Thread(target=eat, daemon=True) for _ in range(30)]
            for t in threads:
                t.start()
            try:
                code = server.process.wait(40)
                took.append(time.monotonic() - began)
                if code != -signal.SIGKILL:
                    problem(f"it ended with {code}, and not because Linux stopped it: {server.log()[-800:]}")
            except subprocess.TimeoutExpired:
                problem(f"40 seconds of requests that need far more than {given.limit_mb} MB didn't get to the limit. Ends: {dict(ends)}")
            over.set()
            for t in threads:
                t.join(70)
                if t.is_alive():
                    problem("a client still waits after the server has gone")
            if server.alive():
                break
            server.start()
            c = server.client(timeout=60)
            rows = c.ask("select writer, number, words from Entry")["rows"]
            c.close()
            there = collections.Counter((w, n) for w, n, _ in rows)
            if odd := [(w, n, words[:40]) for w, n, words in rows if words != text(w, n)]:
                problem(f"after end {turn + 1}, these rows aren't what was written: {odd[:5]}")
            saved.append(sum(n // 1_000_000 == turn and times == {1} for (_, n), times in could.items()))
            wrong = {key: there[key] for key in could.keys() | there.keys() if there[key] not in could.get(key, {0})}
            if wrong:
                problem(f"after end {turn + 1}, {len(wrong)} writes are there as often as they shouldn't be: {dict(list(wrong.items())[:5])}")
            # What's there now has to stay, and what isn't mustn't come back.
            could = {key: {there[key]} for key in could}
        if (code := server.stop()) != 0:
            problem(f"it didn't stop cleanly afterwards, but with {code}")
    for what in broken[:3]:
        problem(what)
    if min(saved, default=0) < 3:
        problem(f"this many writes were saved before each end: {saved}. That shows little")
    saved = sum(saved)
    print(f"reached: Linux stopped the server {len(took)} times, after {', '.join(f'{t:.1f}' for t in took)} s, and none of {saved} saved writes was lost. Other ends: {dict(ends)}", flush=True)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="the server, or it's built first")
    options.add_argument("--only", default="", help="only the part with this in its name")
    options.add_argument("--limit-mb", type=int, default=400)
    options.add_argument("--times", type=int, default=3)
    options.add_argument("--seed", type=int, default=1)
    given = options.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    parts = [part for part in (seen, reached) if given.only in part.__name__]
    if not parts:
        sys.exit(f"nothing here has '{given.only}' in its name")
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hemolith-small-", dir=os.environ.get("CHECK_FOLDER")) as base:
        program = Path(given.program or build(into=base)).resolve()
        try:
            for part in parts:
                part(program, given)
        finally:
            if SLICES:
                subprocess.run(["systemctl", "--user", "stop", *SLICES], capture_output=True)
                subprocess.run(["systemctl", "--user", "revert", *SLICES], capture_output=True)
    print(f"It took {time.monotonic() - began:.0f} s.")
    if problems:
        sys.exit(f"{len(problems)} problems")
    print("The server knows how much memory it can have, and running out of it loses nothing.")


if __name__ == "__main__":
    main()
