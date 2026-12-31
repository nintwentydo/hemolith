#!/usr/bin/env python3
"""Acts like many clients at once, writes down everything they send and hear, and works out whether any order of transactions fits it.

    python3 hemolith/program/checks/histories.py [--program HEMOLITH] [--only lists|ledger] [--seconds 35] [--clients 16] [--seed N]
                                                 [--kills N] [--plug] [--slow-ms N] [--restructure N] [--log-mb 1] [--cache-mb 8] [--rounds N] [--keep]
    python3 hemolith/program/checks/histories.py check FILE
    python3 hemolith/program/checks/histories.py postgres [--level LEVEL] [--seconds 8]

What has to be true is that transactions acted as if they ran one at a time, in an order that also fits real time: a write that was
answered before a read was sent is in that read. There are two verdicts, "no order fits" and "an order fits, but not in real time".
Nothing from Hemolith's own code is used to decide. history_order.py says what a history is. history_lists.py and history_ledger.py
say what the clients do and what's compared.

About half the writes have a write ID. Some of those are sent twice at the same moment, or again after hanging up, after a whole answer or
after a restart, or have their ID used for something else. Meanwhile the server is killed with SIGKILL, also while it's starting, and
sometimes stopped with SIGTERM. With --plug, a kill also takes any part of what wasn't flushed. --slow-ms makes every flush slower, so
that much more happens between a write and the moment it's safe.

Some of the ledger's changes are to its tables: two columns swap their names, and a third comes and goes. --restructure 8 makes that
about a third of them.

The server gets a small log and a small cache, so that it tidies up again and again beside the clients, and some rows are big, so that pages
have to come back from the disk. The output says how often the log went on to its other file, going by when the two files changed.

A run needs enough of everything to show anything, or it fails. If the disk is slow, the clients go on until they have that, for up to
three times as long, and the output says so.

A run that has a problem keeps its history, and prints where it is. `check` looks at one again, and needs no server for it. `postgres`
does workload 1 in Postgres, where the check has to find faults at the weaker levels and none at `serializable`.
It runs in a network of its own, because clients that hang up leave closed connections behind.
"""

import argparse
import collections
import contextlib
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
from history_order import CUT, HEALTHY, TOO_LITTLE, WRONG, Found, History, count_units, evidence, how_it_went, make_units
from real import WORKSPACE, BadEnd, Incomplete, Real, build, uuid7  # noqa: F401  (the tests want the workspace)

WORKLOADS = {"lists": (history_lists.Lists, history_lists), "ledger": (history_ledger.Ledger, history_ledger)}
GONE = (ConnectionError, http.client.HTTPException, Incomplete, TimeoutError, OSError)
INSIDE = "HEMOLITH_HISTORIES_INSIDE"
SLOW = "databases/"  # Where a flush is slow, with --slow-ms.
# How a write with an ID is sent, and how often.
PLAYS = {"once": 30, "twice at once": 15, "hang up": 15, "again": 12, "again later": 13, "something else at once": 7, "something else after": 8}
# How often a tidy-up started while the clients were busy, as far as anyone outside can tell.
MOVES = "times the log went on to its other file"
# What only the check can count, so a run doesn't wait for it. They grow with the rest.
NOT_COUNTED = {"units that overlapped an earlier one", "last looks at everything", "rows that went with their parent", "answers that say no ticket"}
CUT_SHORT, FROM_LATER = "endings while a server was starting", "repeats that a later server answered"
HARD = "kills and power cuts of a server that was up"
TIME_LIMIT = 30  # seconds. The server gives up on a request after that, and it should.
LONGEST = 3  # On a slow disk the clients go on for up to this many times as long, until the run has what it needs.
PATIENCE = 90  # seconds for one answer. This machine's disk has stalled for half a minute.


