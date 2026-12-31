#!/usr/bin/env python3
"""Acts like many clients at once, writes down everything they send and hear, and works out whether any order of transactions fits it.

    python3 hemolith/program/checks/histories.py [--program HEMOLITH] [--only lists|ledger] [--seconds 35] [--clients 16] [--seed N]
                                                 [--kills N] [--plug] [--log-mb 1] [--cache-mb 8] [--rounds N] [--keep]
    python3 hemolith/program/checks/histories.py check FILE
    python3 hemolith/program/checks/histories.py postgres [--level LEVEL] [--seconds 8]

What has to be true is that transactions acted as if they ran one at a time, in an order that also fits real time: a write that was
answered before a read was sent is in that read. There are two verdicts, "no order fits" and "an order fits, but not in real time".
Nothing from Hemolith's own code is used to decide. history_order.py says what a history is. history_lists.py and history_ledger.py
say what the clients do and what's compared.

About half the writes have a write ID. Some of those are sent twice at the same moment, or again after hanging up, after a whole answer or
after a restart, or have their ID used for something else. Meanwhile the server is killed with SIGKILL, also while it's starting, and
sometimes stopped with SIGTERM. With --plug, a kill also takes any part of what wasn't flushed.

The server gets a small log and a small cache, so that it tidies up again and again beside the clients, and some rows are big, so that pages
have to come back from the disk. The output says how often the log went on to its other file, going by when the two files changed.

A run that has a problem keeps its history, and prints where it is. `check` looks at one again, and needs no server for it. `postgres`
does workload 1 in Postgres, where the check has to find faults at the weaker levels and none at `serializable`.
It runs in a network of its own, because clients that hang up leave closed connections behind.
"""

import argparse
import gc
import http.client
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import history_ledger
import history_lists
import history_postgres
from history_order import HEALTHY, TOO_LITTLE, WRONG, Found, History, count_units, evidence, how_it_went, make_units
from real import Incomplete, Real, build, uuid7

WORKLOADS = {"lists": (history_lists.Lists, history_lists), "ledger": (history_ledger.Ledger, history_ledger)}
GONE = (ConnectionError, http.client.HTTPException, Incomplete, TimeoutError, OSError)
INSIDE = "HEMOLITH_HISTORIES_INSIDE"
# How a write with an ID is sent, and how often.
PLAYS = {"once": 30, "twice at once": 15, "hang up": 15, "again": 12, "again later": 13, "something else at once": 7, "something else after": 8}
# How often a tidy-up started while the clients were busy, as far as anyone outside can tell.
MOVES = "times the log went on to its other file"
PATIENCE = 90  # seconds for one answer. This machine's disk has stalled for half a minute.


class Recorder:
    """The history, as it's written. Every client shares it."""

    def __init__(self, path, **settings):
        self.path, self.lock, self.units, self.problems = Path(path), threading.Lock(), 0, 0
        self.file = open(path, "w", encoding="utf-8")
        self.write(what="settings", at=time.monotonic_ns(), **settings)

    def write(self, **line):
        text = json.dumps(line, separators=(",", ":")) + "\n"
        with self.lock:
            self.file.write(text)

    def next_unit(self):
        with self.lock:
            self.units += 1
            return self.units

    def problem(self, text):
        with self.lock:
            self.problems += 1
        self.write(what="problem", at=time.monotonic_ns(), text=text)

    def close(self):
        self.file.close()


class Lost(Exception):
    """The server has gone, and nobody will start it again."""


