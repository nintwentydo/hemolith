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

The two servers start with the same users and passwords. Only these may differ, and only if no request had them in it:

  - The `Date` header, and a time in an answer. Both have to be close to now.
  - A new password: 32 letters and digits in a good reply to `/manage`, where the reply has its password.
  - An ID that a server made up: a UUIDv7 with a time close to now. Each stands for one of the other server's from then on, and a request
    that has it gets the other one there.

A request that ran out of time on one of them, or that found one too busy, says nothing about the build. Those are counted, and there can't
be many. Only the reply's own error counts, not a row that looks like one.

`try_same_answers.py` tries this script itself.
"""

import argparse
import datetime
import json
import os
import random
import re
import shlex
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
import questions  # and with it, conformance/ is within reach
from real import WORKSPACE, Client, Real, build

import attack  # the server's own checks, which `real` puts within reach
import conformance.run
from client import basic, check_marks, check_status

ID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TIME = re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")
DATE = re.compile(rb"\r\nDate: ([^\r]*)\r\n")
LENGTH = re.compile(rb"\r\nContent-Length: (\d+)\r\n")
NEW_PASSWORD = re.compile(rb'\{"password":"[A-Za-z0-9]{32}","complete":true\}')
CLOSE = 3600  # seconds from now
BY_CHANCE = {"out_of_time", "too_busy", "structure_busy", "memory_busy"}
MANAGING = {"management_busy"}
NO_ANSWER = "NO ANSWER: "


def is_close(when):
    return abs(when.timestamp() - time.time()) < CLOSE


def is_new_date(text):
    """Whether a `Date` header is written as it should be, and is about now."""
    try:
        when = datetime.datetime.strptime(text.decode(), "%a, %d %b %Y %H:%M:%S GMT").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return False
    return is_close(when) and when.strftime("%a, %d %b %Y %H:%M:%S GMT").encode() == text


def is_new_time(text):
    try:
        return is_close(datetime.datetime.fromisoformat(text.decode().replace("Z", "+00:00")))
    except ValueError:
        return False


def is_new_id(text):
    """Whether it's a UUIDv7 from about now."""
    return text[14:15] == b"7" and text[19:20] in b"89ab" and abs(int(text[:8] + text[9:13], 16) / 1000 - time.time()) < CLOSE


def replies(got):
    """Each reply in these bytes, as its headers and its body. The body is as it was sent, so it can have the sizes of its chunks in it."""
    while got:
        head, end, rest = got.partition(b"\r\n\r\n")
        length = LENGTH.search(head + b"\r\n")
        if b"\r\nTransfer-Encoding: chunked" in head:
            last = rest.find(b"\r\n0\r\n\r\n")
            size = len(rest) if last < 0 else last + 7
        else:
            size = int(length[1]) if length else 0
        yield head + end, rest[:size]
        got = rest[size:]


def own_codes(got):
    """The code of every reply here that is an error, or that ends in one."""
    found = set()
    for head, body in replies(got):
        try:
            answer = json.loads(attack.read_chunks(body)[0] if b"\r\nTransfer-Encoding: chunked" in head else body)
            found.add(answer["error"]["code"])
        except (ValueError, KeyError, TypeError, attack.Wrong):
            pass  # It isn't whole, or it isn't an error.
    return found