class Recorder:
    """The history, as it's written. Every client shares it."""

    def __init__(self, path, **settings):
        self.path, self.lock, self.units, self.lines = Path(path), threading.Lock(), 0, 0
        self.tally = collections.Counter()  # What the run has so far, by the names in NEEDS. The check counts it all again.
        self.problems = 0  # Those that nobody could write down count too. A full disk mustn't hide anything.
        self.extra, self.waited_for = 0, []  # How many seconds longer the clients went on, and what for.
        self.file = open(path, "w", encoding="utf-8")
        self.write(what="settings", at=time.monotonic_ns(), **settings)

    def write(self, **line):
        text = json.dumps(line, separators=(",", ":")) + "\n"
        with self.lock:
            try:
                self.file.write(text)
            except OSError:
                self.problems += 1
                raise
            self.lines += 1

    def next_unit(self):
        with self.lock:
            self.units += 1
            return self.units

    def count(self, unit, went, error, server):
        """What one try adds to what the run needs."""
        with self.lock:
            self.tally["tries with no whole answer"] += went == "maybe" and not error
            if error:
                self.tally["refused with " + error["code"]] += 1
                self.tally["claims refused"] += error["code"] == "unique_clash" and unit.went is None
            if went in ("whole", "settled"):
                self.tally["repeats that got the first answer again"] += unit.first_server is not None
                self.tally[FROM_LATER] += unit.first_server not in (None, server)
                if unit.first_server is None:
                    unit.first_server = server
                    if went == "whole":
                        self.tally["units that happened"] += 1
                        self.tally.update(unit.module.worth(unit.wants))

    def problem(self, text):
        with self.lock:
            self.problems += 1
        try:
            self.write(what="problem", at=time.monotonic_ns(), text=text)
        except OSError as e:
            print(f"PROBLEM  {text}\n         It isn't in the history: {e}", flush=True)

    def finish(self):
        """The last line. Without it, or with fewer lines before it, a history has lost its end."""
        self.write(what="finished", at=time.monotonic_ns(), lines=self.lines, extra=self.extra, waited_for=self.waited_for)

    def close(self):
        try:
            self.file.close()
        except OSError as e:  # The file is closed all the same, so this can't go in it.
            self.problems += 1
            print(f"PROBLEM  The history couldn't be written: {e}", flush=True)


class Lost(Exception):
    """The server has gone, and nobody will start it again."""


class Place:
    """The server as the clients know it: whether it's up, and how to reach it."""

    def __init__(self, server, recorder):
        self.server, self.recorder, self.up, self.over, self.is_lost = server, recorder, threading.Event(), threading.Event(), False
        self.is_ready = False  # whether this server got as far as being up
        self.took = 0.25  # how many seconds the last start took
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
            now, before = first < second, self.log_now
            self.log_now = now
            if before not in (None, now):
                self.moves += 1
                self.recorder.tally[MOVES] += 1

    def began(self):
        self.is_ready, self.moves = False, 0  # One that never gets to be up has no moves.
        self.server.begin()
        self.recorder.write(what="server", did="began", server=self.server.starts, at=time.monotonic_ns())

    def start(self, timeout=150):
        self.began()
        began = time.monotonic()
        until = began + timeout
        while not self.server.find_port():
            if time.monotonic() > until or not self.server.alive():
                raise RuntimeError(f"The server didn't start:\n{self.server.log()[-2000:]}")
            time.sleep(0.005)
        self.took = time.monotonic() - began
        self.recorder.write(what="server", did="up", server=self.server.starts, at=time.monotonic_ns())
        # Opening a database tidies up as well, and that isn't what's counted here.
        self.logs, self.log_now, self.moves = sorted(self.server.data.glob("databases/*/log[01]")), None, 0
        self.watch_the_log()
        self.is_ready = True
        self.up.set()

    def end(self, how, rng):
        """`how` is stopped, killed or unplugged. The time is taken once the process has surely gone."""
        self.up.clear()
        if not self.is_ready and self.server.find_port():  # It got there just now, before anyone looked.
            self.recorder.write(what="server", did="up", server=self.server.starts, at=time.monotonic_ns())
            self.is_ready = True
        was_there = self.server.alive()
        if how == "stopped":
            with contextlib.suppress(BadEnd):  # A wrong last line is a problem further down, with everything else that's wrong.
                self.server.stop(timeout=PATIENCE)
        elif how == "unplugged":
            self.server.pull_plug(rng)
        else:
            self.server.stop(signal.SIGKILL)
        self.recorder.write(what="server", did="ended", how=how, server=self.server.starts, at=time.monotonic_ns(), moves=self.moves, data=sum(f.stat().st_size for f in self.server.data.glob("databases/*/data")))
        # Without this, a server that fell over by itself just before would look like one that we ended.
        code = self.server.process.returncode
        if not was_there or how != "stopped" and code != -signal.SIGKILL:
            self.recorder.problem(f"The server was going to be {how}, and it ended by itself, with {code}:\n{self.server.log()[-2000:]}")
        elif how == "stopped" and (code != 0 or self.server.log().split("\n")[-2:] != ["Stopped", ""]):
            self.recorder.problem(f"SIGTERM ended the server with {code}: {self.server.log()[-300:]}")
        for line in self.server.odd_lines():
            self.recorder.problem(f"The server said: {line}")
        self.recorder.tally.update({"ends": 1, CUT_SHORT: not self.is_ready, HARD: self.is_ready and how != "stopped"})