class Place:
    """The server as the clients know it: whether it's up, and how to reach it."""

    def __init__(self, server, recorder):
        self.server, self.recorder, self.up, self.over, self.is_lost = server, recorder, threading.Event(), threading.Event(), False
        self.logs, self.log_now, self.moves = [], None, 0  # the database's two log files, the one it wrote last, and how often that changed

    def lose(self):
        """Ends every client. What they've heard so far is still checked."""
        self.is_lost = True
        self.over.set()
        self.up.set()

    def watch_the_log(self):
        """Counts how often the server goes on to its other log file, which is how a tidy-up starts. It can't go on again before that one
        has finished. Nothing else writes to the file it left, so whichever changed last is the one in use."""
        first, second = (os.stat(log).st_mtime_ns for log in self.logs)
        if first != second:
            now = first < second
            self.moves += self.log_now not in (None, now)
            self.log_now = now

    def began(self):
        self.server.begin()
        self.recorder.write(what="server", did="began", server=self.server.starts, at=time.monotonic_ns())

    def start(self, timeout=150):
        self.began()
        until = time.monotonic() + timeout
        while not self.server.find_port():
            if time.monotonic() > until or not self.server.alive():
                raise RuntimeError(f"The server didn't start:\n{self.server.log()[-2000:]}")
            time.sleep(0.005)
        self.recorder.write(what="server", did="up", server=self.server.starts, at=time.monotonic_ns())
        # Opening a database tidies up as well, and that isn't what's counted here.
        self.logs, self.log_now, self.moves = sorted(self.server.data.glob("databases/*/log[01]")), None, 0
        self.watch_the_log()
        self.up.set()

    def end(self, how, rng):
        """`how` is stopped, killed or unplugged. The time is taken once the process has surely gone."""
        self.up.clear()
        code = None
        if how == "stopped":
            code = self.server.stop(timeout=PATIENCE)
        elif how == "unplugged":
            self.server.pull_plug(rng)
        else:
            self.server.stop(signal.SIGKILL)
        self.recorder.write(what="server", did="ended", how=how, server=self.server.starts, at=time.monotonic_ns(), moves=self.moves, data=sum(f.stat().st_size for f in self.server.data.glob("databases/*/data")))
        if how == "stopped" and (code != 0 or not self.server.log().endswith("Stopped\n")):
            self.recorder.problem(f"SIGTERM ended the server with {code}: {self.server.log()[-300:]}")
        for line in self.server.odd_lines():
            self.recorder.problem(f"The server said: {line}")


class Wanted:
    """One transaction that a client wants, however often it's sent."""

    def __init__(self, recorder, workload, module, wants, write_id=None):
        self.number, self.wants, self.write_id, self.workload = recorder.next_unit(), wants, write_id, workload
        query, given = module.write_query(wants, self.number)
        self.body = json.dumps({"database": "shop", "query": query, "parameters": given, **({"write_id": write_id} if write_id else {})})
        self.copies, self.went, self.error = 0, None, None


