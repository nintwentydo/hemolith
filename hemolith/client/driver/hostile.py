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
NEW_PASSWORD = "Trombone-Marmalade-Zeppelin"     # In a request to manage something. No reply may bring it back out.
MADE = "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY"        # One that a server says it made.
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

    def reply(self, body, status=200, extra=None, length=None):
        n = len(body) if length is None else length
        extra = when(status, body) if extra is None else extra
        self.send(b"HTTP/1.1 %d X\r\nContent-Length: %s\r\nHemolith-Request: %s\r\n%s\r\n" % (status, str(n).encode(), self.id, extra) + body)


class Server:
    """Follows `steps`, one for each request, and then the last one again. A step that gives back True keeps the connection."""

    def __init__(self, *steps, whole=True, host="127.0.0.1"):
        self.steps, self.whole, self.seen, self.began, self.lock = steps, whole, [], 0, threading.Lock()
        self.accepted = self.open = 0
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
            with self.lock:
                self.open += 1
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
            finally:
                with self.lock:
                    self.open -= 1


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


def early_refusal(p):
    p.reply(BAD_LOGIN, 401)
    time.sleep(1)


def early_save(p):
    p.reply(SAVED, 500)
    time.sleep(1)


def early_rows(p):
    p.reply(MANY)
    time.sleep(1)


def refuse_and_stop(p):
    """Refuses while the request is still coming, and then neither reads nor closes."""
    time.sleep(0.5)
    p.reply(BAD_LOGIN, 401)
    time.sleep(30)


def when(status, body):
    """The header that Hemolith sends with a 503 that goes away by itself. The format's table says which do."""
    soon = status == 503 and any(b'"%s"' % code.encode() in body for _, code, advice in CODES if advice == "soon")
    return b"Retry-After: 0\r\n" if soon else b""


def nameless(status, body, extra=None):
    extra = when(status, body) if extra is None else extra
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


def let_go(run):
    """Gives the driver time to close what it won't use again, and looks at how many connections are left."""
    until = time.monotonic() + 3
    while run.server.open > 1 and time.monotonic() < until:
        time.sleep(0.005)
    run.left_open = run.server.open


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


def manage(action, **fields):
    return {"do": "manage", "request": {"action": action, **fields}}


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
            assert outcome != "unknown" or run.manages or got["write_id"], "there's no write ID"
            assert not run.manages or "write_id" not in got, "a change has no write ID"
            assert got.get("happened", False) == got.get("message", "").startswith("This write happened."), f"its words and its mark don't agree: {got}"
    return check


def over_the_limit(run):
    assert [(got["outcome"], got["code"]) for got in run.said] == [("no_answer", "over_most_answer_bytes"), ("unknown", "over_most_answer_bytes")], f"it said {run.said}"


def sent(n):
    """How many copies of the request reached the server."""
    def check(run):
        assert len(run.server.seen) == n, f"{len(run.server.seen)} copies were sent"
    return check


def gives(answer):
    def check(run):
        assert [s.get("answer") for s in run.said] == [{**answer, "complete": True}], f"it said {run.said}"
    return check


def both(*checks):
    return lambda run: [c(run) for c in checks] and None


def connections(n):
    def check(run):
        got = len({s[1] for s in run.server.seen})
        assert got == n, f"it used {got} connections"
    return check


def in_turn(*outcomes):
    """How each one ended, where a write and a change are in one run."""
    def check(run):
        assert [s["outcome"] for s in run.said] == list(outcomes), f"it said {run.said}"
    return check


def left_open(n):
    def check(run):
        assert run.left_open == n, f"{run.left_open} connections were still open"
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
BIG_INT = b'{"columns":[{"name":"n","type":"big_int"}],"rows":[[1234567890123456789012345]],"changed":%d,"complete":true}'
NONE = b'{"columns":[{"name":"new","type":"int"}],"rows":[],"changed":0,"complete":true}'


def error(settled, maybe_done, code="odd"):
    return json.dumps({"error": {"code": code, "message": "Odd.", "settled": settled, "maybe_done": maybe_done}}).encode()


SAVED = error(False, True, "saved_without_answer")
NEW_TYPE = b'{"columns":[{"name":"t","type":"money(2)"}]'


