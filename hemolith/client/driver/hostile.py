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
import re
import signal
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

    def __init__(self, sock, seen, number, client=None):
        self.sock, self.seen, self.number, self.client, self.held = sock, seen, number, client, b""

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

    def __init__(self, *steps, whole=True, host="127.0.0.1"):
        self.steps, self.whole, self.seen, self.began, self.lock = steps, whole, [], 0, threading.Lock()
        self.accepted, self.client = 0, None       # The client is its process, once there is one.
        self.listener = socket.create_server((host, 0), family=socket.AF_INET6 if ":" in host else socket.AF_INET)
        self.port = self.listener.getsockname()[1]
        self.address = f"[{host}]:{self.port}" if ":" in host else f"{host}:{self.port}"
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
            peer = Peer(sock, self.seen, number, self.client)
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


def slow_whole(slow_head):
    """A reply that's whole 9.2 seconds after the request. It comes in five pieces, and is cut in its headers or its body."""
    def step(p):
        began, head = time.monotonic(), b"HTTP/1.1 200 OK\r\nHemolith-Request: " + p.id + b"\r\nContent-Length: %d\r\n\r\n" % len(DONE)
        whole, first = head + DONE, 8 if slow_head else len(head) + 2
        for i in range(5):
            time.sleep(max(0, began + 2.3 * i - time.monotonic()))
            p.send(whole[first + i - 1:first + i] if 0 < i < 4 else whole[:first] if i == 0 else whole[first + 3:])
    return step


def held_up(first, rest):
    """Stops the client while it waits, sends the rest, and lets it go on once even a late reply is over."""
    def step(p):
        p.send(first.replace(b"NAME", p.id))
        time.sleep(0.5)
        p.client.send_signal(signal.SIGSTOP)
        p.send(rest)
        time.sleep(5)
        p.client.send_signal(signal.SIGCONT)
        time.sleep(1)
    return step


def early_refusal(p):
    p.reply(BAD_LOGIN, 401)
    time.sleep(1)


def refuse_and_stop(p):
    """Refuses while the request is still coming, and then neither reads nor closes."""
    time.sleep(0.5)
    p.reply(BAD_LOGIN, 401)
    time.sleep(30)


def nameless(status, body, extra=b""):
    return b"HTTP/1.1 %d X\r\nContent-Length: %d\r\n%s\r\n" % (status, len(body), extra) + body


def together(n):
    """Replies once this many requests are waiting, so they have to be on connections of their own."""
    barrier = threading.Barrier(n, timeout=20)

    def step(p):
        barrier.wait()
        p.reply(DONE)
        return True
    return step


def in_two(head, body, first):
    """A reply that comes in two parts, with its end in the second."""
    def step(p):
        p.send(head.replace(b"NAME", p.id) + body[:first])
        time.sleep(0.03)
        p.send(body[first:])
        return True
    return step


def checks_login(p):
    login = base64.b64encode(b"ann:" + PASSWORD.encode())
    right = b"Authorization: Basic " + login + b"\r\n" in p.seen[-1][3] + b"\r\n"
    p.reply(DONE) if right else p.reply(BAD_LOGIN, 401)


def slowly(p):
    time.sleep(1)
    p.reply(DONE)


# --- What can come between two requests

def pause(seconds):
    return lambda run: time.sleep(seconds)


def answered(n):
    """Waits until this many requests have their answer."""
    def step(run):
        until = time.monotonic() + 20
        while len(run.lines) < n and time.monotonic() < until:
            time.sleep(0.005)
    return step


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


def read(do="read", more={}, **request):
    return {"do": do, "request": {"database": "shop", "query": "select n", **request}, **more}


def big_write():
    return write("add 1", parameters={"a": "x" * 6_000_000})


def as_told(run):
    """What the page tells an app to do after a write: only one that nobody knows about goes again with its ID."""
    answered(1)(run)
    got = json.loads(run.lines[0])
    return {"unknown": write(write_id=got.get("write_id")), "refused": write(), "no_answer": write()}.get(got["outcome"])


