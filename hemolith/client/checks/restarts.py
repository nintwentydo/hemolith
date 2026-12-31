#!/usr/bin/env python3
"""Kills the real server while a request is on its way, starts it again, and compares what the client said with what's there.

    restarts.py                    writes, and new databases, with the Blood driver
    restarts.py --driver stub      the same, with the driver written in Python
    restarts.py --mistakes         plants one mistake at a time in the Python driver, and fails if nothing notices

A proxy loses many of the replies. So the client often has to ask the new server about a write that the old one finished, and that
only works if the write's ID was saved with it. Everything else here uses a stand-in that forgets its IDs when it stops.
"""

import argparse
import json
import os
import random
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import typed
from programs import STUB, WORKSPACE, Driver, build_driver
from proxy import Fault, Proxy, length_of, managed_by

sys.path.insert(0, str(WORKSPACE / "hemolith/program/checks"))
from real import Real, build as build_server  # noqa: E402

# Long enough for a few tries after the server is back.
PATIENT = {"tries": 8, "first_wait_ms": 300, "longest_wait_ms": 800, "total_ms": 25_000, "time_limit_ms": 4_000, "extra_wait_ms": 1_000, "threads": 1}
# What the proxy does to the first copy.
FAULTS = {"write": [Fault("cut_reply", 0), Fault("cut_reply", 0, reset=True), Fault("cut_reply", 40), Fault()], "manage": [Fault(), Fault("cut_reply", 0)]}
# How long the server gets before it's killed, at most, in seconds. With `None`, it's killed as soon as it has answered.
SOON = {"write": (0, 0.03, 0.4), "manage": (0.1, 0.5, None, None)}
# Mistakes in stub_driver.py that this has to notice, and with what.
CAUGHT_BY = {"new_id": "writes", "change_cut_is_refusal": "databases", "change_again": "databases"}


class Bench:
    """A real server that can be killed, a proxy in front of it, and a driver that only knows the proxy."""

    def __init__(self, server, command, folder, rng):
        self.server, self.rng, self.problems, self.endings, self.copies = server, rng, [], Counter(), Counter()
        self.proxy = Proxy(server.port)
        self.driver = Driver(command, f"127.0.0.1:{self.proxy.port}", "ann", server.passwords["ann"], folder, **PATIENT)
        # The server ends with the thread that started it, so one thread has to do that, and last.
        self.restarter = ThreadPoolExecutor(1)

    def close(self):
        code = self.driver.close()
        if code:
            self.problems.append(f"The driver ended with {code}")
        self.problems += [f"The proxy itself failed: {p}" for p in self.proxy.problems]
        self.proxy.close()

    def direct(self):
        """A client that goes straight to the server that's running now."""
        return typed.Typed(self.server.port, "ann", self.server.passwords["ann"], timeout=60)

    def restart(self, tag, soon, down):
        if soon is None:
            until = time.monotonic() + 10
            while not any(c.reply for c in self.proxy.copies_of(tag)) and time.monotonic() < until:
                time.sleep(0.001)
        else:
            time.sleep(self.rng.random() * soon)
        self.server.stop(9)
        time.sleep(down)
        for left in reversed(range(50)):
            try:
                self.server.start()
                break
            except SystemExit:      # The last thread of a server that was killed can still have its lock for a moment.
                if not left:
                    raise RuntimeError(f"The server didn't start again: {self.server.log()[-500:]}") from None
                time.sleep(0.1)
        self.proxy.server_port = self.server.port
        self.problems += [f"The server's log says: {line}" for line in self.server.odd_lines()]

    def ask(self, do, body, tag):
        """Asks one thing while the server is killed and started again, at a random moment."""
        self.proxy.plan(tag, [self.rng.choice(FAULTS[do])])
        restarting = self.restarter.submit(self.restart, tag, self.rng.choice(SOON[do]), self.rng.random() * 0.2)
        said = self.driver.ask(do, json.dumps(body))
        restarting.result()
        copies = self.proxy.copies_of(tag)
        self.copies[min(3, sum(c.reached for c in copies))] += 1
        # Without a whole reply, that one may have happened, and a change has no ID to say that the next is the same one.
        unclear = [length_of(c.given) is None for c in copies]
        if do == "manage" and any(unclear[:-1]):
            self.problems.append(f"It sent a change {len(copies)} times, and nobody knew what became of an earlier one: {said}")
        if do == "manage" and unclear and unclear[-1] and said.outcome != "unknown":
            self.problems.append(f"No whole reply came for a change, so nobody can know what became of it, and the client said {said}")
        return said

    def judge(self, said, times):
        self.endings[f"{said.outcome} and {'there' if times else 'not there'}"] += 1
        if said.outcome == "worked" and times != 1 or said.outcome in ("refused", "no_answer") and times or times > 1:
            self.problems.append(f"It happened {times} times, and the client said {said}")