def long_answer(end, after=0):
    """An answer of 65,600 bytes, just over what's held before the first rows are given. The last `after` of them are spaces."""
    start = b'{"columns":[{"name":"t","type":"text"}],"rows":['
    row = b'["%s"]' % (b"a" * 100)
    n = (65_600 - after - len(start) - len(end)) // (len(row) + 1)
    body = start + b",".join([row] * n)
    return body + b" " * (65_600 - after - len(body) - len(end)) + end + b" " * after


def cut_first_row(columns):
    """The connection closes in the middle of the first row, after the first piece has been read."""
    return lambda p: p.reply(columns + b',"rows":[["' + b"a" * 200_000, length=300_000)


NO_END, FAILED = long_answer(b'],"changed":0}'), long_answer(b'],"error":{"code":"broke","message":"It broke.","settled":false,"maybe_done":false}}')
SIZED = b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: 65600\r\n\r\n"
END = b'],"changed":0,"complete":true}'
MANY = b'{"columns":[{"name":"n","type":"int"}],"rows":[' + b",".join([b"[1234567]"] * 30_000) + END    # Far more than comes before the first rows are given.
FIRST_ROW = b'{"columns":[{"name":"n","type":"int"}],"rows":[[1]'
SLOW_ROWS = b'{"columns":[{"name":"t","type":"text"}],"rows":[' + b",".join([b'["%s"]' % (b"a" * 7000)] * 11) + b'],"changed":0,"complete":true}'
SIZED_SLOW = b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: %d\r\n\r\n" % len(SLOW_ROWS)
LONG_TYPE = b'"list(' + b", ".join([b"text"] * 60) + b', newtype)"'
OK, OK_ROWS, FULL = reply(DONE), reply(ROWS), error(False, False, "too_many_connections")
CHUNKED = b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nTransfer-Encoding: chunked\r\n\r\n"

CHANGE, OWN, MAKE = manage("create_role", role="orders"), manage("create_user", user="app", password=NEW_PASSWORD), manage("create_user", user="app")
EMPTY = b'{"complete":true}'


def echoes(status, how):
    """Sends the request back in its reply, headers and all, the way a proxy's debug page might."""
    def step(p):
        body = p.body.decode()
        p.reply(how(NEW_PASSWORD, body, p.seen[-1][3].decode()).encode(), status)
        return True
    return step


def an_error(code="odd", message="Odd.", more="", marks='"settled":false,"maybe_done":false'):
    return '{"error":{"code":%s,"message":%s,%s%s}}' % (json.dumps(code), json.dumps(message), marks, more)


ECHOES = [
    ("in its message", 400, lambda secret, body, head: an_error("bad_request_field", f"This isn't right: {body}")),
    ("as its code", 400, lambda secret, body, head: an_error(secret)),
    ("as a code in small letters", 400, lambda secret, body, head: an_error("trombone_marmalade_zeppelin")),
    ("as a detail", 409, lambda secret, body, head: an_error("name_taken", "Taken.", ',"details":{"request":%s}' % body)),
    ("as a field nobody knows", 400, lambda secret, body, head: an_error(more=',"request":%s' % body)),
    ("in quotes, like a name", 404, lambda secret, body, head: an_error("unknown_role", f"There's no role '{secret}'.")),
    ("half of it", 400, lambda secret, body, head: an_error(secret[:12], secret[12:])),
    ("backwards", 400, lambda secret, body, head: an_error("odd", secret[::-1])),
    ("in base64", 400, lambda secret, body, head: an_error("odd", base64.b64encode(secret.encode()).decode())),
    ("with the login", 401, lambda secret, body, head: an_error("bad_login", head)),
    ("on a page", 502, lambda secret, body, head: f"<pre>{head}{body}</pre>"),
    ("as an answer", 200, lambda secret, body, head: body),
    ("as a password it made", 200, lambda secret, body, head: '{"password":%s,"complete":true}' % json.dumps(secret)),
    ("as an error that looks like an answer", 200, lambda secret, body, head: an_error(secret, secret)),
    ("with maybe_done", 500, lambda secret, body, head: an_error(secret, body, "", '"settled":false,"maybe_done":true')),
]