class Wanted:
    """One transaction that a client wants, however often it's sent."""

    def __init__(self, recorder, workload, module, wants, write_id=None):
        self.number, self.wants, self.write_id, self.workload = recorder.next_unit(), wants, write_id, workload
        query, given = module.write_query(wants, self.number)
        self.body = json.dumps({"database": "shop", "query": query, "parameters": given, **({"write_id": write_id} if write_id else {})})
        self.copies, self.went, self.error, self.first_server, self.module = 0, None, None, None, module


class Timed:
    """Stands in front of a client's HTTP connection, and notes when a request starts to go out, and when the last byte of its answer is
    in. What the client does before and after isn't part of the request. With those in it, two that didn't overlap could look as if they did."""

    def __init__(self, inner):
        self.inner = inner
        inner.auto_open = False  # A new connection could be to another server, and `Someone.connect` has to know about that.
        self.forget()

    def forget(self):
        self.sent = self.answered = self.status = self.answer = None
        self.has_run_out, self.named = False, True  # An answer that never came has no name to look at.

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def patiently(self, do, *given):
        try:
            return do(*given)
        except TimeoutError:
            self.has_run_out = True  # Whatever else goes wrong on the way up, this one counts.
            raise

    def request(self, method, path, body, headers):
        self.asked, self.sent = headers.get("Hemolith-Request"), time.monotonic_ns()
        self.patiently(self.inner.request, method, path, body, headers)

    def getresponse(self):
        response = self.patiently(self.inner.getresponse)
        self.status, read = response.status, response.read
        # The client looks at this too, but only once it has a whole answer. One that's cut off can be anyone's as well.
        self.named = response.headers.get_all("Hemolith-Request") == [self.asked]

        def read_it():
            try:
                self.answer = self.patiently(read)
            except http.client.IncompleteRead as e:
                self.answer = e.partial
                raise
            finally:
                self.answered = None if self.answer is None else time.monotonic_ns()
            return self.answer

        response.read = read_it
        return response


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
        until = time.monotonic() + PATIENCE * 2
        while self.connections[which] is None or self.connections[which].http.sock is None or self.connections[which].number != self.place.server.starts:
            self.drop(which)
            if time.monotonic() > until or not self.place.up.wait(PATIENCE * 2):
                raise RuntimeError(f"Nobody could connect to the server for {PATIENCE * 2} s.")
            if self.place.is_lost:
                raise Lost
            number, connection = self.place.server.starts, self.place.server.client(timeout=PATIENCE)
            connection.number, connection.http = number, Timed(connection.http)
            try:
                connection.http.connect()
            except OSError:
                time.sleep(0.005)
                continue
            # The next server can get the same port. So this is only surely a connection to that one if it's still up now, and the loop then
            # sees whether it's still the same one.
            if self.place.up.is_set():
                self.connections[which] = connection
            else:
                connection.close()
        return self.connections[which]

    def drop(self, which):
        if self.connections[which] is not None:
            self.connections[which].close()
            self.connections[which] = None

    def send(self, unit, which=0, hang_up=None):
        """Sends it once, and writes down what came back. With `hang_up`, it leaves after that many seconds without reading anything."""
        connection = self.connect(which)
        copy, unit.copies = unit.copies, unit.copies + 1
        line = {"what": "try", "unit": unit.number, "client": self.number, "copy": copy, "wants": unit.wants, "body": unit.body, "write_id": unit.write_id, "server": connection.number, "wrong": None}
        connection.http.forget()
        try:
            if hang_up is None:
                connection.send(unit.body)
            else:
                connection.http.request("POST", "/query", unit.body, {"Authorization": connection.login, "Content-Type": "application/json"})
                time.sleep(hang_up)
                line["wrong"] = f"hung up after {hang_up:.4f} s"
                self.drop(which)
        except http.client.IncompleteRead:
            line["wrong"] = CUT  # The rows can stop with an error after them, and that says whether anything changed.
            self.drop(which)
        except GONE as e:
            line["wrong"] = f"{type(e).__name__}: {e}"
            self.drop(which)
        except AssertionError as e:  # Something about the answer itself that the format doesn't allow.
            line["wrong"] = str(e)
            self.recorder.problem(f"client {self.number}, unit {unit.number}: {e}")
            self.drop(which)
        finally:
            went = connection.http
            if went.has_run_out:
                self.recorder.problem(f"client {self.number}, unit {unit.number}: it ran out of time. {line['wrong']}")
            if went.sent is not None:
                line.update(sent=went.sent, answered=went.answered, status=went.status, named=went.named, answer=None if went.answer is None else went.answer.decode(errors="replace"))
                self.recorder.write(**line)
        went, error = how_it_went(line.get("answer"), line["wrong"] == CUT, connection.http.named)
        self.recorder.count(unit, went, error, connection.number)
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
            except BaseException as e:  # It has to fail in the client that asked for this.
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
            self.recorder.write(what="client", did="finished", client=self.number, at=time.monotonic_ns())
        except Lost:
            pass  # That's a problem already.
        except BaseException:  # A client that stops mustn't look like one that found nothing, whatever stopped it.
            self.recorder.problem(f"{self.name} crashed:\n{traceback.format_exc()}")
        finally:
            self.drop(0), self.drop(1)