class Compared:
    """What has been compared, and what was different."""

    def __init__(self, path):
        self.path, self.lock, self.same_ids, self.back, self.done, self.chance = Path(path), threading.Lock(), {}, {}, 0, 0
        # Every ID and time that a client thought of.
        self.asked_with = set()
        self.in_pieces, self.is_over = 0, False

    def problem(self, *what):
        """Why, and then what was sent, the old answer and the new one."""
        with self.path.open("a") as f:
            f.write(json.dumps(what) + "\n")

    def for_new(self, sent):
        """The bytes for the new build, with its own IDs in them."""
        with self.lock:
            return ID.sub(lambda m: self.same_ids.get(m[0], m[0]), sent)

    def look(self, sent, old, new):
        with self.lock:
            if self.is_over:
                return
            self.done += 1
            self.asked_with.update(id for id in ID.findall(sent) if id not in self.same_ids)
            self.asked_with.update(TIME.findall(sent))
            if old == new:
                return
            why = self.differ(sent, old, new)
            if why and BY_CHANCE & (own_codes(old) | own_codes(new)):
                self.chance += 1
            elif why:
                self.problem(why, repr(sent[:1500]), repr(old[:1500]), repr(new[:1500]))

    def without_new(self, sent, answer):
        """The answer with a word in the place of everything that may differ, and the IDs that were made up."""
        parts, ids = [], []

        def id_or_word(m):
            if m[0] in self.asked_with or not is_new_id(m[0]):
                return m[0]
            ids.append(m[0])
            return b"(a new ID)"

        for head, body in replies(answer):
            head = DATE.sub(lambda m: b"\r\nDate: (now)\r\n" if is_new_date(m[1]) else m[0], head)
            if sent.startswith(b"POST /manage ") and head.startswith(b"HTTP/1.1 200 ") and NEW_PASSWORD.fullmatch(body):
                body = b"(a new password)"
            timed = TIME.sub(lambda m: b"(now)" if m[0] not in self.asked_with and is_new_time(m[0]) else m[0], body)
            # A time can be written with fewer digits, and then the length differs as well. It still has to be the body's.
            if timed != body:
                head = LENGTH.sub(lambda m: b"\r\nContent-Length: (right)\r\n" if int(m[1]) == len(body) else m[0], head)
            parts += [head, ID.sub(id_or_word, timed)]
        return b"".join(parts), ids

    def differ(self, sent, old, new):
        (old_text, old_ids), (new_text, new_ids) = self.without_new(sent, old), self.without_new(sent, new)
        if old_text != new_text:
            return "the answers differ"
        for a, b in zip(old_ids, new_ids, strict=True):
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
        until = time.monotonic() + self.timeout
        while (is_busy := bool(MANAGING & own_codes(old))) != bool(MANAGING & own_codes(new)) and time.monotonic() < until:
            time.sleep(0.01)
            at = 0 if is_busy else 1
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


conformance_runner = [sys.executable, __file__, "--runner"]


def adapter(given, compared):
    """The runner's way to the servers, which is this script again."""
    return [sys.executable, __file__, "--program", given.program, "--before", given.before, "--adapter", str(compared.path)]


def by_questions(given, compared):
    """Lets the runner ask one file of questions.

    A question may fail, because some can't have the reference's answer over HTTP, or need something that isn't built. What matters here is
    that both builds said the same. But every question has to be asked, and every time something has to come back."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", dir=os.environ.get("CHECK_FOLDER")) as f:
        json.dump(json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text()) | questions.OVER_HTTP, f)
        f.flush()
        ran = subprocess.run([*conformance_runner, "--file", given.here, "--target", shlex.join(map(str, adapter(given, compared))), "--codes", f.name, "--timeout", "120"], capture_output=True)
    counts = Path(f"{compared.path}.count")
    if counts.exists():
        compared.done, compared.chance = json.loads(counts.read_text())
    said, errors = (text.decode(errors="replace") for text in (ran.stdout, ran.stderr))
    for line in said.splitlines():
        if line.startswith(NO_ANSWER):
            compared.problem(line)
    there = len(re.findall(r"^=== ", (WORKSPACE / f"conformance/questions/{given.here}.txt").read_text(), re.M))
    ended = re.search(r"^(\d+) passed, (\d+) failed(?:, (\d+) not built)?$", said, re.M)
    if not ended or ran.returncode not in (0, 1):
        compared.problem(f"the runner stopped with {ran.returncode}: {(said + errors)[-800:]}")
    elif (asked := sum(int(n or 0) for n in ended.groups())) != there:
        compared.problem(f"the runner went through {asked} questions, and there are {there}")


def as_runner(words):
    """conformance/run.py, which also says when no reply came, or none that makes sense."""
    class Heard(conformance.run.Program):
        def send(self, message):
            try:
                return super().send(message)
            except conformance.run.Trouble as e:
                print(NO_ANSWER + " ".join(str(e).split())[:800], flush=True)
                raise
    conformance.run.Program = Heard
    return conformance.run.main(words)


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
        compared.problem(f"hostile.py stopped: {what[:2000]}")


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
            _, pieces, is_cut = job
            old, new = ask(twins.old.port, pieces, is_cut), ask(twins.new.port, pieces, is_cut)
            # How a connection ends after its last answer can depend on what was still on its way.
            compared.look(b"".join(pieces), re.sub(rb"\((closed|reset)\)$", b"(over)", old), re.sub(rb"\((closed|reset)\)$", b"(over)", new))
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
        compared.problem(f"only {compared.in_pieces} answers came in pieces")


def main():
    if sys.argv[1:2] == ["--runner"]:
        return as_runner(sys.argv[2:])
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
        if chance * 20 > count:
            wrong += 1
            print(f"PROBLEM  {name}: that's too many for this to show anything")
    if wrong or not done:
        sys.exit(f"{wrong} problems")
    print("Every answer is the same.")


if __name__ == "__main__":
    sys.exit(main())
