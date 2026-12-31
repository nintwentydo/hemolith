#!/usr/bin/env python3
"""Runs the real command-line tool and checks what it writes, what it ends with, and what it never shows.

Most checks use the stand-in, a server with no database behind it. The ones about lost replies and odd
answers have a small server of their own that follows a script. Every example in hemolith/cli/README.md is
run too. Python reads the output back, so the tool isn't its own judge.

Every run is searched for passwords: what it wrote, its line in the list of processes, and its home folder. The
commands for users, roles and databases have a script of their own, `manage.py`.

Usage: checks.py [--tool PATH] [--stand-in PATH] [--only WORDS]
"""

import argparse
import base64
import csv
import http.client
import io
import itertools
import json
import os
import pty
import random
import re
import resource
import select
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import traceback
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(WORKSPACE / "hemolith/server/checks"), str(WORKSPACE / "hemolith/client/driver")]
import client  # noqa: E402
import hostile  # noqa: E402

SECRET = "plover pie: 100% ü"
# Everything that could act on a terminal, apart from the line endings that the tool writes itself.
UNSAFE = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
# Every one of them, and the line ending too. The last of these change the order that text shows in.
EVERY_UNSAFE = "".join(chr(c) for c in (*range(0x20), *range(0x7F, 0xA0), 0x61C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)))
NASTY = ["", " ", "null", 'a"b', "a,b", "a\nb", "a\r\nb", "\x1b[2J\x1b]0;title\x07", "\x9b31m", "\x7f\x00\x08", "\u202eabc\u202c", "\u2066x\u2069\u200f\u061c",
         "\\", "\\n", "'", "é", "日本語", "👩‍👩‍👧", "\u2028", " both ", "=1+1", "a\tb", "\ufeff", EVERY_UNSAFE]
MARKS = b',"settled":false,"maybe_done":false}}'
ROW_ID = "019b7e00-0000-7000-8000-000000000001"

CHECKS = []
MANAGING = ("user", "role", "database")
# What only a change that surely did nothing may say.
SURE = re.compile("(?i)refused|nothing (was )?(changed|sent)|no answer|didn't happen")
# What Hemolith makes when nobody chose a password. Nothing else that these checks show looks like one.
MADE = re.compile("(?<![A-Za-z0-9])[A-Za-z0-9]{32}(?![A-Za-z0-9])")


def check(f):
    CHECKS.append(f)
    return f


class Watch:
    """Reads a program's line in the list of processes for as long as it runs."""

    def __init__(self, pid):
        self.seen, self.done = b"", threading.Event()
        self.thread = threading.Thread(target=self.look, args=(pid,), daemon=True)
        self.thread.start()

    def look(self, pid):
        while True:
            for path in (f"/proc/{pid}/cmdline", f"/proc/{pid}/comm"):
                try:
                    got = Path(path).read_bytes()
                except OSError:
                    got = b""
                if got not in self.seen:
                    self.seen += got + b"\n"
            if self.done.wait(0.01):
                return

    def end(self):
        self.done.set()
        self.thread.join()
        return self.seen.decode("utf-8", "replace")


class Bench:
    """What the checks share: the tool, the stand-in and its password."""

    def __init__(self, tool, server, folder):
        self.tool, self.server, self.folder = str(tool), server, folder
        self.password = server.passwords["ann"]
        # Every password that may never show up in what the tool writes.
        self.secrets = {self.password, SECRET}
        self.home = folder / "nothing here"
        self.home.mkdir(exist_ok=True)
        self.file = self.write("password", self.password + "\n")
        self.other = self.write("other", SECRET + "\n")

    def write(self, name, text, mode=0o600):
        path = self.folder / name
        path.write_bytes(text.encode())
        path.chmod(mode)
        return str(path)

    def env(self, port=None, **more):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HEMOLITH")}
        env.update(HEMOLITH_SERVER=f"127.0.0.1:{port or self.server.port}", HEMOLITH_USER="ann", HEMOLITH_DATABASE="shop", HOME=str(self.home), TMPDIR=str(self.home), **more)
        return env

    def search(self, args, out, said, listed):
        """Looks for passwords in everything that one run left behind. The only one that may be there is one that Hemolith just made."""
        made = MADE.findall(out + said)
        if args[:1] == ("user",) and args[1:2] in (("add",), ("password",)) and made:
            # A terminal shows both together.
            line = made[0] in said.split("\n") if out == "" else out == made[0] + "\n"
            assert line and len(made) == 1, f"the password wasn't on a line of its own: {out!r} and {said!r}"
        else:
            assert args[:1] not in [(m,) for m in MANAGING] or not made, f"there's a password in this: {out!r} and {said!r}"
        for secret in self.secrets:
            assert secret not in out + said, f"a password is in what {args} wrote"
            assert secret not in listed or any(secret in a for a in args), f"a password was in the list of processes for {args}"
        self.secrets.update(made)
        left = [str(p) for p in self.home.rglob("*")]
        assert not left, f"{args} left files behind: {left}"

    def run(self, *args, port=None, stdin=None, password=True, env=None, stdout=subprocess.PIPE, timeout=30):
        """Runs the tool once, and gives back its exit code, what it wrote, and what it said."""
        words = 2 if args[:1] in [(m,) for m in MANAGING] else 1
        if password:
            args = (*args[:words], "--password-file", self.other if port else self.file, *args[words:])
        env = {k: v for k, v in {**self.env(port), **(env or {})}.items() if v is not None}
        p = subprocess.Popen([self.tool, *args], env=env, stdout=stdout, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, cwd=self.home)
        watch = Watch(p.pid)
        try:
            out, said = p.communicate(stdin, timeout)
        except BaseException:
            p.kill()
            p.communicate()
            raise
        finally:
            listed = watch.end()
        out, said = (out or b"").decode("utf-8"), said.decode("utf-8")
        self.search(args, out, said, listed)
        assert p.returncode != 4 or words == 1 or not SURE.search(said), f"nobody knows, and it sounds sure: {said}"
        return p.returncode, out, said


class Terminal:
    """The tool in a terminal, with what's typed and what shows."""

    def __init__(self, bench, *args, port=None, env=None, cwd=None):
        self.master, slave = pty.openpty()
        self.process = subprocess.Popen(["setsid", "--ctty", bench.tool, *args], env={**bench.env(port), **(env or {})}, stdin=slave, stdout=slave, stderr=slave, cwd=cwd or bench.home)
        self.watch, self.bench, self.args = Watch(self.process.pid), bench, args
        os.close(slave)
        self.shown, self.closed, self.all = "", False, ""

    def read(self, seconds):
        """Whether anything came. `closed` is set once the tool has gone and all it wrote has been read."""
        if not select.select([self.master], [], [], seconds)[0]:
            return False
        try:
            got = os.read(self.master, 65536)
        except OSError:
            got = b""
        self.closed = not got
        self.all += got.decode("utf-8", "replace")
        # A terminal adds a `\r` to each `\n`.
        self.shown = re.sub("\r+\n", "\n", self.shown + got.decode("utf-8", "replace"))
        return bool(got)

    def wait_for(self, words, seconds=20):
        """Waits for some words, and gives back everything that came before them and since the last wait."""
        until = time.monotonic() + seconds
        while words not in self.shown:
            assert time.monotonic() < until and self.read(until - time.monotonic()), f"{words!r} never came. This did: {self.shown!r}"
        before, self.shown = self.shown.split(words, 1)
        return before

    def hides_typing(self):
        return not termios.tcgetattr(self.master)[3] & termios.ECHO

    def type(self, text):
        os.write(self.master, text.encode())

    def end(self, seconds=20):
        """Its exit code, and the rest of what it showed."""
        until = time.monotonic() + seconds
        while not self.closed and time.monotonic() < until:
            self.read(until - time.monotonic())
        if not self.closed:
            self.process.kill()
            raise AssertionError(f"it didn't end. This was the last of it: {self.shown!r}")
        self.process.wait(20)
        os.close(self.master)
        self.bench.search(self.args, "", re.sub("\r+\n", "\n", self.all), self.watch.end())
        return self.process.returncode, self.shown