def record(program, name, path, given, seed):
    """One run against a real server, from an empty database to the last look at everything. Gives back how many problems it had."""
    make, module = WORKLOADS[name]
    rng = random.Random(f"{seed}/{name}")
    kills = given.kills if given.kills is not None else round(given.seconds / 3.5)
    settings = {"workload": name, "seed": seed, "seconds": given.seconds, "clients": given.clients, "kills": kills, "plug": given.plug, "slow_ms": given.slow_ms, "restructure": given.restructure, "log_mb": given.log_mb, "cache_mb": given.cache_mb}
    recorder = Recorder(path, **settings)
    try:
        with set_up(program, given) as server:
            place, workload = Place(server, recorder), make(given.restructure) if name == "ledger" else make()
            place.start()
            client = server.client(timeout=PATIENCE)
            client.ask(workload.structure)
            client.close()
            first = Someone(0, seed, place, workload, module)
            for wants in workload.set_up():
                if first.send(first.want(wants, uuid7())) != "whole":
                    raise RuntimeError(f"Setting up got no whole answer for {wants}.")
            clients = [Someone(n, seed, place, workload, module) for n in range(1, given.clients + 1)]
            for c in clients:
                c.start()
            try:
                break_now_and_then(place, recorder, rng, given, kills, needs_of(settings, module.NEEDS))
            except BaseException:
                place.lose()
                raise
            place.over.set()
            for c in clients:
                c.join(PATIENCE * 4)
                if c.is_alive():
                    recorder.problem(f"{c.name} is still waiting, long after the end.")
            if place.is_lost:
                return recorder.problems
            # Whatever a client left behind has ended after this, so nobody else writes while everything is read once more.
            place.end("stopped", rng)
            place.start()
            for wants in workload.last_reads():
                if first.send(first.want(wants)) != "whole":
                    recorder.problem(f"The last look at {wants} got no whole answer.")
            first.drop(0)
            place.end("stopped", rng)
            recorder.finish()
    except (Exception, SystemExit):
        recorder.problem(f"The run broke: {traceback.format_exc()}")
    finally:
        recorder.close()
    return recorder.problems