FORMAT = (WORKSPACE / "hemolith/wire/README.md").read_text()
# Every code in the format's table, with its status and what the page says to do about it.
CODES = re.findall(r"^\| (\d{3}) \| `([a-z0-9_]+)` \|.*\| (soon|fix it|same ID|look first) \|$", FORMAT, re.M)
# These can only be about a query, so the library has no words for them in a reply to a change.
ONLY_QUERIES = set("""json_name_twice json_int_too_big json_too_many_digits bad_write_id write_id_too_new time_limit_too_long not_read_only bad_parameter
    bad_parameter_name repeated_parameter wrong_type bad_text overflow underflow inexact out_of_range no_time_zone too_long write_id_too_old write_id_reused
    delete_blocked out_of_time too_many_rows too_many_parameters row_too_big reply_too_big damaged_reply structure_busy structure_changed cache_busy
    maybe_saved database_stopped not_kept lost_request""".split())


def by_code(p):
    """Refuses with the code and the status that the role is called."""
    status, code = json.loads(p.body)["role"].split(" ")
    p.reply(error(False, False, code), int(status))
    return True


def as_in_the_table(run):
    lines = re.findall(r"^\| [45]\d\d \| `", FORMAT, re.M)
    assert len(CODES) == len(lines) > 80, f"it only found {len(CODES)} codes on the page, and there are {len(lines)}"
    for (status, code, advice), got in zip(CODES, sorted(run.said, key=lambda s: s["id"])):
        copies = sum(json.loads(s[4])["role"] == f"{status} {code}" for s in run.server.seen)
        assert copies == (2 if advice == "soon" else 1), f"{code} was sent {copies} times"
        assert got["code"] == ("unknown_refusal" if code in ONLY_QUERIES else code), f"{code} came out as {got['code']}"
        assert got["outcome"] == ("unknown" if advice == "look first" or status == "500" else "refused"), f"{code} ended as {got['outcome']}"


def by_code_and_unsure(p):
    status, code = json.loads(p.body)["role"].split(" ")
    p.reply(error(False, True, code), int(status))
    return True


# Only an error that knows that nothing happened may say any of this.
SURE = ("refused", "Refused", "othing changed", "othing was sent", "never started", "o answer", "didn't happen")


def all_unsure(run):
    for (status, code, _), got in zip(CODES, sorted(run.said, key=lambda s: s["id"])):
        copies = sum(json.loads(s[4])["role"] == f"{status} {code}" for s in run.server.seen)
        assert (got["outcome"], copies) == ("unknown", 1), f"{code} ended as {got['outcome']}, and was sent {copies} times"


