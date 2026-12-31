#!/usr/bin/env python3
"""Sends the same bytes to two builds of the server, and compares everything that comes back, byte for byte and header for header.

    python3 hemolith/program/checks/same_answers.py --before OLD [--program NEW] [--only questions|hostile|raw|long] [--file WORDS] [--seconds 40] [--seed N]

It's for a change that shouldn't change any answer.

  questions  Every conformance question, with what it takes to set up and to look at the tables afterwards.
  hostile    The requests from hostile.py: good ones with letters missing, huge numbers, odd parameters and damaged bytes.
  raw        The attacks from the server's own checks that are only bytes: broken HTTP, wrong logins, web pages, several requests in one
             packet, chunks. Each also goes out cut in two, and cut short.
  long       Answers that go out in pieces, with the pieces as small as they can be and at their usual size. Only time or a stop cuts
             one of those short, and neither comes at the same moment twice, so that isn't here.

The two servers start with the same users and passwords. Only these may differ: the `Date` header, a time close to now, a new password,
and an ID that a server made up. Each such ID stands for one of the other server's from then on, and a request that has it gets the other one there.

A request that ran out of time on one of them, or that found one too busy, says nothing about the build. Those are counted.
"""

import argparse
import datetime
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import hostile
import over_http
import questions
from real import WORKSPACE, Client, Real, build

import attack  # the server's own checks, which `real` puts within reach
from client import basic, check_marks, check_status

ID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TIME = re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")
BY_CHANCE = (b'"code":"out_of_time"', b'"code":"too_busy"', b'"code":"structure_busy"', b'"code":"memory_busy"')

MANAGING = b'"code":"management_busy"'


class Compared:
    """What has been compared, and what was different."""

    def __init__(self, path):
        self.path, self.lock, self.same_ids, self.back, self.done, self.chance = Path(path), threading.Lock(), {}, {}, 0, 0
        self.in_pieces, self.is_over = 0, False

    def for_new(self, sent):
        """The bytes for the new build, with its own IDs in them."""
        with self.lock:
            return ID.sub(lambda m: self.same_ids.get(m[0], m[0]), sent)

    def look(self, sent, old, new):
        with self.lock:
            if self.is_over:
                return
            self.done += 1
            if old == new:
                return
            why = self.differ(old, new)
            if why and any(code in answer for code in BY_CHANCE for answer in (old, new)):
                self.chance += 1
            elif why:
                with self.path.open("a") as f:
                    f.write(json.dumps([why, repr(sent[:1500]), repr(old[:1500]), repr(new[:1500])]) + "\n")

    def differ(self, old, new):
        now, parts = datetime.datetime.now(datetime.timezone.utc), []
        for answer in (old, new):
            answer = re.sub(rb"\r\nDate: [A-Z][a-z]{2}, \d\d [A-Z][a-z]{2} \d{4} \d\d:\d\d:\d\d GMT\r\n", b"\r\nDate: .\r\n", answer)
            answer = re.sub(rb'"password":"\w{32}"', b'"password":"."', answer)
            near = lambda m: b"NOW" if abs(datetime.datetime.fromisoformat(m[0].decode().replace("Z", "+00:00")) - now).total_seconds() < 3600 else m[0]
            try:
                timed = TIME.sub(near, answer)
            except ValueError:
                timed = answer
            if timed != answer:
                timed = re.sub(rb"\r\nContent-Length: \d+", b"\r\nContent-Length: .", timed)
            parts.append((ID.split(timed), ID.findall(timed)))
        if parts[0][0] != parts[1][0]:
            return "the answers differ"
        for a, b in zip(parts[0][1], parts[1][1]):
            if self.same_ids.get(a, a) == b and self.back.get(b, b) == a:
                continue
            if a in self.same_ids or b in self.back:
                return "an ID stands for two"
            self.same_ids[a], self.back[b] = b, a
        return ""