class Someone(threading.Thread):
    """One client, with two connections and everything it still wants to know."""

    def __init__(self, number, seed, place, workload, module):
        super().__init__(name=f"client {number}", daemon=True)
        self.number, self.random, self.place, self.workload, self.module = number, random.Random(f"{seed}/{number}"), place, workload, module
        self.recorder, self.connections = place.recorder, [None, None]
        self.unanswered, self.answered = [], []

    def want(self, wants, write_id=None):
        return Wanted(self.recorder, self.workload, self.module, wants, write_id)

    def connect(self, which):
        """A connection that's open. Until then nothing has been sent, so there's nothing to write down."""
        while self.connections[which] is None or self.connections[which].http.sock is None or self.connections[which].number != self.place.server.starts:
            self.drop(which)
            if not self.place.up.wait(PATIENCE * 2):
                raise RuntimeError("The server wasn't up for three minutes.")
            if self.place.is_lost:
                raise Lost
            number, connection = self.place.server.starts, self.place.server.client(timeout=PATIENCE)
            connection.number = number  # A connection to a server that has ended would only look like testing.
            try:
                connection.http.connect()
                self.connections[which] = connection
            except OSError:
                time.sleep(0.005)
        return self.connections[which]

    def drop(self, which):
        if self.connections[which] is not None:
            self.connections[which].close()
            self.connections[which] = None

    def send(self, unit, which=0, hang_up=None):
        """Sends it once, and writes down what came back. With `hang_up`, it leaves after that many seconds without reading anything."""
        connection = self.connect(which)
        copy, unit.copies = unit.copies, unit.copies + 1
        line = {"what": "try", "unit": unit.number, "client": self.number, "copy": copy, "wants": unit.wants, "body": unit.body, "write_id": unit.write_id,
                "answered": None, "status": None, "answer": None, "wrong": None, "sent": time.monotonic_ns()}
        try:
            if hang_up is None:
                line["status"], got = connection.send(unit.body)
                line["answered"], line["answer"] = time.monotonic_ns(), got.decode()
            else:
                connection.http.request("POST", "/query", unit.body, {"Authorization": connection.login, "Content-Type": "application/json"})
                time.sleep(hang_up)
                line["wrong"] = f"hung up after {hang_up:.4f} s"
                self.drop(which)
        except http.client.IncompleteRead as e:
            # The rows can stop with an error after them, and that says whether anything changed.
            line.update(answered=time.monotonic_ns(), answer=e.partial.decode(errors="replace"), wrong="cut off")
            self.drop(which)
        except GONE as e:
            line["wrong"] = f"{type(e).__name__}: {e}"
            self.drop(which)
            if isinstance(e, TimeoutError):
                self.recorder.problem(f"client {self.number}, unit {unit.number}: {e}")
        except AssertionError as e:  # Something about the answer itself that the format doesn't allow.
            line["wrong"] = str(e)
            self.recorder.problem(f"client {self.number}, unit {unit.number}: {e}")
            self.drop(which)
        line["server"] = self.place.server.starts
        self.recorder.write(**line)
        went, error = how_it_went(line["answer"])
        if unit.went not in ("whole", "settled"):
            unit.went, unit.error = went, error
            if went == "whole":
                self.workload.is_there(unit.wants)
        return went

    def both(self, first, second):
        """Sends two at the same moment, on two connections."""
        self.connect(0), self.connect(1)
        together, wrong = threading.Barrier(2), []

        def other():
            try:
                together.wait(PATIENCE)
                self.send(second, 1)
            except Exception as e:  # It has to fail in the client that asked for this.
                wrong.append(e)

        thread = threading.Thread(target=other, daemon=True)
        thread.start()
        together.wait(PATIENCE)
        self.send(first)
        thread.join()
        if wrong:
            raise wrong[0]

    def is_over(self, unit):
        return unit.went in ("whole", "settled") or bool(unit.error) and unit.error["code"] == "write_id_reused"

    def keep(self, *units):
        """Remembers the ones with an ID that still have no answer."""
        self.unanswered += [u for u in units if u.write_id and not self.is_over(u) and u not in self.unanswered]

    def play(self, unit, how):
        if how == "twice at once":
            self.both(unit, unit)
        elif how == "hang up":
            self.send(unit, hang_up=self.random.choice((0, 0.001, 0.003, 0.01)))
            if self.random.random() < 0.15:
                return  # It never asks again, so nobody will know.
            if self.random.random() < 0.6:
                self.send(unit)
        elif how == "something else at once":
            other = self.want(self.workload.other_contents(unit.wants, self.random), unit.write_id)
            self.both(*self.random.sample((unit, other), 2))
            self.keep(other)
        else:
            self.send(unit)
            if how == "again" and unit.went == "whole":
                for _ in range(self.random.choice((1, 1, 2))):
                    self.send(unit)
            elif how == "something else after" and unit.went == "whole":
                self.send(self.want(self.workload.other_contents(unit.wants, self.random), unit.write_id))
            elif how == "again later" and self.is_over(unit):
                self.answered.append(unit)
        self.keep(unit)

    def turn(self):
        wants = self.workload.choose(self.random)
        is_write = self.workload.is_write(wants)
        if "make" in wants:
            unit = self.want(wants, uuid7())
            self.play(unit, "once")
        elif is_write and self.random.random() < 0.5:
            self.play(self.want(wants, uuid7()), self.random.choices(list(PLAYS), PLAYS.values())[0])
        else:
            hang_up = self.random.choice((0, 0.002, 0.01)) if is_write and self.random.random() < 0.06 else None
            self.send(self.want(wants), hang_up=hang_up)

    def ask_again(self, how_many=4):
        """Everything that still has no answer, and some that had one before the server was started again."""
        waiting, self.unanswered = self.unanswered, []
        for unit in self.random.sample(waiting, len(waiting)):
            self.send(unit)
            self.keep(unit)
        for unit in self.random.sample(self.answered, min(how_many, len(self.answered))):
            self.send(unit)
        self.answered = self.answered[-40:]

    def run(self):
        try:
            server, turns = self.place.server.starts, 0
            while not self.place.over.is_set():
                if server != self.place.server.starts or turns % 25 == 24:
                    self.ask_again()
                    server = self.place.server.starts
                self.turn()
                turns += 1
            for _ in range(20):
                self.ask_again(0)
                if not self.unanswered:
                    break
                time.sleep(0.1)
            else:
                self.recorder.problem(f"{self.name} still has no answer for units {[u.number for u in self.unanswered]}, after 20 more tries each.")
        except Lost:
            pass  # That's a problem already.
        except Exception:  # A client that crashes mustn't look like one that found nothing.
            self.recorder.problem(f"{self.name} crashed:\n{traceback.format_exc()}")
        finally:
            self.drop(0), self.drop(1)