def managed_cases():
    unknown = both(ends("unknown", tries=1), sent(1), says("may or may not have happened"), never_says("write ID", "exactly the same", *SURE))
    refused = lambda code, tries=1: both(ends("refused", code, tries), sent(tries), never_says("may or may not"))
    # Whatever came back wasn't a refusal of this very request, so it may have happened. It's never sent a second time.
    for what, step in [
        ("nothing", hang_up), ("half a reply", lambda p: p.reply(EMPTY, length=len(EMPTY) + 9)), ("a proxy's page", reply(b"<html>Bad gateway</html>", 502)),
        ("no end", reply(b"{}")), ("someone else's reply", raw(b"HTTP/1.1 200 OK\r\nContent-Length: 17\r\nHemolith-Request: x-1\r\n\r\n" + EMPTY)),
        ("a reply with no name", raw(nameless(200, EMPTY))), ("a refusal with no name", raw(nameless(409, error(False, False, "name_taken")))),
        ("a full server", raw(nameless(503, FULL))), ("a settled refusal of something else", raw(nameless(409, SETTLED, b"Hemolith-Request: x-1\r\n"))),
        ("maybe_done", reply(error(False, True, "not_saved"), 500)), ("maybe_done and busy", reply(error(False, True, "management_busy"), 503)),
        ("a 500 that's sure", reply(error(False, False), 500)), ("no marks", reply(b'{"error":{"code":"name_taken","message":"Taken."}}', 409)),
        ("an answer to a list", reply(b'{"roles":[],"complete":true}')), ("an error with the status 200", reply(error(False, False, "name_taken"))),
    ]:
        yield f"a change that gets {what}", Server(step, reply(EMPTY)), [CHANGE], [], unknown
    yield "a change that gets nothing in time", Server(silent), [CHANGE], ["time_limit_ms=200", "extra_wait_ms=100", "total_ms=1000"], both(unknown, within(0.2, 15))
    # These surely did nothing, so another try is safe.
    yield "a change that meets a busy server", Server(reply(error(False, False, "management_busy"), 503), reply(error(False, False, "too_busy"), 503), reply(EMPTY)), [CHANGE], [], both(ends("worked"), sent(3), gives({}))
    yield "a change that waits as long as it's told", Server(reply(error(False, False, "management_busy"), 503, b"Retry-After: 1\r\n"), reply(EMPTY)), [CHANGE], [], both(ends("worked"), gap(1.0, 10))
    yield "a change that's busy, and then lost", Server(reply(error(False, False, "management_busy"), 503), hang_up, reply(EMPTY)), [CHANGE], [], both(ends("unknown", "lost_connection", 2), sent(2))
    yield "a change that meets a busy server every time", Server(reply(error(False, False, "management_busy"), 503)), [CHANGE], ["tries=3"], refused("management_busy", 3)
    for code in ["not_saved", "ids_run_out", "random_failed", "no_users"]:
        yield f"a change that gets {code}", Server(reply(error(False, False, code), 503)), [CHANGE], [], refused(code)
    yield "a change that's refused", Server(reply(error(False, False, "name_taken"), 409)), [CHANGE], [], both(refused("name_taken"), says("a role called 'orders'"), never_says("Odd."))
    yield "a change that's cut before all of it went", Server(hang_up, whole=False), [manage("create_user", user="app", roles=["r" * 5000] * 1000)], ["tries=2"], ends("no_answer", "lost_connection", 2)
    yield "a change with a code from a later version", Server(reply(error(False, False, "brand_new"), 409)), [CHANGE], [], both(refused("unknown_refusal"), never_says("brand_new"))
    yield "a change never uses a kept connection", Server(OK, reply(EMPTY)), [write(), answered(1), CHANGE], [ONE], both(in_turn("worked", "worked"), connections(2))
    # No later change would use it, so a client that only makes changes would fill the server by itself.
    yield "a change's connection isn't kept", Server(OK, *[reply(EMPTY)] * 2, reply(error(False, False, "name_taken"), 409), OK), [write(), answered(1), CHANGE, CHANGE, CHANGE, answered(4), let_go, write()], [ONE], both(in_turn("worked", "worked", "worked", "refused", "worked"), connections(4), left_open(1))
    yield "every code in the format's table", Server(by_code), [manage("create_role", role=f"{status} {code}") for status, code, _ in CODES], ["tries=2", "longest_wait_ms=20"], as_in_the_table
    yield "every code in the format's table, when it may have happened", Server(by_code_and_unsure), [manage("create_role", role=f"{status} {code}") for status, code, _ in CODES], ["tries=2"], both(all_unsure, never_says(*SURE))
    # A list is a read.
    yield "a list that's cut", Server(hang_up, lambda p: p.reply(b'{"roles":[]', length=99), reply(b'{"roles":[],"complete":true}')), [manage("list_roles")], [], both(ends("worked"), gives({"roles": []}), sent(3))
    yield "a list that nobody answers", Server(hang_up), [manage("list_users")], ["tries=3"], ends("no_answer", "lost_connection", 3)
    yield "a manager with nothing about what it hands out", Server(reply(b'{"users":[{"name":"m","kind":"manager","roles":[]}],"complete":true}')), [manage("list_users")], ["tries=2"], ends("no_answer", "bad_answer", 2)
    yield "a list that's the wrong one", Server(reply(b'{"users":[],"complete":true}')), [manage("list_roles")], ["tries=2"], ends("no_answer", "bad_answer", 2)
    # A password that Hemolith made.
    yield "a password that was made", Server(reply(json.dumps({"password": MADE, "complete": True}).encode())), [MAKE], [], both(ends("worked"), gives({"password": MADE}))
    for what, body in [("half of one", {"password": MADE[:12], "complete": True}), ("one with a line break", {"password": MADE + "\n" + MADE, "complete": True}), ("one that has no end", {"password": MADE}),
                       ("an empty one", {"password": "", "complete": True}), ("none", {"complete": True}), ("one that's a number", {"password": 1, "complete": True}), ("someone else's removal", {"removed": ["x"], "complete": True})]:
        yield f"a password that was made, and {what} came", Server(reply(json.dumps(body).encode())), [MAKE], [], both(unknown, never_says(MADE[:12]))
    yield "a removal of someone else", Server(reply(b'{"removed":["other"],"complete":true}')), [manage("remove_user", user="app")], [], unknown
    for how, status, text in ECHOES:
        yield f"a password that comes back {how}", Server(echoes(status, text)), [OWN], [], both(sent(1), never_says("rombone", "enoppelin", "eppelin", "rmalad", "ROMBONE", PASSWORD))