def read_answer(s):
    """One whole answer as bytes, or as much as came."""
    got = b""
    while b"\r\n\r\n" not in got:
        if not (piece := s.recv(65536)):
            return got
        got += piece
    head = got[:got.index(b"\r\n\r\n") + 4]
    length = re.search(rb"\r\nContent-Length: (\d+)\r\n", head)
    while len(got) < len(head) + int(length[1]) if length else not got.endswith(b"\r\n0\r\n\r\n"):
        if not (piece := s.recv(1 << 20)):
            return got
        got += piece
    return got


class Both(Client):
    """A client of two servers. Whoever uses it gets the old build's answer."""

    def __init__(self, twins, name, timeout):
        super().__init__(twins.old.port, name, twins.old.passwords[name], timeout)
        self.twins, self.timeout, self.open = twins, timeout, None

    def post(self, path, body, **headers):
        body = body.encode() if isinstance(body, str) else bytes(body)
        # A limit that one of them could just miss would only show how busy the machine is.
        body = re.sub(rb'"time_limit_ms": (1|3000)\b', b'"time_limit_ms": 60000', body)
        name = "".join(random.choices("abcXYZ019-", k=random.randint(1, 64)))
        head = f"POST {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: {self.login}\r\nContent-Type: application/json\r\nHemolith-Request: {name}\r\nContent-Length: ".encode()
        sent = [head + b"%d\r\n\r\n" % len(b) + b for b in (body, self.twins.compared.for_new(body))]
        if not self.open:
            self.open = [socket.create_connection(("127.0.0.1", server.port), self.timeout) for server in (self.twins.old, self.twins.new)]
        for s, data in zip(self.open, sent):
            s.sendall(data)
        old, new = (read_answer(s) for s in self.open)
        # Only one of them may have been busy with another change to its users or databases. Nothing happened there, so it's asked again.
        while (MANAGING in old) != (MANAGING in new):
            time.sleep(0.01)
            at = 0 if MANAGING in old else 1
            self.open[at].sendall(sent[at])
            again = read_answer(self.open[at])
            old, new = (again, new) if at == 0 else (old, again)
        self.twins.compared.look(sent[0], old, new)
        if b"\r\nConnection: close\r\n" in old or not old or not new or b"\r\nConnection: close\r\n" in new:
            self.close()
        first, _, got = old.partition(b"\r\n\r\n")
        if b"\r\nTransfer-Encoding: chunked" in first:
            got, _ = attack.read_chunks(got)
        status, again = int(first.split()[1]), re.search(rb"\r\nRetry-After: (\d+)", first)
        check_marks(got, body)
        check_status(status, again and again[1], got)
        return status, got

    def close(self):
        for s in self.open or ():
            s.close()
        self.open = None


class Twins:
    """The same server twice, as far as anyone can tell: the same users, passwords and databases, and a build of its own for each."""

    def __init__(self, new, databases=("shop",), before=None, compared=None, **settings):
        self.compared, self.old = compared, Real(before, databases, **settings)
        compared.is_over = False
        self.copy = Path(tempfile.mkdtemp(prefix="hemolith-twin-", dir=os.environ.get("CHECK_FOLDER"))).resolve()
        shutil.copytree(self.old.folder, self.copy, dirs_exist_ok=True)
        self.new = Real(new, there=(self.copy, self.old.passwords), **settings)

    def start(self):
        self.old.start()
        self.new.start()

    def client(self, name="ann", timeout=60):
        return Both(self, name, timeout)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        # They stop one after the other, and an answer from between the two would say nothing.
        with self.compared.lock:
            self.compared.is_over = True
        for server in (self.old, self.new):
            server.__exit__()
        shutil.rmtree(self.copy, ignore_errors=True)