def happened_once(run):
    """Every copy reached the server, which does each write ID once."""
    ids = {json.loads(s[4])["write_id"] for s in run.server.seen}
    assert len(ids) == 1, f"the write happened {len(ids)} times, after {run.said}"
    assert [s["outcome"] for s in run.said] == ["unknown", "worked"], f"it said {run.said}"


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


def says(*words):
    def check(run):
        for got in run.said:
            for w in words:
                assert w in got["message"], f"it didn't say {w!r}: {got['message']}"
    return check


def never_says(*words):
    def check(run):
        for got in run.said:
            for w in words:
                assert w not in got["message"], f"it said {w!r}: {got['message']}"
    return check


def rows(n):
    def check(run):
        got = [s["answer"]["rows"] for s in run.said if "rows" in s.get("answer", {})]
        assert got and {len(r) for r in got} == {n}, f"it gave {[len(r) for r in got]} rows"
    return check


def nothing_sent(run):
    assert not run.server.seen, "something was sent"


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


def rows_before(low, high):
    def check(run):
        got = run.said[0].get("rows_before", 0)
        assert low <= got <= high, f"it gave {got} rows before it failed"
    return check


NINE = b'{"changed":9,"complete":true}'
SETTLED = b'{"error":{"code":"taken","message":"Taken.","settled":true,"maybe_done":false}}'
ONE = "tries=1"
ROWS = b'{"columns":[{"name":"t","type":"text"}],"rows":[["a"]],"changed":0,"complete":true}'


def error(settled, maybe_done, code="odd"):
    return json.dumps({"error": {"code": code, "message": "Odd.", "settled": settled, "maybe_done": maybe_done}}).encode()


def long_answer(end):
    """An answer of 65,600 bytes, just over what's held before the first rows are given."""
    start = b'{"columns":[{"name":"t","type":"text"}],"rows":['
    row = b'["%s"]' % (b"a" * 100)
    n = (65_600 - len(start) - len(end)) // (len(row) + 1)
    body = start + b",".join([row] * n)
    return body + b" " * (65_600 - len(body) - len(end)) + end


