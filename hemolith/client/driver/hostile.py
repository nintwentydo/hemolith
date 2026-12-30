#!/usr/bin/env python3
"""Sends the Blood client replies that no honest server would, and checks what it makes of them.

Each case has a small server of its own that follows a script, one step for each request it gets. The
client runs through the driver. A case fails if the client crashes, takes more memory than it should,
runs over its time, or says something that isn't so.

Usage: hostile.py [--driver PATH] [--only WORDS]
"""

import argparse
import base64
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
PASSWORD = "correct horse battery"
OLD_ID = "0193f0a0-0000-7000-8000-000000000001"
DONE = b'{"changed":1,"complete":true}'
COLUMNS = b'{"columns":[{"name":"n","type":"int"},{"name":"t","type":"text"}],"rows":['
MARKS = b',"settled":false,"maybe_done":false}}'
BUSY = b'{"error":{"code":"too_busy","message":"Too busy."' + MARKS
BAD_LOGIN = b'{"error":{"code":"bad_login","message":"Wrong password."' + MARKS


class Peer:
    """One connection from the client, and the requests that came on it."""

    def __init__(self, sock, seen, number):
        self.sock, self.seen, self.number, self.held = sock, seen, number, b""

    def head(self):
        while b"\r\n\r\n" not in self.held:
            got = self.sock.recv(65536)
            if not got:
                raise ConnectionError
            self.held += got
        head, self.held = self.held.split(b"\r\n\r\n", 1)
        self.length = int(re.search(rb"Content-Length: (\d+)", head)[1])
        self.id = re.search(rb"Hemolith-Request: ([^\r\n]+)", head + b"\r\n")[1]
        return head

    def request(self):
        head = self.head()
        while len(self.held) < self.length:
            got = self.sock.recv(65536)
            if not got:
                raise ConnectionError
            self.held += got
        body, self.held = self.held[:self.length], self.held[self.length:]
        self.body = body
        self.seen.append((time.monotonic(), self.number, self.id, head.replace(self.id, b"?"), body))

    def send(self, data):
        self.sock.sendall(data)

    def reply(self, body, status=200, extra=b"", length=None):
        n = len(body) if length is None else length
        self.send(b"HTTP/1.1 %d X\r\nContent-Length: %s\r\nHemolith-Request: %s\r\n%s\r\n" % (status, str(n).encode(), self.id, extra) + body)


class Server:
    """Follows `steps`, one for each request, and then the last one again. A step that gives back True keeps the connection."""

    def __init__(self, *steps, whole=True):
        self.steps, self.whole, self.seen, self.began, self.lock = steps, whole, [], 0, threading.Lock()
        self.accepted = 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            self.accepted += 1
            threading.Thread(target=self.serve, args=(sock, self.accepted), daemon=True).start()

    def serve(self, sock, number):
        with sock:
            peer = Peer(sock, self.seen, number)
            try:
                while True:
                    peer.request() if self.whole else peer.head()
                    with self.lock:
                        step = self.steps[min(self.began, len(self.steps) - 1)]
                        self.began += 1
                    if not step(peer):
                        return
            except (ConnectionError, OSError):
                pass


def reply(*a, **k):
    return lambda p: (p.reply(*a, **k), True)[1]


def raw(data):
    """Sends these bytes, with the name of the request in place of NAME."""
    return lambda p: p.send(data.replace(b"NAME", p.id))


def endless(start, piece):
    def step(p):
        p.send(start.replace(b"NAME", p.id))
        while True:
            p.send(piece)
    return step


def silent(p):
    time.sleep(30)


def drip(p):
    p.send(b"HTTP/1.1 200 OK\r\nX: ")
    while True:
        p.send(b"a")
        time.sleep(0.05)


def early_refusal(p):
    p.reply(BAD_LOGIN, 401)
    time.sleep(1)


def nameless(status, body):
    return b"HTTP/1.1 %d X\r\nContent-Length: %d\r\n\r\n" % (status, len(body)) + body


SENT_LATE = threading.Event()


def then_nameless(status, body):
    """A good reply, and later a whole one that nobody asked for."""
    def step(p):
        p.reply(DONE)
        time.sleep(0.05)
        p.send(nameless(status, body))
        SENT_LATE.set()
        return True
    return step


def hang_up(p):
    pass


def cut_rows(p):
    rows = b",".join(b'[%d,"%s"]' % (i, b"x" * 50) for i in range(20_000))
    p.reply(COLUMNS + rows, length=10_000_000)


