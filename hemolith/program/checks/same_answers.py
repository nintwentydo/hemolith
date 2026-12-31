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
  - A new password: 32 letters and digits in a good reply to `/manage`, where the reply has its password. The request mustn't have brought one.
  - An ID that a server made up: a UUIDv7 with a time close to now. Each stands for one of the other server's from then on, and a request
    that has it gets the other one there. If both servers give the same one, it stands for itself.

A reply that ran out of time on one of them, or that found one too busy, says nothing about the build. Those are counted, and there can't be
many. Only the reply's own error counts, not a row that looks like one. If it happened to both, the two replies have to be the same.

`try_same_answers.py` tries this script itself.
"""

import argparse
import collections
import contextlib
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
# These stand for what may differ. No answer can have them in it, because nobody knows what they are this time.
NOW, NEW_ID, FRESH, RIGHT = (f"({word} {os.urandom(8).hex()})".encode() for word in ("now", "a new ID", "a new password", "right"))
# For a row that a question names, when nobody knows its ID because an earlier step went wrong. No row has it.
NO_ROW = "018f0000-0000-7000-8000-000000000000"
BY_CHANCE = {"out_of_time", "too_busy", "structure_busy", "memory_busy"}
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


def own_code(head, body):
    """The code of a reply that is an error, or that ends in one."""
    try:
        return str(json.loads(attack.read_chunks(body)[0] if b"\r\nTransfer-Encoding: chunked" in head else body)["error"]["code"])
    except (ValueError, KeyError, TypeError, attack.Wrong):
        return None  # It isn't whole, or it isn't an error.


def is_managing(got):
    """Whether it was too busy with another change to its users or databases."""
    return any(own_code(*reply) == "management_busy" for reply in replies(got))


def wants_a_password(sent):
    """Whether it's a request to `/manage` that doesn't bring a password of its own."""
    head, _, body = sent.partition(b"\r\n\r\n")
    try:
        asked = json.loads(body)
    except ValueError:
        return False
    return head.startswith(b"POST /manage ") and isinstance(asked, dict) and "password" not in asked


def thought_of(sent):
    """Every ID and time in a request, also if some of it is in capitals or written as \\u002d."""
    plain = re.sub(rb"\\u00([0-7][0-9a-fA-F])", lambda m: bytes([int(m[1], 16)]), sent)
    return {*ID.findall(sent), *ID.findall(plain.lower()), *TIME.findall(sent), *TIME.findall(plain.upper())}


class Compared:
    """What has been compared, and what was different."""

    def __init__(self, path):
        self.path, self.lock, self.same_ids, self.back, self.done, self.chance = Path(path), threading.Lock(), {}, {}, 0, 0
        # Every ID and time that a client thought of.
        self.asked_with = set()
        # How many of them were queries. The others can come from a thread that makes databases ahead.
        self.queries, self.in_pieces, self.is_over = 0, 0, False

    def problem(self, *what):
        """Why, and then what was sent, the old answer and the new one."""
        with self.path.open("a") as f:
            f.write(json.dumps(what) + "\n")

    def busy(self, one_of_them):
        with self.lock:
            self.chance += one_of_them

    def for_new(self, sent):
        """The bytes for the new build, with its own IDs in them."""
        with self.lock:
            return ID.sub(lambda m: self.same_ids.get(m[0], m[0]), sent)

    def look(self, sent, old, new):
        with self.lock:
            if self.is_over:
                return
            self.done += 1
            self.queries += sent.startswith(b"POST /query ")
            self.asked_with.update(thought_of(sent) - self.same_ids.keys())
            why, by_chance = self.differ(sent, list(replies(old)), list(replies(new)))
            self.chance += by_chance
            if why:
                self.problem(why, repr(sent[:1500]), repr(old[:1500]), repr(new[:1500]))

    def without_new(self, sent, head, body):
        """The reply with a word in the place of everything that may differ, and the IDs that were made up."""
        ids = []

        def id_or_word(m):
            if m[0] in self.asked_with or not is_new_id(m[0]):
                return m[0]
            ids.append(m[0])
            return NEW_ID

        head = DATE.sub(lambda m: b"\r\nDate: " + NOW + b"\r\n" if is_new_date(m[1]) else m[0], head)
        if head.startswith(b"HTTP/1.1 200 ") and NEW_PASSWORD.fullmatch(body) and wants_a_password(sent):
            body = FRESH
        timed = TIME.sub(lambda m: NOW if m[0] not in self.asked_with and is_new_time(m[0]) else m[0], body)
        # A time can be written with fewer digits, and then the length differs as well. It still has to be the body's.
        if timed != body:
            head = LENGTH.sub(lambda m: b"\r\nContent-Length: " + RIGHT + b"\r\n" if int(m[1]) == len(body) else m[0], head)
        return head + ID.sub(id_or_word, timed), ids

    def differ(self, sent, old, new):
        """Why the replies on one connection aren't the same, and whether one server ran out of time or was too busy."""
        by_chance = False
        for a, b in zip(old, new):
            (old_text, old_ids), (new_text, new_ids) = self.without_new(sent, *a), self.without_new(sent, *b)
            if old_text != new_text:
                if (own_code(*a) in BY_CHANCE) == (own_code(*b) in BY_CHANCE):
                    return "the answers differ", by_chance
                by_chance = True
                if b"\r\nConnection: close\r\n" in a[0] + b[0]:
                    return "", True  # One of them says no more here, so there's nothing to hold the rest against.
                continue
            for x, y in zip(old_ids, new_ids, strict=True):
                # The same on both counts as well. Then it stands for itself from now on.
                if self.same_ids.setdefault(x, y) != y or self.back.setdefault(y, x) != x:
                    return "an ID stands for two", by_chance
        return "" if len(old) == len(new) else "one of them has more replies", by_chance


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
        # What one of these does depends on those before it, so both servers have to get them in the same order.
        with self.twins.managing if path == "/manage" else contextlib.nullcontext():
            return self.post_to_both(path, body)

    def post_to_both(self, path, body):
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
        self.twins.compared.busy(is_managing(old) != is_managing(new))
        while (is_busy := is_managing(old)) != is_managing(new) and time.monotonic() < until:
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
        self.managing = threading.Lock()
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
    that both builds said the same. So `ask_every_step` goes on after that, and every ask and every look at the tables has to be compared."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", dir=os.environ.get("CHECK_FOLDER")) as f:
        json.dump(json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text()) | questions.OVER_HTTP, f)
        f.flush()
        ran = subprocess.run([*conformance_runner, "--file", given.here, "--target", shlex.join(map(str, adapter(given, compared))), "--codes", f.name, "--timeout", "120"], capture_output=True)
    # Whenever the runner's program had to be started again, there's another one of these.
    counts = collections.Counter()
    for found in compared.path.parent.glob(f"{compared.path.name}.count*"):
        counts.update(json.loads(found.read_text()))
    compared.done, compared.chance = counts["done"], counts["chance"]
    said, errors = (text.decode(errors="replace") for text in (ran.stdout, ran.stderr))
    for line in said.splitlines():
        if line.startswith(NO_ANSWER):
            compared.problem(line)
    text = (WORKSPACE / f"conformance/questions/{given.here}.txt").read_text()
    there, steps = len(re.findall(r"^=== ", text, re.M)), len(re.findall(r"^--- ask$", text, re.M))
    ended = re.search(r"^(\d+) passed, (\d+) failed(?:, (\d+) not built)?$", said, re.M)
    if not ended or ran.returncode not in (0, 1):
        compared.problem(f"the runner stopped with {ran.returncode}: {(said + errors)[-800:]}")
    elif (asked := sum(int(n or 0) for n in ended.groups())) != there:
        compared.problem(f"the runner went through {asked} questions, and there are {there}")
    for what, wanted in ("open", there), ("ask", steps), ("dump", steps):
        if counts[what] != wanted:
            compared.problem(f"{counts[what]} of {wanted} were compared: {what}")