maybe = both(says("may or may not have happened"), never_says("This write happened"))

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
    ("a row that never ends", Server(endless(CHUNKED + b"10000\r\n" + (COLUMNS + b'[1,"').ljust(65536, b"a") + b"\r\n", b"10000\r\n" + b"a" * 65536 + b"\r\n")), [read("read_each")], [ONE], both(ends("no_answer", "bad_answer"), says("too long"))),
    ("columns that never end", Server(endless(CHUNKED, b'10000\r\n{"columns":['.ljust(65543, b" ") + b"\r\n")), [read("read_each")], [ONE], ends("no_answer", "bad_answer")),
    ("an answer that never ends", Server(endless(CHUNKED, b"10000\r\n" + b" " * 65536 + b"\r\n")), [read()], [ONE, "most_answer_bytes=3000000"], ends("no_answer", "over_most_answer_bytes")),
    # Reading all of these rows would take a few hundred megabytes, and it's clear by then that they're no use.
    ("too many small rows", Server(endless(CHUNKED + b"%x\r\n" % len(FIRST_ROW) + FIRST_ROW + b"\r\n", b"10000\r\n" + b",[1]" * 16_384 + b"\r\n")), [read(), write()], [ONE, "most_answer_bytes=15000000"], over_the_limit),
    ("an answer just over the limit", Server(in_two(b"HTTP/1.1 200 OK\r\nHemolith-Request: NAME\r\nContent-Length: 3000001\r\n\r\n", ROWS + b" " * (3_000_001 - len(ROWS)), 2_999_000)), [read()], ["most_answer_bytes=3000000"], ends("no_answer", "over_most_answer_bytes", 1)),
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
    ("a code that never means nothing happened", Server(reply(error(False, False, "saved_without_answer"), 409)), [write()], [], both(ends("unknown", "saved_without_answer", 1), maybe)),
    ("a write that's saved, and its answer couldn't be written", Server(reply(SAVED, 500)), [write()], [], both(ends("unknown", "saved_without_answer", 1), says("This write happened."), never_says("may or may not"))),
    ("a write that's saved, from a server that never had all of it", Server(early_save, whole=False), [write("add 1", parameters={"a": "x" * 8_000_000})], [], both(ends("unknown", "saved_without_answer", 1), maybe)),
    ("a change to users that's saved, and its answer couldn't be written", Server(reply(SAVED, 500)), [CHANGE], [], both(ends("unknown", "saved_without_answer", 1), maybe)),
    ("a write that's saved, with no name", Server(raw(nameless(500, SAVED))), [write()], [ONE], both(ends("unknown", "wrong_reply"), maybe)),
    ("a write ID that came before with something else", Server(reply(error(False, False, "write_id_reused"), 409)), [write(write_id=OLD_ID)], [], both(ends("unknown", "write_id_reused", 1), never_says("may or may not", "This write happened"))),
    ("a saved reply that's damaged", Server(reply(error(False, True, "damaged_reply"), 500)), [write()], [], both(ends("unknown", "damaged_reply", 1), says("may or may not have happened"), never_says("This write happened"))),
    ("settled after nobody knows", Server(hang_up, reply(SETTLED, 409)), [write()], [], ends("refused", "taken", 2)),
    ("busy after nobody knows", Server(hang_up, reply(BUSY, 503)), [write()], ["tries=2"], both(ends("unknown", "too_busy", 2), says("An earlier copy of it may have worked, and the last one was refused: Too busy.", "send exactly the same write again"))),
    ("busy every time", Server(reply(BUSY, 503)), [write()], ["tries=3"], ends("refused", "too_busy", 3)),
    # The same code with nothing that says when. Somebody has to look at the server first.
    ("a database that can't be opened", Server(reply(error(False, False, "database_unavailable"), 503, b"")), [write(), read(), CHANGE], [], both(ends("refused", "database_unavailable", 1), sent(3))),
    ("a busy server from a later version", Server(reply(error(False, False, "brand_new"), 503, b"Retry-After: 0\r\n"), OK), [write()], [], both(ends("worked", tries=2), same_bytes)),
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
    ("stopping at a row of an answer that's already gone wrong", Server(in_two(SIZED, long_answer(b""), 60_000)), [read("read_each", {"stop_after": 1})], [ONE], both(ends("no_answer", "bad_answer"), rows_before(0, 0))),
    # Here the end came with the rows, and there are only spaces after it. The app wants to stop at the first row, and that can't make it end well.
    *((f"stopping at a row when {what} came with it", Server(in_two(SIZED, long_answer(end, 50), 65_560)), [read("read_each", {"stop_after": 1})], [ONE], both(ends(*ended, 1), rows_before(0, 0))) for what, end, ended in [
        ("an error", b'],"error":{"code":"broke","message":"It broke.","settled":false,"maybe_done":false}}', ("refused", "broke")),
        ("an end that was never said", b'],"changed":0}', ("no_answer", "bad_answer")), ("a change", b'],"changed":1,"complete":true}', ("no_answer", "bad_answer"))]),
    ("a cut in the first row, and then an answer with another column and no rows", Server(cut_first_row(ROWS[:ROWS.index(b',"rows"')].replace(b'"t"', b'"old"')), reply(NONE)), [read("read_each")], ["tries=2"], both(ends("worked", tries=2), gives(json.loads(NONE)))),
    ("a type from a later version, and then a cut in the first row", Server(cut_first_row(NEW_TYPE), OK_ROWS), [read("read_each")], ["tries=2"], both(ends("worked", tries=2), rows(1))),
    ("an answer of 30,000 rows", Server(reply(MANY)), [read(), read("read_each")], [ONE], both(ends("worked"), rows(30_000))),
    ("stopping early", Server(cut_rows, OK), [read("read_each", {"stop_after": 3}), write()], [ONE], both(ends("worked"), rows(3), connections(2))),
    ("a change that answers a read", Server(reply(DONE)), [read(), read("read_each")], [], ends("no_answer", "bad_answer", 1)),
    ("a read that says it changed something", Server(reply(ROWS.replace(b'"changed":0', b'"changed":3'))), [read(), read("read_each")], [], ends("no_answer", "bad_answer", 1)),
    ("a type from a later version", Server(reply(ROWS.replace(b'"text"', b'"money(2)"'))), [read(), read("read_each")], [], both(ends("no_answer", "unknown_column_type", 1), says("money(2)"))),
    # A new type can have rules of its own. No type here could have this number.
    ("a type from a later version with 25 digits", Server(reply(BIG_INT % 0)), [read(), read("read_each")], [], both(ends("no_answer", "unknown_column_type", 1), says("big_int"))),
    ("a type from a later version with 25 digits, in the answer to a write", Server(reply(BIG_INT % 1)), [write()], [], both(ends("unknown", "unknown_column_type", 1), says("This write happened.", "big_int"))),
    ("a long type from a later version", Server(reply(ROWS.replace(b'"text"', LONG_TYPE))), [read(), read("read_each")], [], both(ends("no_answer", "unknown_column_type", 1), says("list(text, text"), never_says("newtype"))),
    ("a long type from a later version, in the answer to a write", Server(reply(ROWS.replace(b'"text"', LONG_TYPE))), [write()], [], both(ends("unknown", "unknown_column_type", 1), says("This write happened.", "list(text, text"), never_says("may or may not"))),
    ("a type from a later version, in the answer to a write", Server(reply(ROWS.replace(b'"text"', b'"money(2)"'))), [write()], [], both(ends("unknown", "unknown_column_type", 1), says("This write happened.", "money(2)"), never_says("may or may not"))),
    # The same type proves nothing if the end of the answer is missing or wrong, or if it's a refusal that says so.
    *((f"a type from a later version, and then {what}", Server(reply(NEW_TYPE + end)), [write()], ["tries=2"], both(ends("unknown", "bad_answer", 2), maybe)) for what, end in [
        ("nothing", b"}"), ("no mark at the end", b',"rows":[],"changed":0}'), ("a mark that says no", b',"rows":[],"complete":false}'), ("half its rows", b',"rows":['),
        ("something after the end", b',"rows":[],"changed":0,"complete":true}{}'), ("a field after the mark", b',"rows":[],"changed":0,"complete":true,"next":1}'),
        ("an error", b',"rows":[],' + SETTLED[1:]), ("an error and the mark", b',"rows":[],"error":{},"complete":true}')]),
    ("a type from a later version, and then a cut", Server(lambda p: p.reply(ROWS.replace(b'"text"', b'"money(2)"'), length=1000)), [write()], ["tries=2"], both(ends("unknown", "incomplete_answer", 2), maybe)),
    ("many rows of a type from a later version", Server(reply(MANY.replace(b'"int"', b'"money(2)"'))), [read("read_each")], [], both(ends("no_answer", "unknown_column_type", 1), rows_before(0, 0))),
    ("a type from a later version and then nothing, in a read", Server(reply(NEW_TYPE + b"}")), [read()], ["tries=2"], ends("no_answer", "bad_answer", 2)),
    ("a type from a later version, after a lost answer", Server(hang_up, reply(NEW_TYPE + b',"rows":[],"changed":0,"complete":true}')), [write()], ["tries=2"], both(ends("unknown", "unknown_column_type", 2), says("This write happened."))),
    ("a refusal with the library's own code", Server(reply(error(True, False, "unknown_column_type"), 409)), [write()], [], both(ends("unknown", "unknown_column_type", 1), maybe)),
    ("a 500 with the library's own code", Server(reply(error(False, True, "unknown_column_type"), 500)), [write()], [], both(ends("unknown", "unknown_column_type", 1), maybe)),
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
    # The rest arrives while the app is busy with the first rows, and that lasts until long after the time is up.
    ("an app that's slow over its rows", Server(in_two(SIZED_SLOW, SLOW_ROWS, 72_000)), [read("read_each", {"pause_ms": 150}, time_limit_ms=200)], [ONE, "time_limit_ms=200", "extra_wait_ms=100", "total_ms=300"], both(ends("worked"), rows(11), within(1, 15))),
    ("a cut after some rows", Server(cut_rows), [read("read_each")], [], both(ends("no_answer", "incomplete_answer", 1), rows_before(1, 20_000))),
    # Some rows are out by the time that these go wrong, so it can't start again, and it can't end well.
    *((f"{what}, after some rows", Server(reply(MANY[:-len(END)] + rest)), [read("read_each")], [], both(ends(*ended, 1), rows_before(1, 30_000))) for what, rest, ended in [
        ("an error", b'],"error":{"code":"broke","message":"It broke.","settled":false,"maybe_done":false}}', ("refused", "broke")),
        ("half a row", b",[1", ("no_answer", "bad_answer")), ("a row that's too wide", b",[1,2]" + END, ("no_answer", "bad_answer")), ("no mark at the end", b'],"changed":0}', ("no_answer", "bad_answer")),
        ("something after the end", END + b"{}", ("no_answer", "bad_answer")), ("the answer to a change", END.replace(b"0", b"2"), ("no_answer", "bad_answer"))]),
    ("rows from a server that never had all of the request", Server(early_rows, whole=False), [read("read_each", parameters={"a": "x" * 8_000_000})], [ONE], both(ends("no_answer", "lost_connection", 1), rows_before(0, 0))),
    *managed_cases(),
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
        self.manages = any(isinstance(a, dict) and a["do"] == "manage" for a in asks)
        password = Path(folder) / f"{id(self)}"
        password.write_bytes(PASSWORD.encode() + b"\r\n")
        # Anything else among them is something to wait for, and it can give back one more to ask.
        steps, asks = asks, []
        started = time.monotonic()
        process = subprocess.Popen([driver, self.server.address, "ann", str(password), "first_wait_ms=20", *settings],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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
            for secret in (PASSWORD.encode(), base64.b64encode(b"ann:" + PASSWORD.encode()), NEW_PASSWORD.encode(), base64.b64encode(NEW_PASSWORD.encode())):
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