def write(text="add 1", **more):
    return {"do": "write", "request": {"database": "shop", "query": text, **more}}


def read(do="read"):
    return {"do": do, "request": {"database": "shop", "query": "select n"}}


def big_write():
    return write("add 1", parameters={"a": "x" * 6_000_000})


def changed(n):
    def check(run):
        got = [s["answer"]["changed"] for s in run.said]
        assert got == [n] * len(got), f"it said {got} rows changed"
    return check


def ends(outcome, code=None, tries=None):
    def check(run):
        for got in run.said:
            assert got["outcome"] == outcome, f"it said {got}"
            assert code is None or got.get("code") == code, f"the code was {got.get('code')}: {got.get('message')}"
            assert tries is None or got["tries"] == tries, f"it took {got['tries']} tries"
            assert outcome != "unknown" or got["write_id"], "there's no write ID"
    return check


def both(*checks):
    return lambda run: [c(run) for c in checks] and None


def connections(n):
    def check(run):
        got = len({s[1] for s in run.server.seen})
        assert got == n, f"it used {got} connections"
    return check


def within(low, high):
    def check(run):
        assert low <= run.seconds <= high, f"it took {run.seconds:.2f} seconds"
    return check


def same_bytes(run):
    sent = {s[3:] for s in run.server.seen}
    assert len(run.server.seen) > 1 and len(sent) == 1, f"{len(run.server.seen)} tries had {len(sent)} different forms"
    assert len({s[2] for s in run.server.seen}) == len(run.server.seen), "two tries had the same Hemolith-Request"


def gap(low, high, after=0):
    def check(run):
        got = run.server.seen[after + 1][0] - run.server.seen[after][0]
        assert low <= got <= high, f"it waited {got:.3f} seconds before trying again"
    return check


def rows_before(run):
    got = run.said[0].get("rows_before", 0)
    assert 0 < got <= 20_000, f"rows_before was {got}"


NINE = b'{"changed":9,"complete":true}'
SETTLED = b'{"error":{"code":"taken","message":"Taken.","settled":true,"maybe_done":false}}'
ONE = "tries=1"
OK = reply(DONE)
CHUNKED = b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nTransfer-Encoding: chunked\r\n\r\n"