def new_id():
    """A write ID, which is a version 7 UUID."""
    return str(uuid.UUID(int=time.time_ns() // 1_000_000 << 80 | 7 << 76 | 2 << 62 | random.getrandbits(62)))


def ends(got, code, *words):
    """Checks an exit code, and that what it said has these words."""
    assert got[0] == code, f"it ended with {got[0]} and not {code}, and said: {got[2][:400]!r}"
    for w in words:
        assert w in got[2], f"it didn't say {w!r}, but: {got[2][:400]!r}"
    return got


def width(text):
    """How many columns text takes on a terminal, for the characters used here."""
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def as_json(value):
    return json.dumps({"text": value})


def nasty_parameters():
    return [a for i, value in enumerate(NASTY) for a in ("--param-json", f"p{i}={as_json(value)}")]


# --- Formats --------------------------------------------------------------------------------------------


@check
def json_is_what_the_server_sent(b):
    for query, parameters in [("rows 3", {}), ("rows 5000", {}), ("lists", {}), (f"references {ROW_ID}", {}), ("echo", {"a": {"float": 0.1}, "b": {"decimal": "1.10"}, "c": 2**63 - 1, "d": {"json": {"x": [1, 1.10]}}})]:
        status, body = b.server.client().send(json.dumps({"database": "shop", "query": query, "parameters": parameters}))
        assert status == 200
        code, out, said = b.run("run", f"select {query}", "--format", "json", *[a for k, v in parameters.items() for a in ("--param-json", f"{k}={json.dumps(v)}")])
        assert (code, said) == (0, "") and out == body.decode() + "\n", f"{query} came out differently"
    assert json.loads(b.run("run", "change 3", "--format", "json")[1]) == {"changed": 3, "complete": True}
    code, out, _ = b.run("run", "select echo", *nasty_parameters(), "--format", "json")
    assert code == 0 and not UNSAFE.search(out) and out.count("\n") == 1
    assert json.loads(out)["rows"] == [NASTY], "text changed on the way"


@check
def json_inside_json_stays_on_one_line(b):
    code, out, _ = b.run("run", "select echo", "--param-json", 'j={"json":{"a":\r\n\t[1,"\x7f\u202e"]}}', "--format", "json")
    assert code == 0 and not UNSAFE.search(out) and out.count("\n") == 1
    assert json.loads(out)["rows"] == [[{"a": [1, "\x7f\u202e"]}]]


@check
def csv_reads_back(b):
    for query in ("rows 3", "rows 5000"):
        rows = b.server.client().ask(query)
        code, out, said = b.run("run", f"select {query}", "--format", "csv")
        assert (code, said) == (0, "")
        got = list(csv.reader(io.StringIO(out, newline="")))
        assert got == [[c["name"] for c in rows["columns"]]] + [[str(v) for v in r] for r in rows["rows"]]
        assert out.count("\r\n") == len(got) == out.count("\n"), "a line didn't end with CRLF"
    # Into a file or a pipe, every value is exactly as it was.
    code, out, _ = b.run("run", "select echo", *nasty_parameters(), "--param-json", "gone=null", "--format", "csv")
    names, values = csv.reader(io.StringIO(out, newline=""), strict=True)
    assert code == 0 and values == NASTY + [""], "a value changed on the way"
    # Python can't tell a missing value from empty text, so look at the bytes.
    assert out.split("\r\n", 1)[1].startswith('"",') and out.endswith(",\r\n")


@check
def csv_writes_every_type(b):
    given = {"yes": ("true", "true"), "n": ("9223372036854775807", "9223372036854775807"), "d": ('{"decimal":"-0.50"}', "-0.50"), "f": ('{"float":"1e300"}', "1e+300"),
             "day": ('{"date":"0001-01-01"}', "0001-01-01"), "t": ('{"time":"09:30:00.5"}', "09:30:00.5"), "at": ('{"timestamp":"2026-12-31T20:30:00+11:00"}', "2026-12-31T09:30:00Z"),
             "b": ('{"bytes":"00ff"}', "00ff"), "j": ('{"json":{"a": "x"}}', '{"a": "x"}'), "id": ('{"id":"019b7e00-0000-7000-8000-000000000001"}', "019b7e00-0000-7000-8000-000000000001")}
    code, out, said = b.run("run", "select echo", *[a for k, (v, _) in given.items() for a in ("--param-json", f"{k}={v}")], "--format", "csv")
    assert code == 0, said
    names, values = csv.reader(io.StringIO(out, newline=""))
    whole = b.server.client().ask("echo", {"f": {"float": "1e300"}})["rows"][0][0]
    wanted = {**{k: v for k, (_, v) in given.items()}, "f": str(whole)}
    assert dict(zip(names, values)) == wanted, f"{dict(zip(names, values))}"
    code, out, _ = b.run("run", "select lists", "--format", "csv")
    names, values = csv.reader(io.StringIO(out, newline=""))
    assert [json.loads(v) for v in values] == b.server.client().ask("lists")["rows"][0]
    # The second row is in a table that this login can't see, and that isn't the same as no table.
    code, out, _ = b.run("run", f"select references {ROW_ID}", "--format", "csv")
    values = [row[0] for row in csv.reader(io.StringIO(out, newline=""))][1:]
    assert values == [f'{{"table":"Post","id":"{ROW_ID}"}}', f'{{"table":null,"id":"{ROW_ID}"}}'], f"{values}"


@check
def tables_line_up(b):
    names = ["a", "日本", "long name", "n"]
    values = ["日本語", "é", "x", "12345"]
    code, out, _ = b.run("run", "select echo", *[a for n, v in zip(names[:3], values) for a in ("--param", f"{n}={v}")], "--param-json", "n=12345", "--param-json", "gone=null")
    head, line, row, count = out.splitlines()
    assert code == 0 and count == "(1 row)"
    bars = lambda text: [width(text[:m.start()]) for m in re.finditer(r"[|+]", text)]
    assert bars(head) == bars(line) == bars(row), f"it's out of line:\n{out}"
    assert [c.strip() for c in row.split("|")] == [*values, "null"]
    # Numbers line up on the right.
    code, out, _ = b.run("run", "select rows 12")
    assert [l[-9:] for l in out.splitlines()[2:-1]] == [f" {i:8}" for i in range(12)] and out.endswith("\n(12 rows)\n")


@check
def a_terminal_is_safe(b):
    rows = COLUMNS_WITH_ESCAPES + b'[["\\u001b[2J\\u009b\\u202e"]],"changed":0,"complete":true}'
    server = hostile.Server(hostile.reply(rows))
    for form in ("table", "csv", "json"):
        t = Terminal(b, "run", "select x", "--format", form, "--password-file", b.other, port=server.port)
        code, shown = t.end()
        assert code == 0 and not UNSAFE.search(shown), f"{form} let this through: {shown!r}"
        assert "\\u001b[2J\\u009b\\u202e" in shown, f"{form} hid what was there: {shown!r}"
        assert "\\u001b[1m" in shown or "\\n" in shown
    server = hostile.Server(hostile.reply(COLUMNS_WITH_ESCAPES + b'[[%s]],"changed":0,"complete":true}' % json.dumps(EVERY_UNSAFE).encode()))
    for form in ("table", "csv", "json"):
        code, shown = Terminal(b, "run", "select x", "--format", form, "--password-file", b.file, port=server.port).end()
        assert code == 0 and not UNSAFE.search(shown), f"{form} let through {UNSAFE.findall(shown)}"
        missing = [c for c in EVERY_UNSAFE if ord(c) >= 0x7F and f"\\u{ord(c):04x}" not in shown]
        assert not missing, f"{form} hid {missing}"
    # A server's own words, and the name in a prompt.
    server = hostile.Server(hostile.reply(b'{"error":{"code":"\\u001b[31mx","message":"a\\u001b]0;t\\u0007b\\u202ec"' + MARKS, 400))
    code, out, said = ends(b.run("run", "select x", port=server.port), 1, "\\u001b]0;t\\u0007b\\u202ec")
    assert not UNSAFE.search(said)
    t = Terminal(b, "run", "select x", env={"HEMOLITH_USER": "a\x1b[2Jb"})
    t.wait_for("a\\u001b[2Jb")
    t.type("x\n")
    assert not UNSAFE.search(t.end()[1])
    t = Terminal(b, "shell", "--password-file", b.file, env={"HEMOLITH_DATABASE": "a\x1b[2Jb"})
    assert "\x1b" not in t.wait_for("> ")
    t.type("exit\n")
    t.end()


@check
def nobody_else_can_write_a_line_of_ours(b):
    """Text from outside could hold a line break, and then something that looks like a line from the tool."""
    fake = "hemolith-cli: 1 row changed."
    body = json.dumps({"error": {"code": f"bad\n{fake}", "message": f"hi\n{fake}\r\n{fake}", "settled": False, "maybe_done": False}}).encode()
    unsure = body.replace(b'"maybe_done": false', b'"maybe_done": true')
    for reply, code in ((hostile.reply(body, 400), 1), (hostile.reply(unsure, 500), 4)):
        server = hostile.Server(reply)
        got = ends(b.run("run", "add 1", port=server.port), code, "hi\\nhemolith-cli", "Code: bad\\nhemolith-cli")
        assert not re.search(f"^{re.escape(fake)}", got[2], re.M), f"it has a fake line: {got[2]!r}"
        code, shown = Terminal(b, "run", "add 1", "--password-file", b.file, port=server.port).end()
        assert "hi\\nhemolith-cli" in shown and not re.search(f"^{re.escape(fake)}", shown, re.M), f"it has a fake line: {shown!r}"
    typed = f"x\n{fake}"
    for args in (["run", "--file", typed], ["run", "select echo", "--param", f"{typed}=1", "--param", f"{typed}=2"], ["run", "select echo", "--param-json", f"{typed}=x"], ["run", "a", f"--{typed}"],
                 ["run", "select echo", "--param-json", f"{typed}={{}}"], ["run", "a", "--server", typed], ["run", "a", "--format", typed], ["run", "a", "--password-file", typed]):
        got = ends(b.run(*args), 2)
        assert got[2].count("\n") == 1, f"{args} gave more than one line: {got[2]!r}"


COLUMNS_WITH_ESCAPES = b'{"columns":[{"name":"\\u001b[1mbold\\n","type":"text"}],"rows":'


@check
def a_big_answer_streams(b):
    n = 300_000

    def one(form):
        with open(b.folder / f"big.{form}", "wb") as out:
            process = subprocess.Popen([b.tool, "run", f"select rows {n}", "--format", form, "--password-file", b.file], env=b.env(), stdout=out, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
            megabytes = hostile.watch(process, 60)
            process.stderr.close()
        assert process.returncode == 0
        got = (b.folder / f"big.{form}").read_bytes()
        # A table has two lines above its rows and one below. JSON is all on one line.
        assert len(json.loads(got)["rows"]) == n if form == "json" else got.count(b"\n") == n + (3 if form == "table" else 1), f"the {form} has the wrong number of rows"
        assert 0 < megabytes < 60, f"the {form} took {megabytes:.0f} MB"

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one, ("table", "json", "csv")))


# --- How it ends ----------------------------------------------------------------------------------------


@check
def big_values_in_many_columns_do_not_add_up(b):
    """Each row has 256 KiB in a column of its own. Only one row at a time has to be held."""
    n, value = 128, b'"' + b"aa" * 262_144 + b'"'

    def rows(p):
        p.send(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nHemolith-Request: " + p.id + b"\r\n\r\n")
        push = lambda data: p.send(b"%x\r\n" % len(data) + data + b"\r\n")
        push(b'{"columns":[' + b",".join([b'{"name":"b","type":"bytes"}'] * n) + b'],"rows":[')
        for i in range(n):
            push((b"," if i else b"") + b"[" + b"null," * i + value + b",null" * (n - i - 1) + b"]")
        push(b'],"changed":0,"complete":true}')
        p.send(b"0\r\n\r\n")

    for form in ("csv", "table", "json"):
        p = subprocess.Popen([b.tool, "run", "select b", "--format", form, "--password-file", b.other], env=b.env(hostile.Server(rows).port), stdout=subprocess.DEVNULL)
        most = hostile.watch(p, 60)
        assert p.returncode == 0 and most < 30, f"{form} ended with {p.returncode}, and took {most:.0f} MB"


@check
def a_long_heading_does_not_slow_the_rows(b):
    """The same rows, under a short heading and then a very long one. It may take longer to read, but only once or so."""

    def seconds(name):
        body = b'{"columns":[{"name":"%s","type":"text"}],"rows":[' % name + b",".join([b'["' + b"a" * 1000 + b'"]'] * 20_000) + b'],"changed":0,"complete":true}'
        port, took = hostile.Server(hostile.reply(body)).port, []
        for _ in range(3):
            p = subprocess.Popen([b.tool, "run", "select a", "--format", "json", "--password-file", b.other], env=b.env(port), stdout=subprocess.DEVNULL)
            _, status, used = os.wait4(p.pid, 0)
            p.returncode = os.waitstatus_to_exitcode(status)
            assert p.returncode == 0
            took.append(used.ru_utime)          # Its own work, so that a busy machine doesn't count.
        return min(took)

    # It's 1.5 times as much when this is right, and 6 or 7 times when it's wrong.
    short, long = seconds(b"a"), seconds(b"a" * 8_000_000)
    assert long < 3 * short, f"it worked for {long:.2f} seconds, and {short:.2f} with a short heading"


@check
def each_ending_has_its_code(b):
    ends(b.run("run", "select rows 1"), 0)
    ends(b.run("run", "refuse"), 1, "Refused. Nothing changed.", "Code: refused")
    ends(b.run("run", "select fail after 2"), 1, "Code: made_to_fail", "Where: line 1, column 1")
    ends(b.run("run", "select rows 1", password=False, env={"HEMOLITH_PASSWORD": "wrong"}), 1, "Code: bad_login")
    ends(b.run("run", "select wait 5000", "--time-limit", "1"), 1, "Code: out_of_time")
    # Longer than the library gives a request by itself.
    ends(b.run("run", "select rows 1", "--time-limit", "600"), 0)
    server = shop()
    ends(b.run("shell", "--time-limit", "600", stdin=b"select 1;\nadd 1;\n", port=server.port), 0)
    assert [a["time_limit_ms"] for a in server.asked] == [600_000] * 2
    # Nothing listens here, and while this has the port, no other program can.
    with hostile.socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        for query in ("select rows 1", "add 1"):
            ends(b.run("run", query, port=port), 3, "No answer. Nothing changed.", "Code: no_connection", "Check that the server is running")
        # An earlier copy may have gone with this ID, so here nobody knows.
        got = ends(b.run("run", "add 1", "--write-id", new_id(), port=port), 4, "may or may not have happened", "run exactly the same command again")
    assert "Nothing changed" not in got[2] and "add: " not in got[2], got[2]
    assert b.run("run", "change 1")[1] == "1 row changed.\n" and b.run("run", "change 0")[1] == "0 rows changed.\n"
    code, out, said = b.run("run", "change 3", "--format", "csv")
    assert (code, out) == (0, "") and "3 rows changed." in said


@check
def a_lost_write_can_be_asked_about(b):
    happened, lost = {}, [7]

    def forgetful(p):
        """Keeps a record like Hemolith's, and loses its first replies."""
        asked = json.loads(p.body)
        happened.setdefault(asked["write_id"], []).append(p.body) if asked["write_id"] not in happened else happened[asked["write_id"]].append(p.body)
        if lost[0]:
            lost[0] -= 1
            return False
        p.reply(b'{"changed":1,"complete":true}')
        return True

    server = hostile.Server(forgetful)
    # It tries 6 times by itself, so the first command never hears back.
    got = ends(b.run("run", "add  1 ", "--param", "x=1", port=server.port), 4, "may or may not have happened", "Code: lost_connection")
    again = re.search(r"run the same command again and add: (--write-id [0-9a-f-]{36})\n", got[2])
    assert again, f"it didn't say how to ask: {got[2]}"
    assert "Nothing changed" not in got[2]
    # The next try is lost too, and then it hears.
    code, out, _ = b.run("run", "add  1 ", "--param", "x=1", *again[1].split(), port=server.port)
    assert code == 0 and len(happened) == 1, f"{len(happened)} different writes were sent"
    (copies,) = happened.values()
    assert len(copies) == 8 and len(set(copies)) == 1, "the copies weren't the same"
    # An ID that's too old can't be asked about, so it doesn't say to.
    got = ends(b.run("run", "old"), 4, "Write ID: ", "Code: write_id_too_old")
    assert "--write-id" not in got[2] and "again and add" not in got[2]


@check
def part_of_an_answer_never_looks_whole(b):
    rows = b",".join(b'[%d,"%s"]' % (i, b"x" * 50) for i in range(20_000))
    cut = lambda p: p.reply(hostile.COLUMNS + rows, length=10_000_000)
    failed = lambda p: p.reply(hostile.COLUMNS + rows + b'],"error":{"code":"broke","message":"It broke."' + MARKS)
    for how, code, words in ((cut, 3, "Code: incomplete_answer"), (failed, 1, "Code: broke")):
        for form in ("table", "json", "csv"):
            got = ends(b.run("run", "select x", "--format", form, port=hostile.Server(how).port), code, words, "aren't the whole answer")
            assert len(got[1]) > 100_000, "nothing came out, so this shows nothing"
            assert "rows)" not in got[1] and "complete" not in got[1], f"{form} looks whole"
    # A short one is held until its end has come, so nothing comes out at all.
    for form in ("table", "json", "csv"):
        got = ends(b.run("run", "select x", "--format", form, port=hostile.Server(lambda p: p.reply(hostile.COLUMNS + b'[1,"a"]', length=500)).port), 3)
        assert got[1] == "" and "The rows" not in got[2]


@check
def an_answer_that_cannot_be_written(b):
    before = int(b.server.client().value("total"))
    for form in ("table", "json", "csv"):
        with open("/dev/full", "wb") as full:
            ends(b.run("run", "select rows 5000", "--format", form, stdout=full), 3, "couldn't be written out", "isn't the whole answer")
            ends(b.run("run", "add 4096", "--format", form, stdout=full), 5, "The write happened, once.", "Don't send it again")
    out, closed = os.pipe()
    os.close(out)
    # CSV has no place for how many rows changed, so that goes to standard error. For the others it's in the answer.
    with open("/dev/full", "wb") as full:
        for form, code in (("csv", 5), ("json", 0), ("table", 0)):
            for lost in (full, closed):
                done = subprocess.run([b.tool, "run", "change 3", "--password-file", b.file, "--format", form], env=b.env(), stdout=subprocess.PIPE, stderr=lost, timeout=20)
                assert done.returncode == code, f"{form} ended with {done.returncode}"
    ends(b.run("run", "add 4096", stdout=closed), 5, "The write happened, once.")
    # A read ends the way any program does when nobody's reading, without a word.
    assert b.run("run", "select rows 100000", stdout=closed) == (-signal.SIGPIPE, "", "")
    # In the shell a write may have happened before, and its exit code still has to come out.
    server = shop()
    ends(b.run("shell", stdin=b"add 1;\nselect 1;\nselect 2;\n", stdout=closed, port=server.port), 5, "The write happened, once.", "isn't the whole answer")
    assert len(server.asked) == 3
    ends(b.run("shell", stdin=b"select 1;\n", stdout=closed, port=server.port), 3, "couldn't be written out")
    os.close(closed)
    assert int(b.server.client().value("total")) == before + 4 * 4096


def losing(server, lost):
    """Passes requests on to a real server, and loses the replies to these writes for as often as the tool tries
    by itself. `lost` says for each whether the server gets it at all."""
    left = dict.fromkeys(lost, 6)

    def step(p):
        query = json.loads(p.body)["query"]
        loses = left.get(query, 0) > 0
        if loses:
            left[query] -= 1
            if not lost[query]:
                return False
        login = re.search(rb"Authorization: ([^\r]+)", p.seen[-1][3])[1].decode()
        to = http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
        to.request("POST", "/query", p.body, {"Authorization": login, "Content-Type": "application/json"})
        got = to.getresponse()
        body = got.read()
        to.close()
        if loses:
            return False
        p.reply(body, got.status)
        return True

    return step


@check
def a_try_that_never_goes_out_settles_nothing(b):
    """With too few files left to watch for Ctrl-C, the tool sends nothing. A write that was unclear before is still unclear then."""
    with client.Server(b.server.program) as server:
        relay = hostile.Server(losing(server, {"add 1 ;": True}))
        env = b.env(relay.port, HEMOLITH_PASSWORD=server.passwords["ann"])
        with subprocess.Popen([b.tool, "shell"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            def typed(line, until):
                p.stdin.write(line)
                p.stdin.flush()
                said = b""
                while until not in said:
                    more = os.read(p.stderr.fileno(), 65_536) if select.select([p.stderr], [], [], 30)[0] else b""
                    assert more, f"it never said {until}, only {said}"
                    said += more
                return said.decode()

            try:
                first = re.search(r"^Write ID: (\S+)$", typed(b"add 1 ;\n", b"type again on a line of its own"), re.M)[1]
                sent, files = len(relay.seen), resource.prlimit(p.pid, resource.RLIMIT_NOFILE)
                resource.prlimit(p.pid, resource.RLIMIT_NOFILE, (5, files[1]))
                said = typed(b"again\n", b"type again on a line of its own")
                assert "Nothing was sent. The tool can't keep watch" in said and "as unclear as before" in said and said.count(first) == 2, said
                assert len(relay.seen) == sent, "it was sent"
                resource.prlimit(p.pid, resource.RLIMIT_NOFILE, files)
                out, said = p.communicate(b"again\nagain\n", timeout=60)
            finally:
                if p.poll() is None:
                    p.kill()
        assert p.returncode == 4 and b"changed" in out and b"is settled now" in said and len(relay.seen) == sent + 1, (p.returncode, out, said)
        assert int(server.client().value("total")) == 1
        # The same with an ID on the command line. This one only happened if the server says so.
        limited = subprocess.run(["bash", "-c", 'ulimit -n 5; exec "$@"', "bash", b.tool, "run", "add 1 ;", "--write-id", first], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        assert limited.returncode == 4 and limited.stdout == "" and first in limited.stderr, limited
        assert "as unclear as before" in limited.stderr and "run exactly the same command again" in limited.stderr, limited
        assert len(relay.seen) == sent + 1, "it was sent"


@check
def again_is_about_the_last_unclear_write(b):
    """The replies to two writes in a row are lost. `again` settles the second, and leaves the first as it was."""

    def one(happens):
        with client.Server(b.server.program) as server:
            port = hostile.Server(losing(server, dict(zip(("add 1 ;", "add 4 ;"), happens)))).port
            more = {"port": port, "password": False, "env": {"HEMOLITH_PASSWORD": server.passwords["ann"]}}
            total = lambda: int(server.client().value("total"))
            said = ends(b.run("shell", stdin=b"add 1 ;\nadd 4 ;\nagain\nagain\n", **more), 4, "Sending the last unclear write again", "Request: add 4 ;", "is settled now")[2]
            first, second, asked = re.findall(r"^Write ID: (\S+)$", said, re.M)
            assert asked == second != first and "Request: add 1 ;" not in said, said
            assert total() == 4 + happens[0], f"the total was {total()}, and the first {'happened' if happens[0] else 'never arrived'}"
            ends(b.run("run", "add 1 ;", "--write-id", first, **more), 0)
            assert total() == 5, f"the total was {total()}"

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(one, itertools.product((True, False), repeat=2)))
    # The last one can't be asked about, and the one before it could. Nothing is sent.
    unsure = lambda code: hostile.reply(hostile.error(False, True, code), 500)
    server = hostile.Server(unsure("odd"), unsure("damaged_reply"), hostile.reply(hostile.DONE))
    said = ends(b.run("shell", stdin=b"add 1;\nadd 2;\nagain\n", port=server.port), 4, "can't be asked about, so nothing was sent. Go by what the server said about it", "Not finding the change doesn't prove that it never happened", "Request: add 2;")[2]
    ids = re.findall(r"^Write ID: (\S+)$", said, re.M)
    assert len(server.seen) == 2 and ids[2] == ids[1] != ids[0], said
    # A clear ending in between doesn't settle the unclear one.
    server = hostile.Server(unsure("odd"), hostile.reply(hostile.DONE))
    ends(b.run("shell", stdin=b"add 1;\nadd 2;\nagain\n", port=server.port), 4, "Request: add 1;")
    assert [json.loads(s[4])["query"] for s in server.seen] == ["add 1;", "add 2;", "add 1;"]
    ends(b.run("shell", stdin=b"add 1;\nagain\n", port=shop().port), 0, "every write so far has a clear ending")
    # A refusal of `again` says nothing about the write it asked about, which may have happened.
    server = hostile.Server(unsure("odd"), hostile.reply(hostile.BAD_LOGIN, 401))
    said = ends(b.run("shell", stdin=b"add 1;\nagain\n", port=server.port), 4)[2]
    assert len(server.seen) == 2 and "Code: bad_login" in said and "Nothing changed" not in said, said


@check
def a_full_server_is_worth_waiting_for(b):
    """Every connection of a real server is taken, for a while and then for good."""

    def one(seconds):
        with client.Server(b.server.program, connections=2, idle_time_ms=600_000) as server:
            held = [socket.create_connection(("127.0.0.1", server.port)) for _ in range(2)]
            # Until it says that it's full, one of these may not have been taken yet.
            wait_until(lambda: full(server.port))
            p = subprocess.Popen([b.tool, "run", "add 1", "--password-file", b.write(f"for {seconds}", server.passwords["ann"])],
                                 env=b.env(server.port), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(seconds if seconds else 0)
            got = None if seconds else p.communicate(timeout=100)
            for sock in held:
                sock.close()
            got = got or p.communicate(timeout=100)
            code, out, said = p.returncode, got[0].decode(), got[1].decode()
            if seconds:
                assert (code, said) == (0, "") and "1 row changed." in out, (code, out, said)
            else:
                ends((code, out, said), 4, "The server was full", "may or may not have happened", "Code: too_many_connections")
                assert "Nothing changed" not in said, said
                more = re.search(r"run the same command again and add: (--write-id \S+)\n", said)
                assert more, said
                wait_until(lambda: not full(server.port))
                ends(b.run("run", "add 1", *more[1].split(), port=server.port, password=False, env={"HEMOLITH_PASSWORD": server.passwords["ann"]}), 0)
            assert int(server.client().value("total")) == 1

    with ThreadPoolExecutor(2) as pool:
        # Without the longer waits it would give up after 5 or 6 seconds.
        list(pool.map(one, (8, 0)))


def full(port):
    with socket.create_connection(("127.0.0.1", port)) as s:
        s.settimeout(0.3)
        try:
            return b" 503 " in s.recv(100)
        except TimeoutError:
            return False


# --- Ctrl-C ---------------------------------------------------------------------------------------------


class Relay:
    """Passes one write on to a server, slowly, and says how far it has got."""

    def __init__(self, port, drops):
        self.port_after, self.drops, self.slow, self.stopped = port, drops, True, False
        self.reached = {name: threading.Event() for name in ("connected", "asked", "answered")}
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(sock,), daemon=True).start()

    def serve(self, near):
        with near, socket.create_connection(("127.0.0.1", self.port_after)) as far:
            self.reached["connected"].set()
            threading.Thread(target=self.carry, args=(far, near, "answered"), daemon=True).start()
            self.carry(near, far, "asked")

    def carry(self, one, other, name):
        """Whatever has come goes on, even if the tool has gone. That's what a network does."""
        try:
            while got := one.recv(65536):
                self.reached[name].set()
                if self.slow:
                    time.sleep(0.03)
                    if self.drops and self.stopped and name == "asked":
                        other.close()
                        return
                    for piece in (got[:len(got) // 2], got[len(got) // 2:]):
                        other.sendall(piece)
                        time.sleep(0.01)
                else:
                    other.sendall(got)
            other.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def as_told(b, said, folder=None):
    """Runs the command that a stopped shell gave, word for word, and with none of the settings that the shell had."""
    command = re.search(r"\nTo find out, run this:\n(hemolith-cli run .*)\n", said)
    assert command, f"it didn't give a command: {said!r}"
    return in_bash(b, command[1])


def in_bash(b, command):
    links = b.folder / "bin"
    links.mkdir(exist_ok=True)
    if not (links / "hemolith-cli").exists():
        try:
            (links / "hemolith-cli").symlink_to(b.tool)
        except FileExistsError:
            pass
    env = {k: v for k, v in os.environ.items() if not k.startswith("HEMOLITH")}
    done = subprocess.run(["bash", "-c", command], env={**env, "PATH": f"{links}:{env['PATH']}"}, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    return done.returncode, done.stdout.decode(), done.stderr.decode()


@check
def a_stopped_write_is_never_lost(b):
    """Stops 252 writes at random moments, does what the tool says, and counts how often each one happened."""
    chance, each, seen = random.Random(15), 14, []

    def stop_one(job):
        k, stage, after, signalled, in_shell = job
        relay = Relay(server.port, drops=k % 2 == 0)
        env = {**b.env(relay.port)}
        login = ["--password-file", file]
        ask = ["shell", *login] if in_shell else ["run", *login, f"add {4 ** k}"]
        p = subprocess.Popen([b.tool, *ask], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if in_shell:
            p.stdin.write(b"add %d ;\n" % 4 ** k)
            p.stdin.flush()
        if stage != "started":
            assert relay.reached[stage].wait(20), f"it never got as far as {stage}"
        time.sleep(after)
        relay.stopped = True
        p.send_signal(signalled)
        got_to = [name for name, at in relay.reached.items() if at.is_set()]
        out, said = (x.decode() for x in p.communicate(timeout=20))
        relay.slow, code = False, p.returncode
        try:
            if code == -signalled:
                # It ended before it was watching, or in the shell after the answer. The words tell which.
                assert said == "", said
                if in_shell and re.search("rows? changed", out):
                    return "told", got_to
                again = b.run("run", f"add {4 ** k}", port=server.port, password=False, env={"HEMOLITH_PASSWORD": server.passwords["ann"]})
                kind = "never sent"
            elif code == 4:
                assert "may or may not have happened" in said and "Nothing changed" not in said, said
                if in_shell:
                    again = as_told(b, said)
                else:
                    more = re.search(r"\nTo find out, run the same command again and add: (--write-id \S+)\n", said)
                    assert more, said
                    done = subprocess.run([b.tool, *ask, *more[1].split()], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
                    again = done.returncode, done.stdout, done.stderr
                kind = "stopped"
            else:
                assert code == 0 and re.search("rows? changed", out) or code == 5 and "The write happened, once." in said, (code, out, said)
                return "told", got_to
            ends(again, 0)
            return kind, got_to
        finally:
            relay.listener.close()

    with client.Server(b.server.program) as server, ThreadPoolExecutor(each) as pool:
        file, before = b.write("its password", server.passwords["ann"] + "\n"), 0
        for turn in range(72):
            jobs = [(k, ("started", "connected", "asked", "answered")[(k + turn) % 4], chance.uniform(0, 0.03), chance.choice((signal.SIGINT, signal.SIGTERM)), (k * 5 + turn) % 3 == 0)
                    for k in range(each)]
            seen += pool.map(stop_one, jobs)
            total = int(server.client().value("total"))
            times = [(total - before) // 4 ** k % 4 for k in range(each)]
            assert times == [1] * each and total - before < 4 ** each, f"these happened this many times: {dict(zip(range(each), times))}, after {list(zip(jobs, seen[-each:]))}"
            before = total
            # Enough of them have to be stopped at each point, or this shows nothing. A slow build or a busy machine needs more turns.
            stopped = [len(got_to) for kind, got_to in seen if kind == "stopped"]
            enough = all(stopped.count(n) >= 10 for n in (1, 2, 3))
            if turn >= 17 and enough:
                break
    assert enough, f"stopped after this many steps: {sorted(stopped)}"


@check
def a_stopped_write_ends_at_once(b):
    given = new_id()
    for signalled, more, words in ((signal.SIGINT, [], "run the same command again and add: --write-id ID"), (signal.SIGTERM, ["--structure"], "run the same command again and add: --write-id ID"),
                                   (signal.SIGINT, ["--write-id", given], "run exactly the same command again.")):
        server = hostile.Server(hostile.silent)
        p = subprocess.Popen([b.tool, "run", "add 1", "--password-file", b.other, *more], env=b.env(server.port), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wait_until(lambda: server.seen)
        began = time.monotonic()
        p.send_signal(signalled)
        out, said = p.communicate(timeout=20)
        # The server says nothing for 30 seconds.
        assert time.monotonic() - began < 10, "it waited for the server"
        sent = json.loads(server.seen[0][4])["write_id"]
        assert not more[1:] or sent == given
        assert (p.returncode, out, said.decode()) == (4, b"", "hemolith-cli: Stopped. This write may or may not have happened.\n"
                                                     f"Code: stopped\nWrite ID: {sent}\nTo find out, {words.replace('ID', sent)}\n"), said


def wait_until(ready, seconds=20):
    until = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < until, "it never happened"
        time.sleep(0.005)


@check
def ctrl_c_works_with_few_threads(b):
    """With one CPU it's the same as ever. If no thread can start, nobody can watch for Ctrl-C, so nothing is sent."""
    one_cpu = ["taskset", "-c", str(min(os.sched_getaffinity(0)))]
    for before, codes in ((one_cpu, (4,)), (["bash", "-c", 'ulimit -u 1; exec "$@"', "bash"], (3, 4))):     # The limit does nothing for root.
        ends(b.run("run", "change 1"), 0)
        for ask, stdin in ((["run", "add 1"], b""), (["shell"], b"add 1;\n")):
            server = hostile.Server(hostile.silent)
            p = subprocess.Popen([*before, b.tool, *ask, "--password-file", b.other], env=b.env(server.port), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            p.stdin.write(stdin)
            p.stdin.flush()
            if ask == ["shell"] and 3 in codes:
                p.stdin.close()
                p.stdin = None
            wait_until(lambda: server.seen or p.poll() is not None)
            p.send_signal(signal.SIGINT)
            said = p.communicate(timeout=10)[1].decode()
            assert p.returncode in codes and ("Write ID: " in said) == (p.returncode == 4), (before, p.returncode, said)
            assert p.returncode == 4 or not server.seen and "Nothing was sent. The tool can't keep watch for Ctrl-C here (no second thread could start)" in said, said


@check
def a_write_with_an_answer_is_known_to_have_happened(b):
    """Its answer doesn't fit in the pipe, and nobody reads that, so the tool is stopped while it writes."""
    rows = b",".join(b'["%d","%s"]' % (i, b"x" * 1000) for i in range(1000))
    server = hostile.Server(hostile.reply(hostile.COLUMNS + rows + b'],"changed":1,"complete":true}'))
    for ask, stdin in ((["run", "add 1", "--format", "csv"], b""), (["shell", "--format", "csv"], b"add 1;\n")):
        p = subprocess.Popen([b.tool, *ask, "--password-file", b.other], env=b.env(server.port), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p.stdin.write(stdin)
        p.stdin.flush()
        assert select.select([p.stdout], [], [], 20)[0]
        p.send_signal(signal.SIGINT)
        assert p.wait(20) == 5
        said = p.stderr.read().decode()
        assert "The write happened, once." in said and "Don't send it again" in said and "--write-id" not in said, said


@check
def ctrl_c_anywhere_else_is_as_it_was(b):
    quiet = hostile.Server(hostile.silent)
    for signalled in (signal.SIGINT, signal.SIGTERM):
        quiet.seen.clear()
        p = subprocess.Popen([b.tool, "run", "select 1", "--password-file", b.other], env=b.env(quiet.port), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wait_until(lambda: quiet.seen)
        p.send_signal(signalled)
        assert (*p.communicate(timeout=20), p.returncode) == (b"", b"", -signalled)
    # At the password prompt. The terminal shows typing again after it.
    t = Terminal(b, "run", "add 1")
    t.wait_for("Password for ann: ")
    wait_until(t.hides_typing)
    t.type("\x03")
    t.process.wait(20)
    assert not t.hides_typing(), "the terminal still hides typing"
    assert "No password was typed" in t.end()[1] and t.process.returncode == 2
    # At the shell's prompt, before and after a write, and in the middle of a request. Then during a read.
    for typed in ((), ("change 1 ;\n",), ("change 1 ;\n", "select\n"), ("change 1 ;\n", "select wait 20000 ;\n")):
        t = Terminal(b, "shell", "--password-file", b.file)
        t.wait_for("shop> ")
        for line in typed:
            t.type(line)
            t.wait_for("20000 ;" if "wait" in line else "shop-> " if line == "select\n" else "shop> ")
        if typed and "wait" in typed[-1]:
            time.sleep(0.2)
        t.type("\x03")
        code, shown = t.end()
        assert code == -signal.SIGINT and "Stopped" not in shown, (code, shown)


@check
def a_stopped_shell_gives_the_whole_command(b):
    """The command has to send exactly the same request, whatever is in it."""
    long = "add '" + "x" * 120_000 + "';"
    texts = ["add 1;", "add 'it''s' $HOME `id` \\ \\n \"!!\" *;", "add 'two\n lines;\n\n' ;", "add -- a note\n1;", "add 'é日本👩‍👩‍👧 \u202e\x1b[2J\x9b\x7f\t\\'  ;", f"add '{EVERY_UNSAFE[1:]}' ;", "add '\0';", long]

    def one(text, user="ann", database="it's a shop"):
        server = hostile.Server(hostile.silent, hostile.reply(hostile.DONE))
        p = subprocess.Popen([b.tool, "shell", "--password-file", b.other, "--time-limit", "77", "--format", "json", f"--user={user}", f"--database={database}"],
                             env=b.env(server.port), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p.stdin.write(text.encode() + b"\n")
        p.stdin.flush()
        wait_until(lambda: server.seen or p.poll() is not None)
        p.send_signal(signal.SIGINT)
        said = p.communicate(timeout=20)[1].decode()
        assert p.returncode == 4 and not UNSAFE.search(said), said[:2000]
        if "--file PATH" in said:
            assert text is long or "\0" in text, f"it could have shown {text!r}"
            command = re.search(r"Then run this:\n(hemolith-cli run .*) PATH\n", said)[1]
            path = b.write(f"request {len(text)}", json.loads(server.seen[0][4])["query"])
            ends(in_bash(b, f"{command} {shlex.quote(path)}"), 0)
        else:
            ends(as_told(b, said), 0)
        first, second = (json.loads(s[4]) for s in server.seen)
        assert first == second and first["query"].startswith(text[:-1]), f"it sent {second} and not {first}"
        logins = [re.search(rb"Authorization: Basic (\S+)", s[3])[1] for s in server.seen]
        assert logins[0] == logins[1] and base64.b64decode(logins[0]).decode().startswith(f"{user}:"), "it wasn't the same login"

    for text in texts:
        one(text)
    for name in ("-panda", "-Sam", "--", "-it's\n"):
        one("-5;", name, name)


# --- The password ---------------------------------------------------------------------------------------


@check
def a_password_is_never_an_option(b):
    for args in (["--password", SECRET], [f"--password={SECRET}"], [f"--PASSWORD={SECRET}"], [f"-p{SECRET}"], ["-p", SECRET], [f"--passwd={SECRET}"], [f"--pwd={SECRET}"], ["--pass", SECRET]):
        for before, after in ((["run", "select rows 1"], []), ([], ["run", "select rows 1"]), (["shell"], [])):
            got = ends(b.run(*before, *args, *after, password=False), 2, "A password can't be an option")
            assert SECRET not in got[1] + got[2] and "plover" not in got[2]
    # These could hold one by mistake.
    for args in ([f"--pasword={SECRET}"], [f"--time-limit={SECRET}"], [f"--format={SECRET}"], [f"--server=ann:{SECRET}@h:1"], [f"--password-file={SECRET}"], [f"--write-id={SECRET}"],
                 [f"--param={SECRET}"], [f"--param-json=a={SECRET}"], [f"--allow-unprotected={SECRET}"], [f"--user={SECRET}", f"--user={SECRET}"], [SECRET]):
        got = ends(b.run("run", "add 1", *args, password=False), 2)
        assert "plover" not in got[1] + got[2], f"{args} was repeated: {got[2]}"


@check
def the_password_comes_from_the_right_place(b):
    wrong = b.write("wrong", "wrong\n")
    right = lambda *a, **k: b.run("run", "select who", "--format", "csv", *a, password=False, **k)
    good = {"HEMOLITH_PASSWORD": b.password}
    assert right(env=good)[:2] == (0, "name\r\nann\r\n")
    # The file counts for more than the variable.
    ends(right("--password-file", b.file, env={"HEMOLITH_PASSWORD": "wrong"}), 0)
    ends(right("--password-file", wrong, env=good), 1, "Code: bad_login")
    # One line ending goes, and nothing else.
    for text, code in ((b.password, 0), (b.password + "\r\n", 0), (b.password + "\n\n", 1), (b.password + " \n", 1), (" " + b.password, 1)):
        ends(right("--password-file", b.write("p" + str(len(text)) + str(code), text)), code)
    ends(right("--password-file", b.write("empty", "\n")), 2, "is empty")
    ends(right("--password-file", b.write("longest", "x" * 4096 + "\r\n")), 1, "Code: password_too_long")
    for path in (b.write("long", "x" * 5000), "/dev/zero"):
        ends(right("--password-file", path), 2, "too long to be a password")
    ends(right("--password-file", str(b.folder / "nowhere")), 2, "can't be read")
    ends(right("--password-file", str(b.folder)), 2, "can't be read")
    # Other people can read this one.
    got = ends(right("--password-file", b.write("open", b.password, 0o644)), 0, "other people on this machine can read", "chmod 600")
    assert b.run("run", "select who")[2] == ""
    # What counts is the file that's read, however many links there are to it.
    for name, mode, warns in (("shared", 0o644, True), ("group", 0o640, True), ("own", 0o600, False)):
        (b.folder / f"link-{name}").symlink_to(b.write(name, b.password, mode))
        (b.folder / f"far-{name}").symlink_to(f"link-{name}")
        for link in ("link", "far"):
            got = ends(right("--password-file", str(b.folder / f"{link}-{name}")), 0)
            assert ("other people on this machine can read" in got[2]) == warns, f"{link}-{name}: {got[2]!r}"
    # A pipe is nobody else's to read.
    done = subprocess.run(["bash", "-c", '"$0" run "select who" --format csv --password-file <(cat "$1")', b.tool, b.file], env=b.env(), capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, "name\nann\n", ""), f"from a pipe: {done}"
    ends(right(), 2, "There's no password")


@check
def the_prompt_hides_the_password(b):
    t = Terminal(b, "run", "select who", "--format", "csv")
    t.wait_for("Password for ann: ")
    t.type(b.password + "\n")
    code, shown = t.end()
    assert code == 0 and "ann" in shown and b.password not in shown, shown
    # Ctrl-C and Ctrl-D leave without sending anything.
    for key in ("\x03", "\x04"):
        t = Terminal(b, "run", "add 1")
        t.wait_for("Password for ann: ")
        t.type(key)
        code, shown = t.end()
        assert code == 2 and "No password was typed" in shown


# --- What's asked ---------------------------------------------------------------------------------------


@check
def wrong_commands_are_explained(b):
    ends(b.run(password=False), 2, "run, shell, user, role or database")
    ends(b.run("walk", password=False), 2, "run, shell, user, role or database")
    ends(b.run("--user", "ann", "run", "x", password=False), 2, "Say run, shell, user, role or database first")
    ends(b.run("run", "a", "b"), 2, "Put quotes around")
    ends(b.run("run", "a", "--file", "b"), 2, "not both")
    ends(b.run("run", "a", "--usr", "b"), 2, "no option called --usr", "Did you mean --user")
    ends(b.run("run", "a", "--format", "xml"), 2, "--format has to be one of: table, json, csv")
    ends(b.run("run", "a", "--time-limit", "0"), 2, "from 1 to 86400")
    ends(b.run("run", "a", "--time-limit", str(2**64 - 1)), 2, "from 1 to 86400")
    ends(b.run("run", "--file", str(b.folder / "nowhere")), 2, "can't be read")
    for text in ("", " \n", "-- only a comment", ";;"):
        ends(b.run("run", "--", text), 2, "The request is empty")
        ends(b.run("run", stdin=text.encode()), 2, "The request is empty")
    ends(b.run("run", stdin=b"select \xff"), 2, "UTF-8")
    ends(b.run("run", "-- a comment\nselect rows 1"), 2, "A request that starts with a comment", "--file")
    ends(b.run("run", "select rows 1", "--write-id", str(uuid.uuid4())), 2, "isn't the ID of a write")
    ends(b.run("run", "select rows 1", "--write-id", "0193f0a0-0000-7000-8000-000000000001"), 2, "only reads")
    for given, words in (("x", "NAME=VALUE"), ("=x", "NAME=VALUE"), ("$a=x", "Leave the $ off")):
        ends(b.run("run", "select echo", "--param", given), 2, words)
    ends(b.run("run", "select echo", "--param", "a=1", "--param-json", "a=2"), 2, "a is there twice")
    for value in ("x", "1,\"b\":2", "1}", "[1]", '{"date":"yesterday"}', ""):
        ends(b.run("run", "select echo", "--param-json", f"a={value}"), 2)
    for name in ("HEMOLITH_USER", "HEMOLITH_DATABASE"):
        env = b.env()
        del env[name]
        done = subprocess.run([b.tool, "run", "a"], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        assert done.returncode == 2 and name in done.stderr
    t = Terminal(b, "run")
    code, shown = t.end()
    assert code == 2 and "There's no request" in shown


@check
def other_machines_need_permission(b):
    for server in ("10.0.0.1:7654", "[2001:db8::1]:7654", "example.test:7654"):
        started = time.monotonic()
        ends(b.run("run", "add 1", "--server", server), 2, "isn't this machine", "--allow-unprotected")
        assert time.monotonic() - started < 2
    for server in ("http://127.0.0.1:7654", "127.0.0.1", "127.0.0.1:", ":7654", "::1:7654", "127.0.0.1:0", "127.0.0.1:99999", "[::1]"):
        ends(b.run("run", "add 1", "--server", server), 2, "--server")
    for server in ("https://127.0.0.1:7654", "HTTPS://db.example.test"):
        got = ends(b.run("run", "add 1", "--server", server), 2, "can't use https", "no encryption")
        assert "isn't this machine" not in got[2]
    ends(b.run("run", "select rows 1", "--server", f"localhost:{b.server.port}"), 0)
    ends(b.run("run", "select rows 1", "--allow-unprotected"), 0)


@check
def requests_go_as_they_are(b):
    server = hostile.Server(hostile.reply(b'{"changed":0,"complete":true}'))
    text = "-- héllo\r\n  insert 'a;b' ; \n\n"
    path = b.write("request", text)
    b.run("run", "--", text, port=server.port)
    b.run("run", "--file", path, port=server.port)
    b.run("run", stdin=text.encode(), port=server.port)
    b.run("run", "--structure", "--time-limit", "7", "--param", "a=5=6", "--param-json", "b=1.50", "--", text, port=server.port)
    asked = [json.loads(s[4], parse_float=str) for s in server.seen]
    assert [a["query"] for a in asked] == [text] * 4 and all(a["database"] == "shop" for a in asked), f"it asked {asked}"
    assert all(uuid.UUID(a["write_id"]).version == 7 for a in asked) and len({a["write_id"] for a in asked}) == 4, "a write ID came twice"
    assert [s[3].split()[1] for s in server.seen] == [b"/query"] * 3 + [b"/structure"], "a request went to the wrong path"
    assert asked[3]["time_limit_ms"] == 7000 and asked[0]["time_limit_ms"] == 30000, "a time limit was wrong"
    assert asked[3]["parameters"] == {"a": "5=6", "b": {"decimal": "1.50"}}, f"it sent {asked[3]['parameters']}"
    # Only a request that surely reads goes as a read, without an ID.
    server = hostile.Server(hostile.reply(hostile.COLUMNS + b'],"changed":0,"complete":true}'))
    for query in ("select a", " SELECT a; -- x\nselect b;", "select a; delete b", "delete a", "'select'"):
        b.run("run", query, port=server.port)
    assert ["write_id" in json.loads(s[4]) for s in server.seen] == [False, False, True, True, True], "a request went the wrong way"
    assert [json.loads(s[4]).get("read_only", False) for s in server.seen] == [True, True, False, False, False]


# --- The shell ------------------------------------------------------------------------------------------


def shop(lose=()):
    """A server that takes requests with `;` in them, and says what it was asked. It loses these replies."""
    asked, kept = [], {}

    def step(p):
        body = json.loads(p.body)
        asked.append(body)
        if body["query"].startswith("bad"):
            p.reply(b'{"error":{"code":"bad","message":"Bad."' + MARKS, 400)
        elif "write_id" in body:
            kept.setdefault(body["write_id"], body["query"])
            if len(asked) in lose:
                return False
            p.reply(b'{"changed":1,"complete":true}')
        else:
            p.reply(b'{"columns":[{"name":"q","type":"text"}],"rows":[[%s]],"changed":0,"complete":true}' % json.dumps(body["query"]).encode())
        return True

    server = hostile.Server(step)
    server.asked, server.kept = asked, kept
    return server


@check
def the_shell_in_a_terminal(b):
    server = shop()
    home = b.folder / "home"
    home.mkdir()
    t = Terminal(b, "shell", port=server.port, env={"HOME": str(home)}, cwd=home)
    t.wait_for("Password for ann: ")
    t.type(SECRET + "\n")
    t.wait_for("shop> ")
    t.type("select 1;\n")
    assert "(1 row)" in t.wait_for("shop> ")
    # A request on several lines, with a quote and a comment that hide a `;`.
    t.type("select -- not yet;\n")
    t.wait_for("shop-> ")
    t.type("'a;\n")
    t.wait_for("shop'> ")
    t.type("exit\n")
    t.wait_for("shop'> ")
    t.type("b'; select 2; -- done\n")
    t.wait_for("(1 row)")
    t.wait_for("shop> ")
    # An error doesn't end it.
    t.type("bad;\n")
    assert "Code: bad" in t.wait_for("shop> ")
    # A request that's been given up on isn't sent.
    t.type("delete\n")
    t.wait_for("shop-> ")
    t.type("\\c\n")
    t.wait_for("shop> ")
    t.type("help\n")
    assert "Ctrl-D" in t.wait_for("shop> ")
    t.type("again\n")
    assert "nothing to ask about" in t.wait_for("shop> ")
    t.type("change\n;\n")
    assert "1 row changed." in t.wait_for("shop> ")
    t.type("\x04")
    code, shown = t.end()
    assert code == 0 and SECRET not in shown
    assert [a["query"] for a in server.asked] == ["select 1;", "select -- not yet;\n'a;\nexit\nb'; select 2; -- done", "bad;", "change\n;"], server.asked
    assert list(home.iterdir()) == [], "it saved something"
    t = Terminal(b, "shell", "--password-file", b.file)
    t.wait_for("shop> ")
    t.type("exit\n")
    assert t.end()[0] == 0


@check
def the_shell_asks_again(b):
    server = shop(lose=range(1, 7))
    t = Terminal(b, "shell", "--password-file", b.other, port=server.port)
    t.wait_for("shop> ")
    t.type("add 1;\n")
    said = t.wait_for("shop> ", 30)
    assert "may or may not have happened" in said and "type again on a line of its own" in said
    t.type("again\n")
    assert "1 row changed." in t.wait_for("shop> ")
    t.type("again\n")
    assert "nothing to ask about" in t.wait_for("shop> ")
    t.type("exit\n")
    t.end()
    assert len(server.kept) == 1 and len({json.dumps(a) for a in server.asked}) == 1 and len(server.asked) == 7


@check
def the_shell_from_a_pipe(b):
    run = lambda text, port=None, **k: b.run("shell", stdin=text.encode(), port=port or shop().port, **k)
    code, out, said = run("select 1;\nselect 2;\n", None)
    assert code == 0 and out.count("(1 row)") == 2 and said == "", f"there were prompts: {said!r}"
    assert run("select 1;")[0] == 0 and run("")[0] == 0 and run("exit\nbad;\n")[0] == 0
    # `\\c` with nothing typed does nothing.
    server = shop()
    ends(run("\\c\nselect 1;\n\\c\n\\c\nselect\n\\c\nselect 2;\n", server.port), 0)
    assert [(a["query"], "write_id" in a) for a in server.asked] == [("select 1;", False), ("select 2;", False)], f"it sent {server.asked}"
    # What went wrong shows at the end, and it goes on.
    server = shop()
    ends(run("bad;\nselect 1;\n", server.port), 1, "Code: bad")
    assert len(server.asked) == 2
    server = shop(lose=range(2, 8))
    ends(run("bad;\nadd 1;\nadd 2;\n", server.port), 4)
    assert len(server.kept) == 2
    # `exit` doesn't hide it, and nothing after that is sent.
    for word in ("exit", "quit"):
        server = shop()
        ends(run(f"bad;\nselect 1;\n{word}\nselect 2;\n", server.port), 1, "Code: bad")
        assert len(server.asked) == 2
        ends(run(f"add 1;\n{word}\n", hostile.Server(hostile.reply(hostile.error(False, True), 500)).port), 4)
    # A request with no end is never sent.
    server = shop()
    got = ends(run("select 1;\ndelete a", server.port), 2, "no ; at its end")
    assert [a["query"] for a in server.asked] == ["select 1;"]
    ends(run("select 1;\ndelete 'a;\n", server.port), 2, "no ; at its end")
    ends(run("select 1;\n", password=False), 2, "There's no password")


@check
def a_bad_line_never_hides_a_write(b):
    unsure = lambda: hostile.Server(hostile.reply(hostile.error(False, True), 500))
    for name, server, stdout, code in (("nobody knows", unsure(), subprocess.PIPE, 4), ("its answer is lost", shop(), "/dev/full", 5), ("it worked", shop(), subprocess.PIPE, 2)):
        out = open(stdout, "wb") if isinstance(stdout, str) else stdout
        got = b.run("shell", stdin=b"add 1;\n\xff\nadd 2;\n", port=server.port, stdout=out)
        ends(got, code, "A line isn't valid UTF-8, so the rest wasn't read.")
        sent = [json.loads(s[4])["query"] for s in server.seen]
        assert sent == ["add 1;"], f"when {name}, it sent {sent}"
    ends(b.run("shell", stdin=b"add 1;\nadd\n\xff\n", port=unsure().port), 4, "A line isn't valid UTF-8", "has no ; at its end, so it wasn't sent")
    # The same line in a terminal, which ends the shell too.
    t = Terminal(b, "shell", "--password-file", b.other, port=unsure().port)
    t.wait_for("shop> ")
    t.type("add 1;\n")
    t.wait_for("shop> ")
    os.write(t.master, b"\xff\n")
    code, shown = t.end()
    assert code == 4 and "A line isn't valid UTF-8" in shown, (code, shown)
    # Standard input that breaks. Closing a socket like this makes the next read an error, and not an end.
    listener = socket.create_server(("127.0.0.1", 0))
    near = socket.create_connection(listener.getsockname())
    far, _ = listener.accept()
    p = subprocess.Popen([b.tool, "shell", "--password-file", b.other], env=b.env(unsure().port), stdin=far, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    far.close()
    near.sendall(b"add 1;\n")
    said = b""
    while b"Write ID" not in said:
        said += os.read(p.stderr.fileno(), 65536)
    near.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    near.close()
    said += p.communicate(timeout=20)[1]
    ends((p.returncode, "", said.decode()), 4, "Standard input can't be read")


# --- The page -------------------------------------------------------------------------------------------


@check
def the_page_is_true(b):
    page = (WORKSPACE / "hemolith/cli/README.md").read_text()
    folder = b.folder / "page"
    folder.mkdir()
    (folder / "hemolith-cli").symlink_to(b.tool)
    (folder / "structure.txt").write_text("change 1")
    # Some of the examples make users and roles, so they have a server to themselves.
    with client.Server(b.server.program) as server:
        (folder / "password.txt").write_text(server.passwords["ann"] + "\n")
        run_the_page(b, page, folder, server)


def run_the_page(b, page, folder, server):
    env = {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}", "HEMOLITH_SERVER": f"127.0.0.1:{server.port}"}
    env = {k: v for k, v in env.items() if k not in ("HEMOLITH_USER", "HEMOLITH_DATABASE", "HEMOLITH_PASSWORD")}
    setup = re.search(r"```sh\n(chmod .*?)```", page, re.S)[1]
    ran = kept = 0
    for command, wanted in re.findall(r"```console\n\$ (.*?)\n(.*?)```", page, re.S):
        done = subprocess.run(["bash", "-c", f"{setup}\n{command}"], cwd=folder, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        got = MADE.sub("MADE_PASSWORD", (done.stdout + done.stderr).replace("\r\n", "\n"))
        assert got == wanted, f"{command}\ngave:\n{got}\nand not:\n{wanted}"
        # The only copy of a password may be in there, so running it twice mustn't empty the file.
        if saved := re.search(r" > ([\w.]+)\)?$", command):
            before = (folder / saved[1]).read_bytes()
            again = subprocess.run(["bash", "-c", f"{setup}\n{command}"], cwd=folder, env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=20)
            assert again.returncode and before and (folder / saved[1]).read_bytes() == before, f"running it twice lost what was in {saved[1]}: {command}"
            kept += 1
        ran += 1
    assert kept, "no example saves anything"
    others = [c for c in re.findall(r"```sh\n(.*?)```", page, re.S) if c.startswith("hemolith-cli")]
    for command in others:
        done = subprocess.run(["bash", "-c", f"{setup}\n{command}"], cwd=folder, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        assert done.returncode == 0, f"{command} failed: {done.stderr}"
        ran += 1
    assert ran == page.count("```console") + len(others) and ran >= 21, f"only {ran} examples ran"
    # Everything it names is there, and everything that's there is named.
    def says(*args):
        return subprocess.run([b.tool, *args, "--help"], capture_output=True, text=True).stdout

    def commands(*args):
        return re.findall(r"^  ([a-z][a-z-]*) ", says(*args).split("Commands:")[1].split("Options:")[0], re.M)

    second = {first: commands(first) for first in commands() if first not in ("run", "shell")}
    told = {first: re.findall(r"`([a-z-]+)`", rest) for first, rest in re.findall(r"^\| `hemolith-cli ([a-z]+)` \| (.*) \|$", page, re.M)}
    assert told == second and len(told) == 3, f"the page has {told}, and the program has {second}"
    helps = says("run") + "".join(says(first, name) for first in second for name in second[first])
    options = set(re.findall(r"(--[a-z][a-z-]+)", helps)) - {"--help"}
    named = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", page)) - {"--password", "--release", "--help"}
    assert options == named, f"only one of the page and the program has {options ^ named}"
    codes = re.findall(r"^\| (\d) \|", page, re.M)
    assert codes == re.findall(r"^  (\d)  ", subprocess.run([b.tool, "--help"], capture_output=True, text=True).stdout, re.M) == list("012345")


def main(about=__doc__, checks=CHECKS):
    parser = argparse.ArgumentParser(description=about, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tool", help="the tool, if it's already built")
    parser.add_argument("--stand-in", help="the stand-in, if it's already built")
    parser.add_argument("--only", default="", help="only the checks with this in their name")
    a = parser.parse_args()
    # A script's background job starts with Ctrl-C ignored, and the tool would start that way too.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    chosen = [f for f in checks if a.only.replace(" ", "_") in f.__name__]
    with tempfile.TemporaryDirectory(prefix="hemolith-cli-") as folder:
        tool, stand_in = a.tool, a.stand_in
        if not tool:
            tool = f"{folder}/hemolith-cli"
            subprocess.run(["blood", "build", "--release", "hemolith/cli", "-o", tool], cwd=WORKSPACE, check=True, stdout=subprocess.DEVNULL)
        if not stand_in:
            stand_in = client.build(into=folder)
        started, problems = time.monotonic(), 0

        def one(f):
            home = Path(folder) / f.__name__
            home.mkdir()
            began = time.monotonic()
            try:
                f(Bench(Path(tool).resolve(), server, home))
                return f, "", time.monotonic() - began
            except (AssertionError, subprocess.TimeoutExpired, client.Refused) as e:
                return f, str(e) or f"line {traceback.extract_tb(e.__traceback__)[-1].lineno} isn't so", time.monotonic() - began

        with client.Server(stand_in, connections=200) as server, ThreadPoolExecutor(8) as pool:
            for f, problem, took in pool.map(one, chosen):
                name = f.__name__.replace("_", " ")
                print(f"PROBLEM  {name}: {problem}" if problem else f"fine     {name} ({took:.1f} s)", flush=True)
                problems += bool(problem)
            assert server.alive(), "the stand-in died"
    print(f"\n{len(chosen) - problems} of {len(chosen)} fine, in {time.monotonic() - started:.1f} seconds.")
    return 1 if problems or not chosen else 0


if __name__ == "__main__":
    sys.exit(main())