def set_up(program, given):
    for tries in range(4):
        try:
            server = Real(program, plug=given.plug, slow=(given.slow_ms, SLOW) if given.slow_ms and not given.plug else None, log_mb=given.log_mb, cache_mb=given.cache_mb)
            if given.slow_ms and given.plug:  # Real only does one of the two by itself.
                server.env["PLUG_SLOW"] = f"{given.slow_ms} {server.data}/{SLOW}"
            return server
        except subprocess.TimeoutExpired:  # The disk stalls now and then, and this has only a minute.
            print("  setting up took more than a minute, so it's trying again", flush=True)
    raise SystemExit("Setting up a server took more than a minute, four times.")


def break_now_and_then(place, recorder, rng, given, kills, needs):
    """Ends the server at random moments, and starts it again, until the time is up and the run has what it needs, as far as that can be
    counted on the way. The recorder keeps how many seconds longer that took, and what for."""
    server, began, since, had_hard = place.server, time.monotonic(), 0, False
    until, longest, now = began + given.seconds, began + given.seconds * LONGEST, began
    moments = sorted(began + rng.uniform(0.3, given.seconds) for _ in range(kills))
    waited_for = set()
    while True:
        if now >= until:
            missing = {what for what in needs.keys() - NOT_COUNTED if recorder.tally[what] < needs[what]}
            if not missing or now >= longest:
                break
            waited_for |= missing
        time.sleep(0.01)
        now = time.monotonic()
        if not server.alive():
            recorder.write(what="server", did="ended", how="lost", server=server.starts, at=time.monotonic_ns())
            recorder.problem(f"The server ended by itself, with {server.process.returncode}:\n{server.log()[-2000:]}")
            place.lose()
            break
        place.watch_the_log()
        if kills and not moments and now > until:
            moments = [now + rng.uniform(0.5, 1.5) * given.seconds / kills]
        # In the extra time, a server lives until it has filled its log once, or else none of them might.
        if not moments or now < moments[0] or now > until and MOVES in needs and not place.moves and now < moments[0] + given.seconds:
            continue
        moments.pop(0)
        hard = "unplugged" if given.plug else "killed"
        place.end("stopped" if had_hard and rng.random() < 0.2 else hard, rng)  # The first is a hard one, so that every run has one.
        had_hard = True
        since += 1
        while rng.random() < 0.3 or since == 4:  # At least once in four, so that a run surely has some.
            since = 0
            place.began()
            time.sleep(rng.random() * min(place.took, 3))  # Anywhere in what it does first, going by the last one.
            place.end(hard, rng)
        place.start()
    if waited_for:
        recorder.extra, recorder.waited_for = now - until, sorted(waited_for)