# What the case is, what the server does, what's asked, the settings, and what has to be true.
# The longest times are generous, for a busy machine. What they rule out takes longer still.
CASES = [
    ("a head that never ends", Server(endless(b"HTTP/1.1 200 OK\r\nX: ", b"a" * 65536)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("many headers that never end", Server(endless(b"HTTP/1.1 200 OK\r\n", b"X: a\r\n" * 5000)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("interim replies that never end", Server(endless(b"", b"HTTP/1.1 100 Continue\r\n\r\n" * 1000)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("an interim reply, then the real one", Server(lambda p: (p.send(b"HTTP/1.1 100 Continue\r\n\r\n"), p.reply(DONE), True)[2]), [write()], [ONE], ends("worked")),
    ("not HTTP at all", Server(raw(b"\x00\xff" * 100_000)), [write()], [ONE], ends("unknown")),
    ("a length near 2^63, then a cut", Server(lambda p: p.reply(DONE, length=2**63 - 1)), [write()], [ONE], ends("unknown")),
    ("a length over 2^64", Server(reply(DONE, length=2**64 + 29)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("a length that isn't a number", Server(raw(b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: -29\r\n\r\n" + DONE)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("two lengths", Server(reply(DONE, extra=b"Content-Length: 5\r\n")), [write()], [ONE], ends("unknown", "bad_answer")),
    ("a length and chunks", Server(reply(DONE, extra=b"Transfer-Encoding: chunked\r\n")), [write()], [ONE], ends("unknown", "bad_answer")),
    ("no length at all", Server(raw(b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\n\r\n" + DONE)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("a chunk of nearly 2^64", Server(raw(CHUNKED + b"ffffffffffffffff\r\n" + DONE)), [write()], [ONE], ends("unknown")),
    ("a chunk of more than 2^64", Server(raw(CHUNKED + b"1000000000000001d\r\n" + DONE + b"\r\n0\r\n\r\n")), [write()], [ONE], ends("unknown", "bad_answer")),
    ("a chunk line that never ends", Server(endless(CHUNKED + b"1;", b"a" * 65536)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("trailers that never end", Server(endless(CHUNKED + b"1d\r\n" + DONE + b"\r\n0\r\n", b"X: a\r\n" * 5000)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("chunks without the last one", Server(raw(CHUNKED + b"1d\r\n" + DONE + b"\r\n")), [write()], [ONE], ends("unknown", "incomplete_answer")),
    ("an answer that isn't complete", Server(reply(b'{"changed":1}')), [write()], [ONE], ends("unknown", "bad_answer")),
    ("JSON a million deep", Server(reply(b"[" * 1_000_000)), [read(), read("read_each")], [ONE], ends("no_answer", "bad_answer")),
    ("a row that never ends", Server(endless(CHUNKED, b"%x\r\n" % 65536 + (COLUMNS + b'[1,"').ljust(65536, b"a") + b"\r\n")), [read("read_each")], [ONE], ends("no_answer", "bad_answer")),
    ("columns that never end", Server(endless(CHUNKED, b'10000\r\n{"columns":['.ljust(65543, b" ") + b"\r\n")), [read("read_each")], [ONE], ends("no_answer", "bad_answer")),
    ("an answer that never ends", Server(endless(CHUNKED, b"10000\r\n" + b" " * 65536 + b"\r\n")), [read()], [ONE, "most_answer_bytes=3000000"], ends("no_answer", "answer_too_big")),
    ("an error that never ends", Server(endless(CHUNKED.replace(b"200", b"400"), b"10000\r\n" + b" " * 65536 + b"\r\n")), [write()], [ONE], ends("unknown", "bad_answer")),
    ("bytes left after a reply", Server(reply(DONE + b"HTTP/1.1 200 OK\r\n", length=len(DONE))), [write(), write()], [ONE], both(ends("worked"), connections(2))),
    ("a late reply that nobody asked for", Server(then_nameless(200, NINE), OK), [write(), SENT_LATE, write()], [ONE], both(ends("worked"), changed(1), connections(2))),
    # These come in place of the reply to the second write, which has happened.
    ("a reply with no name", Server(OK, raw(nameless(200, NINE)), OK), [write(), write()], [], both(ends("worked"), changed(1), connections(2))),
    ("a refusal with no name on a used connection", Server(OK, raw(nameless(400, SETTLED)), OK), [write(), write()], [], both(ends("worked"), changed(1), connections(2))),
    ("a refusal with no name on a new connection", Server(raw(nameless(400, BAD_LOGIN))), [write()], [], ends("refused", "bad_login", 1)),
    ("a server that closes", Server(reply(DONE, extra=b"Connection: close\r\n")), [write(), write()], [ONE], both(ends("worked"), connections(2))),
    ("a server that keeps a connection open", Server(OK), [write(), write()], [ONE], both(ends("worked"), connections(1))),
    ("a reply to another request", Server(raw(b"HTTP/1.1 200 OK\r\nContent-Length: 29\r\nHemolith-Request: x-1\r\n\r\n" + DONE), OK), [write()], [], both(ends("worked", tries=2), connections(2), same_bytes)),
    ("a refusal before the whole request went", Server(early_refusal, whole=False), [big_write()], [], ends("refused", "bad_login", 1)),
    ("a cut before the whole request went", Server(hang_up, whole=False), [big_write()], ["tries=2"], ends("no_answer", "lost_connection", 2)),
    ("a proxy's error page, then the answer", Server(reply(b"<html>Bad gateway</html>", 502), OK), [write()], [], both(ends("worked", tries=2), same_bytes)),
    ("a 502 that looks like a refusal", Server(reply(BUSY, 502)), [write()], [ONE], ends("unknown")),
    ("a 504 every time", Server(reply(b"", 504)), [write()], ["tries=3"], both(ends("unknown", tries=3), same_bytes)),
    ("an error that says maybe_done", Server(reply(b'{"error":{"code":"broken","message":"Broken.","settled":false,"maybe_done":true}}', 500)), [write()], [], ends("unknown", "broken", 1)),
    ("an error without its marks", Server(reply(b'{"error":{"code":"odd","message":"Odd."}}', 400)), [write()], [], ends("unknown", "odd", 1)),
    ("settled after nobody knows", Server(hang_up, reply(SETTLED, 409)), [write()], [], ends("refused", "taken", 2)),
    ("busy after nobody knows", Server(hang_up, reply(BUSY, 503)), [write()], ["tries=2"], ends("unknown", "too_busy", 2)),
    ("busy every time", Server(reply(BUSY, 503)), [write()], ["tries=3"], ends("refused", "too_busy", 3)),
    ("a bad login for an earlier write", Server(reply(BAD_LOGIN, 401)), [write(write_id=OLD_ID)], [], ends("unknown", "bad_login", 1)),
    ("a bad login", Server(reply(BAD_LOGIN, 401)), [write()], [], ends("refused", "bad_login", 1)),
    ("busy for a second", Server(reply(BUSY, 503, b"Retry-After: 1\r\n"), OK), [write()], [], both(ends("worked", tries=2), gap(1.0, 10))),
    ("a kept connection that dies", Server(OK, hang_up, OK), [write(), write()], ["first_wait_ms=20000", "longest_wait_ms=20000"], both(ends("worked"), gap(0, 9, 1))),
    ("nothing ever comes", Server(silent), [write(time_limit_ms=200)], ["extra_wait_ms=100", "total_ms=1000", "tries=1000"], both(ends("unknown", "no_reply_in_time"), within(0.7, 15))),
    ("one byte at a time", Server(drip), [write(time_limit_ms=200)], [ONE, "extra_wait_ms=300"], both(ends("unknown", "no_reply_in_time"), within(0.4, 15))),
    ("a read that nobody answers", Server(hang_up), [read()], ["tries=3"], ends("no_answer", "lost_connection", 3)),
    ("a cut after some rows", Server(cut_rows), [read("read_each")], [], both(ends("no_answer", "incomplete_answer", 1), rows_before)),
]


class Run:
    def __init__(self, driver, folder, case):
        self.name, self.server, asks, settings, check = case
        password = Path(folder) / f"{id(self)}"
        password.write_text(PASSWORD + "\n")
        # An event among them has to happen before the next one is asked.
        steps, asks = asks, [ask for ask in asks if isinstance(ask, dict)]
        started = time.monotonic()
        process = subprocess.Popen([driver, f"127.0.0.1:{self.server.port}", "ann", str(password), "first_wait_ms=20", *settings],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        said, wrong = {}, {}
        readers = [threading.Thread(target=lambda d, f: d.update(x=f.read()), args=a) for a in ((said, process.stdout), (wrong, process.stderr))]
        for r in readers:
            r.start()
        for i, step in enumerate(steps):
            if isinstance(step, dict):
                process.stdin.write((json.dumps({"id": i, **step}) + "\n").encode())
                process.stdin.flush()
            else:
                step.wait(20)
        process.stdin.close()
        killer = threading.Timer(20, process.kill)
        killer.start()
        # `wait4` says how much memory it ever had.
        _, status, used = os.wait4(process.pid, 0)
        killer.cancel()
        process.returncode = os.waitstatus_to_exitcode(status)
        for r in readers:
            r.join()
        self.seconds, self.megabytes = time.monotonic() - started, used.ru_maxrss / 1024
        everything = said["x"] + wrong["x"]
        self.problem = ""
        try:
            assert process.returncode == 0, f"the driver ended with {process.returncode}: {wrong['x'].decode()[-600:]}"
            for secret in (PASSWORD.encode(), base64.b64encode(b"ann:" + PASSWORD.encode())):
                assert secret not in everything, "the password is in what it wrote"
            self.said = [json.loads(line) for line in said["x"].splitlines()]
            assert len(self.said) == len(asks), f"{len(self.said)} lines came back"
            for i in range(len(self.said)):
                if "unknown" == self.said[i]["outcome"] and asks[i]["do"].startswith("read"):
                    raise AssertionError("a read can't be unknown")
            check(self)
            assert self.megabytes < 60, f"it took {self.megabytes:.0f} MB"
        except AssertionError as e:
            self.problem = str(e)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--driver", help="a driver that's already built")
    parser.add_argument("--only", default="", help="only the cases with these words in their name")
    a = parser.parse_args()
    chosen = [c for c in CASES if a.only in c[0]]
    with tempfile.TemporaryDirectory(prefix="hemolith-hostile-") as folder:
        driver = a.driver
        if not driver:
            driver = f"{folder}/driver"
            subprocess.run(["blood", "build", "--release", "hemolith/client/driver", "-o", driver], cwd=WORKSPACE, check=True)
        started = time.monotonic()
        with ThreadPoolExecutor(8) as pool:
            runs = list(pool.map(lambda c: Run(str(Path(driver).resolve()), folder, c), chosen))
    for r in runs:
        print(f"{'PROBLEM ' if r.problem else 'fine    '} {r.name}" + (f": {r.problem}" if r.problem else ""))
    bad = sum(bool(r.problem) for r in runs)
    print(f"\n{len(runs) - bad} of {len(runs)} fine, in {time.monotonic() - started:.1f} seconds. The most memory was {max(r.megabytes for r in runs):.0f} MB.")
    return 1 if bad or not runs else 0


if __name__ == "__main__":
    sys.exit(main())