def by_questions(given, compared):
    """Lets the runner ask one file of questions. It starts this script again as its way to the server."""
    target = [sys.executable, __file__, "--program", given.program, "--before", given.before, "--adapter", str(compared.path)]
    with tempfile.NamedTemporaryFile("w", suffix=".json", dir=os.environ.get("CHECK_FOLDER")) as f:
        json.dump(json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text()) | questions.OVER_HTTP, f)
        f.flush()
        subprocess.run([sys.executable, WORKSPACE / "conformance/run.py", "--file", given.here, "--target", " ".join(map(str, target)), "--codes", f.name, "--timeout", "120"], capture_output=True)
    counts = Path(f"{compared.path}.count")
    if counts.exists():
        compared.done, compared.chance = json.loads(counts.read_text())


def as_adapter(given):
    """Does what over_http.py does, with two servers instead of one."""
    compared = Compared(given.adapter)
    over_http.Real = lambda program, databases, **settings: Twins(program, databases, before=given.before, compared=compared, **settings)
    sys.argv = [sys.argv[0], "--program", given.program]
    look = compared.look

    def look_and_count(*answers):
        look(*answers)
        Path(f"{given.adapter}.count").write_text(json.dumps([compared.done, compared.chance]))
    compared.look = look_and_count
    over_http.main()


def by_hostile(given, compared):
    counts, wrong = {}, []
    with Twins(given.program, (), before=given.before, compared=compared, cache_mb=8) as twins:
        twins.start()
        until = time.monotonic() + given.seconds
        threads = [threading.Thread(target=hostile.hammer, args=(twins, given, n, until, hostile.collections.Counter(), threading.Lock(), wrong)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    for what in wrong:
        with compared.path.open("a") as f:
            f.write(json.dumps([f"hostile.py stopped: {what[:2000]}"]) + "\n")


def by_raw(given, compared):
    def ask(port, pieces, is_cut):
        """Everything that comes back until the server closes, or has been quiet for a while."""
        s, got = attack.connect(port, 10), b""

        def send():
            try:
                for piece in pieces:
                    s.sendall(piece)
                    time.sleep(0.01)
            except OSError:
                pass  # It can answer and close before all of it has gone out.
        threading.Thread(target=send, daemon=True).start()
        try:
            while True:
                s.settimeout(10 if not got and not is_cut else 0.4)
                if not (piece := s.recv(65536)):
                    return got + b"(closed)"
                got += piece
        except socket.timeout:
            return got + b"(quiet)"
        except ConnectionError:
            return got + b"(reset)"
        finally:
            s.close()

    with Twins(given.program, before=given.before, compared=compared, running=16) as twins:
        twins.start()
        jobs, rng = [], random.Random(given.seed)
        for what, data, _ in attack.one_shot_attacks(basic("ann", twins.old.passwords["ann"]).encode()):
            # What the stand-in knows isn't a query here, and what it's refused with is an answer like any other.
            jobs.append((what, [data], False))
            at = rng.randrange(1, len(data))
            jobs += [(f"{what}, in two pieces", [data[:at], data[at:]], False), (f"{what}, cut short", [data[:at]], True)]

        def one(job):
            what, pieces, is_cut = job
            old, new = ask(twins.old.port, pieces, is_cut), ask(twins.new.port, pieces, is_cut)
            # How a connection ends after its last answer can depend on what was still on its way.
            compared.look(f"{what}: ".encode() + b"".join(pieces)[:1000], re.sub(rb"\((closed|reset)\)$", b"(over)", old), re.sub(rb"\((closed|reset)\)$", b"(over)", new))
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, jobs))