def ask_every_step(question, target, codes, shuffle=None):
    """In the place of the runner's own `run_question`, which leaves out the rest of a question once an answer isn't the expected one."""
    refused, expected = target.open(question.data.schema_text, question.data.rows), conformance.run.Expected(question.data)
    wrong = conformance.run.Wrong(f"The data set didn't load. {refused}") if refused else None
    for step in question.steps:
        reply, actual = target.ask(step.ask, with_ids(step.params, expected.labels)), target.dump()
        if not wrong:
            try:
                conformance.run.check_reply(step, reply, expected, codes)
                expected.follow(step, actual)
                expected.check(actual)
            except (conformance.run.Wrong, conformance.run.NotBuilt) as e:
                wrong = e
    if wrong:
        raise wrong


def with_ids(value, labels):
    """What `relabel` in conformance/run.py does, also for a row whose ID nobody knows."""
    if isinstance(value, conformance.run.Label):
        known = labels.get(value.name, (None, value))[1]
        return NO_ROW if isinstance(known, conformance.run.Label) else known
    if isinstance(value, dict):
        return {k: with_ids(v, labels) for k, v in value.items()}
    return [with_ids(v, labels) for v in value] if isinstance(value, list) else value


def as_runner(words):
    """conformance/run.py, which asks every step, and also says when no reply came, or none that makes sense."""
    class Heard(conformance.run.Program):
        def fail(self, why):
            print(NO_ANSWER + " ".join(why.split())[:800], flush=True)
            super().fail(why)
    conformance.run.Program, conformance.run.Expected, conformance.run.run_question = Heard, questions.Pairs, ask_every_step
    return conformance.run.main(words)


def as_adapter(given):
    """Does what over_http.py does, with two servers instead of one."""
    compared = Compared(given.adapter)
    over_http.Real = lambda program, databases, **settings: Twins(program, databases, before=given.before, compared=compared, **settings)
    sys.argv = [sys.argv[0], "--program", given.program]
    counts = collections.Counter()

    class Counted(over_http.Target):
        """Counts what the runner asks for, once it has an answer that was compared."""

        def count(self, what, act, *words):
            before, refused = compared.queries, None
            try:
                answer = act(*words)
            except over_http.Refused as e:
                refused = e
            # Without any tables, there's nothing to fill or to look at.
            if compared.queries > before or what != "ask" and not self.schema.tables:
                counts[what] += 1
            counts.update({"done": compared.done - counts["done"], "chance": compared.chance - counts["chance"]})
            # The runner can kill this at any moment, and half a file would be no use to anyone.
            half = Path(f"{given.adapter}.half-{os.getpid()}")
            half.write_text(json.dumps(counts))
            half.replace(f"{given.adapter}.count-{os.getpid()}")
            if refused:
                raise refused
            return answer

        def open(self, *words):
            return self.count("open", super().open, *words)

        def ask(self, *words):
            return self.count("ask", super().ask, *words)

        def dump(self):
            return self.count("dump", super().dump)

    over_http.Target = Counted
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