def writes(b, until):
    n = 0
    b.direct().ask("create table Log (n int)")
    count = "select count(*) as c from Log where n = $n"
    while time.monotonic() < until or n < 5:
        n += 1
        body = {"database": "shop", "query": "insert into Log set n = $n", "parameters": {"n": n}}
        said = b.ask("write", body, None)
        client = b.direct()
        b.judge(said, client.ask(count, {"n": n}).rows[0][0])
        if said.outcome == "unknown":
            # Asking again with the same ID settles it, and it still only happens once.
            again = b.driver.ask("write", json.dumps({**body, "write_id": said.write_id}))
            times = client.ask(count, {"n": n}).rows[0][0]
            if again.outcome != "worked" or times != 1:
                b.problems.append(f"It said {said}, and then {again}, and it happened {times} times")
        client.close()


def databases(b, until):
    """A change has no ID, so the client can only say that nobody knows. It must never say anything firmer that's wrong."""
    n = 0
    while time.monotonic() < until or n < 5:
        n += 1
        said = b.ask("manage", {"action": "create_database", "database": f"d{n}"}, managed_by("ann"))
        client = b.direct()
        there = client.manage("list_databases")["databases"]
        b.judge(said, there.count(f"d{n}"))
        client.close()


SCENES = {"writes": writes, "databases": databases}


def run(name, program, command, seconds, seed):
    """One scene, in a process of its own."""
    with tempfile.TemporaryDirectory(prefix="hemolith-restarts-") as folder, Real(program) as server:
        server.start()
        b = Bench(server, command, folder, random.Random(f"{seed}/{name}"))
        try:
            SCENES[name](b, time.monotonic() + seconds)
        finally:
            b.close()
        if name == "writes" and b.copies[2] + b.copies[3] < 3 and "--mistake" not in command:
            b.problems.append(f"Too few writes reached a second server, so this checks little: {dict(b.copies)}")
        if name == "databases" and "--mistake" not in command:
            b.problems += [f"No change was '{e}', so this checks little: {dict(b.endings)}" for e in ("unknown and there", "unknown and not there", "worked and there") if not b.endings[e]]
        return b.problems, b.endings, b.copies


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", metavar="PROGRAM", help="a real server that's already built")
    parser.add_argument("--driver", metavar="COMMAND", help="a driver that's already built, or `stub` for the one written in Python")
    parser.add_argument("--mistakes", action="store_true")
    parser.add_argument("--seconds", type=float, default=60, help="how long each part goes on")
    parser.add_argument("--seed", type=int, default=1)
    o = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hemolith-restarts-build-", dir=os.environ.get("CHECK_FOLDER")) as built, ThreadPoolExecutor(len(CAUGHT_BY)) as pool:
        program = Path(o.server).resolve() if o.server else build_server(into=built)
        if o.mistakes:
            # Without a mistake it has to pass, or it would seem to notice every one.
            clean = {scene: pool.submit(run, scene, program, STUB, o.seconds, o.seed) for scene in SCENES}
            problems = [p for job in clean.values() for p in job.result()[0]]
            if problems:
                print(f"✗ With no mistake planted, it found {len(problems)} problems, such as {problems[0][:600]}")
                return 1
            print("✓ Nothing is wrong with no mistake planted", flush=True)
            jobs = {mistake: pool.submit(run, scene, program, [*STUB, "--mistake", mistake], o.seconds, o.seed) for mistake, scene in CAUGHT_BY.items()}
            missed = 0
            for mistake, job in jobs.items():
                problems, _, _ = job.result()
                missed += not problems
                print(f"{'✓' if problems else '✗'} {mistake}: {len(problems)} problems, such as {problems[0][:200] if problems else 'none'}", flush=True)
            return 1 if missed else 0
        command = STUB if o.driver == "stub" else o.driver.split() if o.driver else [str(build_driver(built))]
        jobs = {name: pool.submit(run, name, program, command, o.seconds, o.seed) for name in SCENES}
        failed = 0
        for name, job in jobs.items():
            problems, endings, copies = job.result()
            failed += len(problems)
            print(f"{name}: {sum(endings.values())} kills, {dict(endings)}. Copies that reached a server: {dict(sorted(copies.items()))}")
            for p in problems[:10]:
                print(f"  ✗ {p[:900]}")
        print(f"\n{failed} failures")
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