def by_long(given, compared):
    odd = ["plain", 'a "quote" and \\ and \n', "\u0000\u001f\u007f", "é 🚢 \u2028\u202e", "", "long " * 60]
    for sizes in ({"first_piece_bytes": 1, "piece_bytes": 1}, {}):
        with Twins(given.program, before=given.before, compared=compared, **sizes) as twins:
            twins.start()
            client = twins.client()
            client.ask("create table Long (n int, note text)")
            for at in range(0, 4000, 500):
                client.ask(";".join(f"insert into Long set n = {n}, note = $p{n % len(odd)}" for n in range(at, at + 500)), {f"p{i}": text for i, text in enumerate(odd)})
            wanted = [f"select n, note from Long as a where n < {most} order by n{way}" for most in (0, 1, 2, 90, 1000, 4000) for way in ("", " desc")]
            # In these, one row late in the answer is too big for an int.
            wanted += [f"select n + {2**63 - 1 - at} as big, note from Long" for at in (0, 700, 3998)]
            for query, more in [(q, m) for q in wanted for m in ({}, {"row_limit": 900}, {"row_limit": 3600})]:
                body = json.dumps({"database": "shop", "query": query, **more}).encode()
                sent = b"POST /query HTTP/1.1\r\nHost: localhost\r\nAuthorization: %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % (client.login.encode(), len(body)) + body
                answers = []
                for server in (twins.old, twins.new):
                    with socket.create_connection(("127.0.0.1", server.port), 60) as s:
                        s.sendall(sent)
                        answers.append(read_answer(s))
                compared.look(sent, *answers)
                compared.in_pieces += b"\r\nTransfer-Encoding: chunked\r\n" in answers[0]
    if compared.in_pieces < 12:
        with compared.path.open("a") as f:
            f.write(json.dumps([f"only {compared.in_pieces} answers came in pieces"]) + "\n")


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--before", required=True, help="the build to compare with")
    options.add_argument("--program")
    options.add_argument("--only", default="", help="questions, hostile, raw or long")
    options.add_argument("--file", default="", help="only the questions in files with this in their name")
    options.add_argument("--at-once", type=int, default=4)
    options.add_argument("--seconds", type=float, default=40, help="how long to send hostile requests")
    options.add_argument("--seed", type=int, default=random.randrange(1_000_000))
    options.add_argument("--adapter", help=argparse.SUPPRESS)
    given = options.parse_args()
    given.before = str(Path(given.before).resolve())
    given.program = str(Path(given.program or build()).resolve())
    if given.adapter:
        return as_adapter(given)
    jobs = [(name, act, None) for name, act in (("raw", by_raw), ("hostile", by_hostile), ("long", by_long)) if given.only in name]
    if given.only in "questions":
        files = sorted((WORKSPACE / "conformance/questions").glob(f"*{given.file}*.txt"), key=lambda f: -f.stat().st_size)
        jobs += [("questions", by_questions, f.stem) for f in files]
    print(f"seed {given.seed}", flush=True)
    done, wrong = {}, 0
    with tempfile.TemporaryDirectory(prefix="hemolith-same-", dir=os.environ.get("CHECK_FOLDER")) as folder, ThreadPoolExecutor(given.at_once) as pool:
        def run(at, job):
            name, act, file = job
            compared = Compared(Path(folder) / f"differences-{at}")
            act(argparse.Namespace(**{**vars(given), "here": file}), compared)
            found = [json.loads(line) for line in compared.path.read_text().splitlines()] if compared.path.exists() else []
            return name, file, compared.done, compared.chance, found
        for part in [pool.submit(run, *job) for job in enumerate(jobs)]:
            name, file, count, chance, found = part.result()
            if not count:
                found.append([f"nothing was compared for {name} {file or ''}"])
            before = done.get(name, (0, 0))
            done[name] = before[0] + count, before[1] + chance
            wrong += len(found)
            for why, *rest in found[:3]:
                print(f"PROBLEM  {name} {file or ''}: {why}\n" + "\n".join(f"    {what}: {text}" for what, text in zip(("sent", "old", "new"), rest)), flush=True)
    for name, (count, chance) in done.items():
        print(f"{name}: {count} answers compared, and {chance} of them differ because one ran out of time or was too busy")
    if wrong or not done:
        sys.exit(f"{wrong} differences")
    print("Every answer is the same.")


if __name__ == "__main__":
    main()