NO_END, FAILED = long_answer(b'],"changed":0}'), long_answer(b'],"error":{"code":"broke","message":"It broke.","settled":false,"maybe_done":false}}')
SIZED = b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: 65600\r\n\r\n"
FIRST_ROW = b'{"columns":[{"name":"n","type":"int"}],"rows":[[1]'
SLOW_ROWS = b'{"columns":[{"name":"t","type":"text"}],"rows":[' + b",".join([b'["%s"]' % (b"a" * 7000)] * 11) + b'],"changed":0,"complete":true}'
SIZED_SLOW = b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: %d\r\n\r\n" % len(SLOW_ROWS)
LONG_TYPE = b'"list(' + b", ".join([b"text"] * 60) + b', newtype)"'
OK, OK_ROWS, FULL = reply(DONE), reply(ROWS), error(False, False, "too_many_connections")
SIZED_DONE = b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: %d\r\n\r\n" % len(DONE) + DONE[:9]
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
    ("a whole answer in a reply that was cut short", Server(lambda p: p.reply(DONE, length=len(DONE) + 10)), [write()], [ONE], ends("unknown", "incomplete_answer")),
    ("an answer that isn't complete", Server(reply(b'{"changed":1}')), [write()], [ONE], ends("unknown", "bad_answer")),
    ("JSON a million deep", Server(reply(b"[" * 1_000_000)), [read(), read("read_each")], [ONE], ends("no_answer", "bad_answer")),
    ("a row that never ends", Server(endless(CHUNKED, b"%x\r\n" % 65536 + (COLUMNS + b'[1,"').ljust(65536, b"a") + b"\r\n")), [read("read_each")], [ONE], ends("no_answer", "bad_answer")),
    ("columns that never end", Server(endless(CHUNKED, b'10000\r\n{"columns":['.ljust(65543, b" ") + b"\r\n")), [read("read_each")], [ONE], ends("no_answer", "bad_answer")),
    ("an answer that never ends", Server(endless(CHUNKED, b"10000\r\n" + b" " * 65536 + b"\r\n")), [read()], [ONE, "most_answer_bytes=3000000"], ends("no_answer", "answer_too_big")),
    ("an answer just over the limit", Server(in_two(b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: 3000001\r\n\r\n", ROWS + b" " * (3_000_001 - len(ROWS)), 2_999_000)), [read()], ["most_answer_bytes=3000000"], ends("no_answer", "answer_too_big", 1)),
    ("an error that never ends", Server(endless(CHUNKED.replace(b"200", b"400"), b"10000\r\n" + b" " * 65536 + b"\r\n")), [write()], [ONE], ends("unknown", "bad_answer")),
    ("bytes left after a reply", Server(reply(DONE + b"HTTP/1.1 200 OK\r\n", length=len(DONE))), [write(), write()], [ONE], both(ends("worked"), connections(2))),
    ("a late reply that nobody asked for", Server(then_nameless(200, NINE), OK), [write(), lambda run: SENT_LATE.wait(20), write()], [ONE], both(ends("worked"), changed(1), connections(2))),
    # These come in place of the reply to the second write, which has happened.
    ("a reply with no name", Server(OK, raw(nameless(200, NINE)), OK), [write(), write()], [], both(ends("worked"), changed(1), connections(2))),
    ("a refusal with no name on a used connection", Server(OK, raw(nameless(400, SETTLED)), OK), [write(), write()], [], both(ends("worked"), changed(1), connections(2))),
    ("a refusal of a read with no name on a new connection", Server(raw(nameless(400, BAD_LOGIN))), [read()], [], ends("refused", "bad_login", 1)),
    ("a refusal of a read with no name on a used connection", Server(OK, raw(nameless(400, SETTLED)), OK_ROWS), [write(), read()], [], both(ends("worked"), connections(2))),
    # Something in between can answer with an old one, on any connection. So for a write it's never the last word.
    ("a refusal of a write with no name on a new connection", Server(raw(nameless(400, BAD_LOGIN))), [write()], [ONE], both(ends("unknown", "wrong_reply"), says("bad_login"))),
    ("a refusal of a write with no name, then the answer", Server(raw(nameless(409, SETTLED)), OK), [write()], [], both(ends("worked", tries=2), connections(2), same_bytes)),
    ("a refusal with no name and an odd code", Server(raw(nameless(400, error(True, False, "a\x1b[2Jb")))), [write()], [ONE], both(ends("unknown", "wrong_reply"), never_says("[2J", "Its code"))),
    ("a refusal with no name that can't be asked about", Server(raw(nameless(409, error(False, True, "write_id_too_old")))), [write()], [ONE], both(ends("unknown", "wrong_reply"), says("write_id_too_old", "send exactly the same write again"))),
    ("a refusal with two names", Server(raw(b"HTTP/1.1 409 X\r\nHemolith-Request: x-1\r\nHemolith-Request: NAME\r\nContent-Length: %d\r\n\r\n" % len(SETTLED) + SETTLED)), [write()], [ONE], ends("unknown", "bad_answer")),
    ("a refusal with no name before the whole request went", Server(raw(nameless(413, SETTLED)), whole=False), [big_write()], ["tries=2"], ends("no_answer", tries=2)),
    # From start to end. The write happens, an old refusal comes, and then the app does what the page says.
    *[(f"an old refusal with {what} name, on {which} try", Server(*before, raw(old), OK), [write(), as_told], [f"tries={len(before) + 1}"], happened_once)
      for what, old in (("no", nameless(409, SETTLED)), ("another request's", nameless(409, SETTLED, b"Hemolith-Request: x-1\r\n")))
      for which, before in (("the first", []), ("a later", [hang_up]))],
    # A server with no connection to spare turns one away before it reads the name.
    ("a full server that has room later", Server(*[raw(nameless(503, FULL))] * 3, OK), [write()], ["longest_wait_ms=400"], both(ends("worked", tries=4), gap(0.2, 10), gap(0.4, 10, 1), gap(0.8, 10, 2), same_bytes)),
    ("a full server that says when", Server(raw(nameless(503, FULL, b"Retry-After: 1\r\n")), OK), [write()], ["longest_wait_ms=20"], both(ends("worked", tries=2), gap(1.0, 10))),
    ("a server that stays full", Server(raw(nameless(503, FULL))), [write()], ["tries=3", "longest_wait_ms=20"], both(ends("unknown", "too_many_connections", 3), says("The server was full", "may or may not have happened", "send exactly the same write again with the write ID"))),
    ("a full server and a read", Server(raw(nameless(503, FULL)), OK_ROWS), [read()], ["longest_wait_ms=400"], both(ends("worked", tries=2), gap(0.2, 10))),
    ("a server that stays full for a read", Server(raw(nameless(503, FULL))), [read()], ["tries=3", "longest_wait_ms=20"], ends("refused", "too_many_connections", 3)),
    ("a server at an IPv6 address", Server(checks_login, host="::1"), [write()], [ONE], ends("worked")),
    ("a server that closes", Server(reply(DONE, extra=b"Connection: close\r\n")), [write(), write()], [ONE], both(ends("worked"), connections(2))),
    ("a server that keeps a connection open", Server(OK), [write(), write()], [ONE], both(ends("worked"), connections(1))),
    ("a reply to another request", Server(raw(b"HTTP/1.1 200 OK\r\nContent-Length: 29\r\nHemolith-Request: x-1\r\n\r\n" + DONE), OK), [write()], [], both(ends("worked", tries=2), connections(2), same_bytes)),
    ("a refusal before the whole request went", Server(early_refusal, whole=False), [big_write()], [], ends("refused", "bad_login", 1)),
    ("a refusal while the request is stuck", Server(refuse_and_stop, whole=False), [write("add 1", parameters={"a": "x" * 8_000_000}, time_limit_ms=12_000)], [], both(ends("refused", "bad_login", 1), within(0.4, 9))),
    ("a cut before the whole request went", Server(hang_up, whole=False), [big_write()], ["tries=2"], ends("no_answer", "lost_connection", 2)),
    ("a proxy's error page, then the answer", Server(reply(b"<html>Bad gateway</html>", 502), OK), [write()], [], both(ends("worked", tries=2), same_bytes)),
    ("a 502 that looks like a refusal", Server(reply(BUSY, 502)), [write()], [ONE], ends("unknown")),
    ("a 504 every time", Server(reply(b"", 504)), [write()], ["tries=3"], both(ends("unknown", tries=3), same_bytes)),
    ("an error that says maybe_done", Server(reply(b'{"error":{"code":"broken","message":"Broken.","settled":false,"maybe_done":true}}', 500)), [write()], [], ends("unknown", "broken", 1)),
    ("an error without its marks", Server(reply(b'{"error":{"code":"odd","message":"Odd."}}', 400)), [write()], [], ends("unknown", "odd", 1)),
    # Any 500 on a write means that nobody knows, whatever else it says.
    ("a 500 that says nothing happened", Server(reply(error(False, False), 500)), [write()], [], ends("unknown", "odd", 1)),
    ("a 500 that says it's settled", Server(reply(error(True, False), 500)), [write()], [], ends("unknown", "odd", 1)),
    ("a code that never means nothing happened", Server(reply(error(False, False, "saved_without_answer"), 409)), [write()], [], ends("unknown", "saved_without_answer", 1)),
    ("settled after nobody knows", Server(hang_up, reply(SETTLED, 409)), [write()], [], ends("refused", "taken", 2)),
    ("busy after nobody knows", Server(hang_up, reply(BUSY, 503)), [write()], ["tries=2"], ends("unknown", "too_busy", 2)),
    ("busy every time", Server(reply(BUSY, 503)), [write()], ["tries=3"], ends("refused", "too_busy", 3)),
    ("a bad login for an earlier write", Server(reply(BAD_LOGIN, 401)), [write(write_id=OLD_ID)], [], ends("unknown", "bad_login", 1)),
    ("a bad login", Server(reply(BAD_LOGIN, 401)), [write()], [], ends("refused", "bad_login", 1)),
    ("busy for a second", Server(reply(BUSY, 503, b"Retry-After: 1\r\n"), OK), [write()], [], both(ends("worked", tries=2), gap(1.0, 10))),
    ("a kept connection that dies", Server(OK, hang_up, OK), [write(), write()], ["first_wait_ms=20000", "longest_wait_ms=20000"], both(ends("worked"), gap(0, 9, 1))),
    ("nothing ever comes", Server(silent), [write(time_limit_ms=200)], ["extra_wait_ms=100", "total_ms=1000", "time_limit_ms=200", "tries=1000"], both(ends("unknown", "no_reply_in_time"), within(0.7, 15))),
    ("one byte at a time", Server(drip), [write(time_limit_ms=200)], [ONE, "extra_wait_ms=300"], both(ends("unknown", "no_reply_in_time"), within(0.4, 15))),
    # The time to reply is up after 6.2 seconds, and these are whole after 9.2. Only a reply that never stops is cut off at 12.2.
    ("headers that come too slowly", Server(slow_whole(True)), [write(time_limit_ms=200)], [ONE, "extra_wait_ms=6000"], ends("unknown", "no_reply_in_time")),
    ("a body that comes too slowly", Server(slow_whole(False)), [write(time_limit_ms=200)], [ONE, "extra_wait_ms=6000"], ends("unknown", "no_reply_in_time")),
    ("a read that nobody answers", Server(hang_up), [read()], ["tries=3"], ends("no_answer", "lost_connection", 3)),
    # The end is already here, so nothing may come out before it's been looked at.
    ("an end that was never said, and came with the rows", Server(in_two(SIZED, NO_END, 60_000), reply(ROWS)), [read("read_each")], [], both(ends("worked", tries=2), rows(1), connections(2))),
    ("an error that came with the rows", Server(in_two(CHUNKED, b"10040\r\n" + FAILED + b"\r\n0\r\n\r\n", 60_000)), [read("read_each")], [], both(ends("refused", "broke", 1), rows_before(0, 0))),
    ("stopping at a row of an answer that's already gone wrong", Server(in_two(SIZED, NO_END, 60_000)), [read("read_each", {"stop_after": 1})], [ONE], both(ends("no_answer", "bad_answer"), rows_before(0, 0))),
    ("stopping early", Server(cut_rows, OK), [read("read_each", {"stop_after": 3}), write()], [ONE], both(ends("worked"), rows(3), connections(2))),
    ("a change that answers a read", Server(reply(DONE)), [read(), read("read_each")], [], ends("no_answer", "bad_answer", 1)),
    ("a read that says it changed something", Server(reply(ROWS.replace(b'"changed":0', b'"changed":3'))), [read(), read("read_each")], [], ends("no_answer", "bad_answer", 1)),
    ("a type from a later version", Server(reply(ROWS.replace(b'"text"', b'"money(2)"'))), [read(), read("read_each")], [], both(ends("no_answer", "unknown_column_type", 1), says("money(2)"))),
    ("a long type from a later version", Server(reply(ROWS.replace(b'"text"', LONG_TYPE))), [read(), read("read_each")], [], both(ends("no_answer", "unknown_column_type", 1), says("list(text, text"), never_says("newtype"))),
    ("a long type from a later version, in the answer to a write", Server(reply(ROWS.replace(b'"text"', LONG_TYPE))), [write()], [], both(ends("unknown", "unknown_column_type", 1), says("list(text, text"))),
    ("a type from a later version, in the answer to a write", Server(reply(ROWS.replace(b'"text"', b'"money(2)"'))), [write()], [], both(ends("unknown", "unknown_column_type", 1), says("money(2)"))),
    ("a read with a write ID", Server(reply(ROWS)), [read(write_id=OLD_ID), read("read_each", write_id=OLD_ID)], [], both(ends("refused", "not_a_read", 0), nothing_sent)),
    # Kept connections
    ("a connection that's been kept too long", Server(OK), [write(), answered(1), pause(0.5), write()], ["idle_ms=100"], both(ends("worked"), connections(2))),
    ("more connections than it may keep", Server(together(4)), [write()] * 4 + [answered(4)] + [write()] * 4, ["threads=4", "idle_connections=1"], both(ends("worked"), connections(7))),
    ("one dead connection means the others are too", Server(*[together(2)] * 2, hang_up, OK), [write(), write(), answered(2), write()], ["threads=2"], both(ends("worked"), connections(3))),
    ("a request that may take longer than everything else", Server(slowly), [write(time_limit_ms=60_000)], [ONE, "time_limit_ms=200", "extra_wait_ms=100", "total_ms=300"], ends("worked")),
    # A server that never stops, so there's always something to read. Only the time can end it.
    ("rows that never stop", Server(endless(CHUNKED + b"%x\r\n" % len(FIRST_ROW) + FIRST_ROW + b"\r\n", b"10000\r\n" + (b"," + b" " * 1020 + b"[1]") * 64 + b"\r\n")),
     [read("read_each", time_limit_ms=200)], [ONE, "time_limit_ms=200", "extra_wait_ms=100", "total_ms=300"], both(ends("no_answer", "no_reply_in_time"), within(0.3, 10))),
    ("an answer to a write that never stops", Server(endless(CHUNKED, b"1\r\n \r\n" * 10_000)), [write(time_limit_ms=200)], [ONE, "time_limit_ms=200", "extra_wait_ms=100", "total_ms=300"], both(ends("unknown", "no_reply_in_time"), within(0.3, 10))),
    # The same without a race: all of it is there to read, but the last moment for that, 3.2 seconds, has gone by.
    ("the rest of an answer after the last moment", Server(held_up(SIZED_DONE, DONE[9:])), [write(time_limit_ms=200)], [ONE, "extra_wait_ms=1500"], ends("unknown", "no_reply_in_time")),
    # The rest arrives while the app is busy with the first rows, and that lasts until long after the time is up.
    ("an app that's slow over its rows", Server(in_two(SIZED_SLOW, SLOW_ROWS, 72_000)), [read("read_each", {"pause_ms": 150}, time_limit_ms=200)], [ONE, "time_limit_ms=200", "extra_wait_ms=100", "total_ms=300"], both(ends("worked"), rows(11), within(1, 15))),
    ("a cut after some rows", Server(cut_rows), [read("read_each")], [], both(ends("no_answer", "incomplete_answer", 1), rows_before(1, 20_000))),
]


def watch(process, seconds):
    """Waits for a program to end, and gives back the most memory it had, in MB. It's killed when the time is up."""
    # What `wait4` says is no good for this, because it counts what this script had when it started the program.
    # For a moment `/proc` does too, until the new program has taken this one's place.
    most, until, mine = 0, time.monotonic() + seconds, Path("/proc/self/exe").readlink()
    while process.poll() is None:
        try:
            if Path(f"/proc/{process.pid}/exe").readlink() != mine:
                found = re.search(r"VmHWM:\s+(\d+)", Path(f"/proc/{process.pid}/status").read_text())
                most = max(most, int(found[1]) if found else 0)
        except OSError:
            pass
        if time.monotonic() > until:
            process.kill()
        time.sleep(0.003)
    return most / 1024


class Run:
    def __init__(self, driver, folder, case):
        self.name, self.server, asks, settings, check = case
        password = Path(folder) / f"{id(self)}"
        password.write_bytes(PASSWORD.encode() + b"\r\n")
        # Anything else among them is something to wait for, and it can give back one more to ask.
        steps, asks = asks, []
        started = time.monotonic()
        process = subprocess.Popen([driver, self.server.address, "ann", str(password), "first_wait_ms=20", *settings],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.server.client = process
        self.lines, wrong = [], {}
        readers = [threading.Thread(target=lambda: self.lines.extend(process.stdout)), threading.Thread(target=lambda: wrong.update(x=process.stderr.read()))]
        for r in readers:
            r.start()
        for step in steps:
            ask = step if isinstance(step, dict) else step(self)
            if isinstance(ask, dict):
                process.stdin.write((json.dumps({"id": len(asks), **ask}) + "\n").encode())
                process.stdin.flush()
                asks.append(ask)
        process.stdin.close()
        self.megabytes = watch(process, 20)
        self.seconds = time.monotonic() - started
        for r in readers:
            r.join()
        everything = b"".join(self.lines) + wrong["x"]
        self.problem = ""
        try:
            assert process.returncode == 0, f"the driver ended with {process.returncode}: {wrong['x'].decode()[-600:]}"
            for secret in (PASSWORD.encode(), base64.b64encode(b"ann:" + PASSWORD.encode())):
                assert secret not in everything, "the password is in what it wrote"
            self.said = [json.loads(line) for line in self.lines]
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