def judge(history):
    """Checks one history, with nothing but what's in it. Gives back what it found."""
    found, module = Found(), WORKLOADS[history.settings["workload"]][1]
    for text in history.own_problems:
        found.problem(WRONG, "the run itself", text)
    units = make_units(history, found)
    allowed = {"write_id_reused", *history.settings.get("also", ())} | HEALTHY
    for unit in units.values():
        for t in unit.tries:
            if t.error and t.error["code"] == "out_of_time" and t.answered - t.sent >= (TIME_LIMIT - 1) * 1_000_000_000:
                continue  # The disk can stall for that long.
            if t.error and t.error["code"] not in allowed | module.may_be_refused_with(unit.wants):
                found.problem(WRONG, f"nobody expected {t.error['code']}", evidence(history, unit))
                break
    module.check(history, units, found)
    history.ids.judge(history, found)
    count_units(units, history, found)
    found.counts[MOVES] = sum(line.get("moves", 0) for line in history.servers)
    up = {line["server"] for line in history.servers if line["did"] == "up"}
    found.counts[CUT_SHORT] = sum(line["did"] == "ended" and line["server"] not in up for line in history.servers)
    found.counts[HARD] = sum(line["did"] == "ended" and line["server"] in up and line["how"] in ("killed", "unplugged") for line in history.servers)
    found.counts[FROM_LATER] = sum(sum(t.went in ("whole", "settled") for t in u.tries) - sum(t.went in ("whole", "settled") and t.server == u.first_server for t in u.tries) for u in units.values() if u.is_final)
    found.counts["MB in the data file"] = max((line.get("data", 0) for line in history.servers), default=0) >> 20
    return found


def is_whole(history, found):
    """Whether this is all of a run that got to its end, with everyone who was in it. A recording that was cut short can look fine."""
    said = history.finish["lines"] if history.finish else None
    if said != history.lines - 1:
        found.problem(TOO_LITTLE, "the recording", f"It says that it has {said} lines before the last one, and it has {history.lines - 1}." if said else "It has no last line that says that the run finished.")
    wanted = set(range(1, history.settings.get("clients", 0) + 1))
    if wanted - history.finished:
        found.problem(TOO_LITTLE, "clients that finished", f"Clients {sorted(wanted - history.finished)} never said that they did.")
    if wanted - found.busy:
        found.problem(TOO_LITTLE, "clients that did something", f"Nothing that clients {sorted(wanted - found.busy)} wanted has happened.")


def needs_of(settings, needs):
    """How much of everything a run with these settings needs. A run that hardly did anything shows nothing."""
    if "level" in settings:  # From Postgres, which gets no write IDs, walks or kills.
        return history_postgres.LEAST
    part, kills = min(1, settings["seconds"] / 20), settings.get("kills", 0)
    needs = {what: max(1, round(least * part)) for what, least in needs.items()}
    if kills:
        needs.update({"ends": min(kills, 3), HARD: 1})
    if kills >= 8:
        needs.update({CUT_SHORT: 2, FROM_LATER: 5})
    # A server that's ended every half second doesn't live long enough to fill its log.
    if "log_mb" in settings and settings["seconds"] >= 2 * kills:
        needs[MOVES] = max(1, round(3 * part))
    return needs


def enough(settings, found, needs):
    """Whether the run had what it needs."""
    if settings.get("kills"):
        found.counts["ends"] = max(0, sum(n for k, n in found.counts.items() if k.startswith("servers that were ")) - 2)
    for what, least in needs_of(settings, needs).items():
        if found.counts[what] < least:
            found.problem(TOO_LITTLE, what, f"This run had {found.counts[what]}, and fewer than {least} show nothing.")
    unknown, units = found.counts["units that nobody knows about"], found.counts["units"]
    if unknown > units / 5:
        found.problem(TOO_LITTLE, "answers", f"Nobody knows what happened to {unknown} of {units} units.")