def record(program, name, path, given, seed):
    """One run against a real server, from an empty database to the last look at everything."""
    make, module = WORKLOADS[name]
    rng = random.Random(f"{seed}/{name}")
    kills = given.kills if given.kills is not None else round(given.seconds / 3.5)
    recorder = Recorder(path, workload=name, seed=seed, seconds=given.seconds, clients=given.clients, kills=kills, plug=given.plug, log_mb=given.log_mb, cache_mb=given.cache_mb)
    try:
        with set_up(program, given) as server:
            place, workload = Place(server, recorder), make()
            place.start()
            client = server.client(timeout=PATIENCE)
            client.ask(workload.structure)
            client.close()
            first = Someone(0, seed, place, workload, module)
            for wants in workload.set_up():
                first.send(first.want(wants, uuid7()))
            clients = [Someone(n, seed, place, workload, module) for n in range(1, given.clients + 1)]
            for c in clients:
                c.start()
            try:
                break_now_and_then(place, recorder, rng, given, kills)
            except BaseException:
                place.lose()
                raise
            place.over.set()
            for c in clients:
                c.join(PATIENCE * 4)
                if c.is_alive():
                    recorder.problem(f"{c.name} is still waiting, long after the end.")
            if place.is_lost:
                return
            # Whatever a client left behind has ended after this, so nobody else writes while everything is read once more.
            place.end("stopped", rng)
            place.start()
            for wants in workload.last_reads():
                if first.send(first.want(wants)) != "whole":
                    recorder.problem(f"The last look at {wants} got no whole answer.")
            first.drop(0)
            place.end("stopped", rng)
    except (Exception, SystemExit):
        recorder.problem(f"The run broke: {traceback.format_exc()}")
    finally:
        recorder.close()


def set_up(program, given):
    for tries in range(4):
        try:
            return Real(program, plug=given.plug, log_mb=given.log_mb, cache_mb=given.cache_mb)
        except subprocess.TimeoutExpired:  # The disk stalls now and then, and this has only a minute.
            print("  setting up took more than a minute, so it's trying again", flush=True)
    raise SystemExit("Setting up a server took more than a minute, four times.")


def break_now_and_then(place, recorder, rng, given, kills):
    """Ends the server at random moments, and starts it again, until the time is up."""
    server, until = place.server, time.monotonic() + given.seconds
    moments = sorted(time.monotonic() + rng.uniform(0.3, given.seconds) for _ in range(kills))
    while time.monotonic() < until:
        time.sleep(0.01)
        if not server.alive():
            recorder.write(what="server", did="ended", how="lost", server=server.starts, at=time.monotonic_ns())
            recorder.problem(f"The server ended by itself, with {server.process.returncode}:\n{server.log()[-2000:]}")
            return place.lose()
        place.watch_the_log()
        if not moments or time.monotonic() < moments[0]:
            continue
        moments.pop(0)
        hard = "unplugged" if given.plug else "killed"
        place.end("stopped" if rng.random() < 0.2 else hard, rng)
        while rng.random() < 0.3:
            place.began()
            time.sleep(rng.random() * 0.25)
            place.end(hard, rng)
        place.start()


def judge(history):
    """Checks one history, with nothing but what's in it. Gives back what it found."""
    found, module = Found(), WORKLOADS[history.settings["workload"]][1]
    for text in history.own_problems:
        found.problem(WRONG, "the run itself", text)
    units = make_units(history, found)
    allowed = {"write_id_reused", *history.settings.get("also", ())} | HEALTHY
    for unit in units.values():
        for t in unit.tries:
            if t.error and t.error["code"] not in allowed | module.may_be_refused_with(unit.wants):
                found.problem(WRONG, f"nobody expected {t.error['code']}", evidence(history, unit))
                break
    module.check(history, units, found)
    history.ids.judge(history, found)
    count_units(units, history, found)
    found.counts[MOVES] = sum(line.get("moves", 0) for line in history.servers)
    found.counts["MB in the data file"] = max((line.get("data", 0) for line in history.servers), default=0) >> 20
    return found


def enough(settings, found, needs):
    """A run that hardly did anything shows nothing, so it fails."""
    part = min(1, settings["seconds"] / 20)
    if settings.get("kills"):
        needs = {**needs, "ends": min(settings["kills"], 3)}
        found.counts["ends"] = max(0, sum(n for k, n in found.counts.items() if k.startswith("servers that were ")) - 2)
    # A server that's ended every half second doesn't live long enough to fill its log.
    if "log_mb" in settings and settings["seconds"] >= 2 * settings["kills"]:
        needs = {**needs, MOVES: 3}
    for what, least in needs.items():
        least = least if what == "ends" else max(1, round(least * part))
        if found.counts[what] < least:
            found.problem(TOO_LITTLE, what, f"This run had {found.counts[what]}, and fewer than {least} show nothing.")
    unknown, units = found.counts["units that nobody knows about"], found.counts["units"]
    if unknown > units / 5:
        found.problem(TOO_LITTLE, "answers", f"Nobody knows what happened to {unknown} of {units} units.")