def say(history, found, took):
    s, c = history.settings, found.counts
    print(f"{s['workload']}, seed {s['seed']}: {c['units']} transactions from {c['clients']} clients, in {c['tries']} tries. Checked in {took:.1f} s.")
    if extra := (history.finish or {}).get("extra"):
        waited_for = ", ".join(history.finish.get("waited_for", ["not written down"]))
        print(f"  The clients went on for {extra:.0f} s after their {s['seconds']:g} s, until the run had enough of these: {waited_for}. Was the disk busy?")
    print("  " + ", ".join(f"{k}: {n}" for k, n in sorted(c.items()) if k not in ("units", "clients", "tries", "ends")), flush=True)
    found.show()


def read_and_judge(path):
    # Millions of small lists are made and all of them are kept, so looking for garbage takes a third of the time and finds none.
    gc.disable()
    try:
        history = History.read(path)
        found = judge(history)
        is_whole(history, found)
        return history, found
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
        words = [sys.executable, __file__, "--program", given.program, "--seconds", str(given.seconds), "--clients", str(given.clients), "--seed", str(seed), "--log-mb", str(given.log_mb), "--cache-mb", str(given.cache_mb), "--slow-ms", str(given.slow_ms), "--restructure", str(given.restructure)]
        words += [*(["--kills", str(given.kills)] if given.kills is not None else []), *["--plug"] * given.plug, *["--keep"] * given.keep]
        parts = [subprocess.Popen([*words, "--only", name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for name in names]
        good = True
        for part in parts:
            print(part.communicate()[0], end="", flush=True)
            good &= part.returncode == 0
        return good
    path = check_folder() / f"history-{names[0]}-{seed}-{os.getpid()}.jsonl"
    problems = record(given.program, names[0], path, given, seed)
    found = check_file(path)
    if problems and not found.problems:
        print(f"PROBLEM  The recorder had {problems} problems, and the history doesn't say so. Was the disk full?", flush=True)
    if problems or found.problems or given.keep:
        print(f"  The history is in {path}")
    else:
        path.unlink()
    return not problems and not found.problems


def go_inside():
    """Starts this again in a network of its own."""
    os.environ[INSIDE] = "1"
    os.execvp("unshare", ["unshare", "--map-root-user", "--net", "sh", "-c", 'ip link set lo up && exec "$@"', "sh", sys.executable, *sys.argv])


def at_least(kind, words, is_right):
    def read(text):
        value = kind(text)
        if not is_right(value) or value == float("inf"):
            raise argparse.ArgumentTypeError(f"{text} isn't {words}")
        return value

    read.__name__ = kind.__name__  # for argparse's own complaints
    return read


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("command", nargs="?", default="run", choices=("run", "check", "postgres"))
    options.add_argument("file", nargs="?", help="a history, for check")
    options.add_argument("--program")
    options.add_argument("--only", choices=list(WORKLOADS))
    options.add_argument("--level", choices=history_postgres.LEVELS, help="only this one, for postgres")
    whole, some = at_least(int, "above 0", lambda n: n > 0), at_least(float, "above 0", lambda n: n > 0)
    options.add_argument("--seconds", type=some, help="how long the clients go on, for each workload. 35 unless you say, or 8 for each level of Postgres. A slow disk can make it three times as long.")
    options.add_argument("--clients", type=whole, default=16)
    options.add_argument("--seed", type=int)
    options.add_argument("--kills", type=at_least(int, "0 or more", lambda n: n >= 0), help="how many times the server is ended. About one every 3.5 seconds unless you say.")
    options.add_argument("--plug", action="store_true", help="a kill also takes what wasn't flushed")
    options.add_argument("--slow-ms", type=at_least(int, "0 or more", lambda n: n >= 0), default=0, help="how much longer each flush takes")
    options.add_argument("--restructure", type=whole, default=1, help="how many times more often than usual the ledger's tables change")
    options.add_argument("--log-mb", type=whole, default=1, help="how big the log gets before the server tidies up. 1, so that it often does.")
    options.add_argument("--cache-mb", type=whole, default=8, help="the memory for busy pages. 8 is about as little as works.")
    options.add_argument("--rounds", type=whole, default=1, help="do it this many times, each with the next seed")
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