def say(history, found, took):
    s, c = history.settings, found.counts
    print(f"{s['workload']}, seed {s['seed']}: {c['units']} transactions from {c['clients']} clients, in {c['tries']} tries. Checked in {took:.1f} s.")
    print("  " + ", ".join(f"{k}: {n}" for k, n in sorted(c.items()) if k not in ("units", "clients", "tries", "ends")), flush=True)
    found.show()


def read_and_judge(path):
    # Millions of small lists are made and all of them are kept, so looking for garbage takes a third of the time and finds none.
    gc.disable()
    try:
        history = History.read(path)
        return history, judge(history)
    finally:
        gc.enable()


def check_folder():
    return Path(os.environ.get("CHECK_FOLDER") or tempfile.mkdtemp(prefix="hemolith-histories-"))


def check_file(path):
    began = time.monotonic()
    history, found = read_and_judge(path)
    enough(history.settings, found, WORKLOADS[history.settings["workload"]][1].NEEDS)
    say(history, found, time.monotonic() - began)
    return found


def run(given, seed):
    """Records each workload in a process of its own, checks it, and gives back whether all was well."""
    names = [given.only] if given.only else list(WORKLOADS)
    if len(names) > 1:
        words = [sys.executable, __file__, "--program", given.program, "--seconds", str(given.seconds), "--clients", str(given.clients), "--seed", str(seed), "--log-mb", str(given.log_mb), "--cache-mb", str(given.cache_mb)]
        words += [*(["--kills", str(given.kills)] if given.kills is not None else []), *["--plug"] * given.plug, *["--keep"] * given.keep]
        parts = [subprocess.Popen([*words, "--only", name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for name in names]
        good = True
        for part in parts:
            print(part.communicate()[0], end="", flush=True)
            good &= part.returncode == 0
        return good
    path = check_folder() / f"history-{names[0]}-{seed}-{os.getpid()}.jsonl"
    record(given.program, names[0], path, given, seed)
    found = check_file(path)
    if found.problems or given.keep:
        print(f"  The history is in {path}")
    else:
        path.unlink()
    return not found.problems


def go_inside():
    """Starts this again in a network of its own."""
    os.environ[INSIDE] = "1"
    os.execvp("unshare", ["unshare", "--map-root-user", "--net", "sh", "-c", 'ip link set lo up && exec "$@"', "sh", sys.executable, *sys.argv])


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("command", nargs="?", default="run", choices=("run", "check", "postgres"))
    options.add_argument("file", nargs="?", help="a history, for check")
    options.add_argument("--program")
    options.add_argument("--only", choices=list(WORKLOADS))
    options.add_argument("--level", choices=history_postgres.LEVELS, help="only this one, for postgres")
    options.add_argument("--seconds", type=float, help="how long the clients go on, for each workload. 35 unless you say, or 8 for each level of Postgres.")
    options.add_argument("--clients", type=int, default=16)
    options.add_argument("--seed", type=int)
    options.add_argument("--kills", type=int, help="how many times the server is ended. About one every 3.5 seconds unless you say.")
    options.add_argument("--plug", action="store_true", help="a kill also takes what wasn't flushed")
    options.add_argument("--log-mb", type=int, default=1, help="how big the log gets before the server tidies up. 1, so that it often does.")
    options.add_argument("--cache-mb", type=int, default=8, help="the memory for busy pages. 8 is about as little as works.")
    options.add_argument("--rounds", type=int, default=1, help="do it this many times, each with the next seed")
    options.add_argument("--keep", action="store_true", help="keep the history even if nothing is wrong")
    given = options.parse_args()
    if given.command == "check":
        if not given.file:
            options.error("check needs a file")
        problems = check_file(given.file).problems
        if problems:
            sys.exit(f"{len(problems)} problems")
        print("An order fits, in real time too.")
        return
    if given.command == "postgres":
        seed = given.seed if given.seed is not None else random.randrange(10 ** 9)
        levels = [given.level] if given.level else history_postgres.LEVELS
        if not history_postgres.show(levels, given.clients, given.seconds or 8, seed, check_folder(), Recorder, read_and_judge, given.keep):
            sys.exit(f"The check didn't find what it had to, with seed {seed}")
        print("The check finds faults where Postgres has them, and none where it doesn't.")
        return
    given.seconds = given.seconds or 35
    if INSIDE not in os.environ:
        given.program or sys.argv.extend(["--program", str(build())])
        go_inside()
    seed = given.seed if given.seed is not None else random.randrange(10 ** 9)
    bad = [seed + i for i in range(given.rounds) if not run(given, seed + i)]
    if bad:
        sys.exit(f"Something was wrong with seed {', '.join(map(str, bad))}")
    print("An order fits, in real time too.")


if __name__ == "__main__":
    main()
