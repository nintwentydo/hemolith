#!/usr/bin/env python3
"""Runs the real command-line tool and checks what it writes, what it ends with, and what it never shows.

Most checks use the stand-in, a server with no database behind it. The ones about lost replies and odd
answers have a small server of their own that follows a script. Every example in hemolith/cli/README.md is
run too. Python reads the output back, so the tool isn't its own judge.

Usage: checks.py [--tool PATH] [--stand-in PATH] [--only WORDS]
"""

import argparse
import csv
import io
import json
import os
import pty
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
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


def check(f):
    CHECKS.append(f)
    return f


class Bench:
    """What the checks share: the tool, the stand-in and its password."""

    def __init__(self, tool, server, folder):
        self.tool, self.server, self.folder = str(tool), server, folder
        self.password = server.passwords["ann"]
        self.file = self.write("password", self.password + "\n")
        self.other = self.write("other", SECRET + "\n")

    def write(self, name, text, mode=0o600):
        path = self.folder / name
        path.write_bytes(text.encode())
        path.chmod(mode)
        return str(path)

    def env(self, port=None, **more):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HEMOLITH")}
        env.update(HEMOLITH_SERVER=f"127.0.0.1:{port or self.server.port}", HEMOLITH_USER="ann", HEMOLITH_DATABASE="shop", **more)
        return env

    def run(self, *args, port=None, stdin=None, password=True, env=None, stdout=subprocess.PIPE, timeout=30):
        """Runs the tool once, and gives back its exit code, what it wrote, and what it said."""
        if password:
            args = (args[0], "--password-file", self.other if port else self.file, *args[1:])
        done = subprocess.run([self.tool, *args], env={**self.env(port), **(env or {})}, input=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=timeout,
                              **({} if stdin is not None else {"stdin": subprocess.DEVNULL}))
        return done.returncode, (done.stdout or b"").decode("utf-8"), done.stderr.decode("utf-8")


class Terminal:
    """The tool in a terminal, with what's typed and what shows."""

    def __init__(self, bench, *args, port=None, env=None, cwd=None):
        self.master, slave = pty.openpty()
        self.process = subprocess.Popen([bench.tool, *args], env={**bench.env(port), **(env or {})}, stdin=slave, stdout=slave, stderr=slave, start_new_session=True, cwd=cwd)
        os.close(slave)
        self.shown, self.closed = "", False

    def read(self, seconds):
        """Whether anything came. `closed` is set once the tool has gone and all it wrote has been read."""
        if not select.select([self.master], [], [], seconds)[0]:
            return False
        try:
            got = os.read(self.master, 65536)
        except OSError:
            got = b""
        self.closed = not got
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
        return self.process.returncode, self.shown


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
    with hostile.socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    for query in ("select rows 1", "add 1"):
        ends(b.run("run", query, port=port), 3, "No answer. Nothing changed.", "Code: no_connection", "Check that the server is running")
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
    ends(b.run(password=False), 2, "run or shell")
    ends(b.run("walk", password=False), 2, "run or shell")
    ends(b.run("--user", "ann", "run", "x", password=False), 2, "Say run or shell first")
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
    # A request with no end is never sent.
    server = shop()
    got = ends(run("select 1;\ndelete a", server.port), 2, "no ; at its end")
    assert [a["query"] for a in server.asked] == ["select 1;"]
    ends(run("select 1;\ndelete 'a;\n", server.port), 2, "no ; at its end")
    ends(run("select 1;\n", password=False), 2, "There's no password")


# --- The page -------------------------------------------------------------------------------------------


@check
def the_page_is_true(b):
    page = (WORKSPACE / "hemolith/cli/README.md").read_text()
    folder = b.folder / "page"
    folder.mkdir()
    (folder / "hemolith-cli").symlink_to(b.tool)
    (folder / "password.txt").write_text(b.password + "\n")
    (folder / "structure.txt").write_text("change 1")
    env = {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}", "HEMOLITH_SERVER": f"127.0.0.1:{b.server.port}"}
    env = {k: v for k, v in env.items() if k not in ("HEMOLITH_USER", "HEMOLITH_DATABASE", "HEMOLITH_PASSWORD")}
    setup = re.search(r"```sh\n(chmod .*?)```", page, re.S)[1]
    ran = 0
    for command, wanted in re.findall(r"```console\n\$ (.*?)\n(.*?)```", page, re.S):
        done = subprocess.run(["bash", "-c", f"{setup}\n{command}"], cwd=folder, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        got = (done.stdout + done.stderr).replace("\r\n", "\n")
        assert got == wanted, f"{command}\ngave:\n{got}\nand not:\n{wanted}"
        ran += 1
    others = [c for c in re.findall(r"```sh\n(.*?)```", page, re.S) if c.startswith("hemolith-cli")]
    for command in others:
        done = subprocess.run(["bash", "-c", f"{setup}\n{command}"], cwd=folder, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        assert done.returncode == 0, f"{command} failed: {done.stderr}"
        ran += 1
    assert ran == page.count("```console") + len(others) and ran >= 9, f"only {ran} examples ran"
    # Everything it names is there, and everything that's there is named.
    options = set(re.findall(r"(--[a-z][a-z-]+)", subprocess.run([b.tool, "run", "--help"], capture_output=True, text=True).stdout)) - {"--help"}
    named = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", page)) - {"--password", "--release"}
    assert options == named, f"only one of the page and the program has {options ^ named}"
    codes = re.findall(r"^\| (\d) \|", page, re.M)
    assert codes == re.findall(r"^  (\d)  ", subprocess.run([b.tool, "--help"], capture_output=True, text=True).stdout, re.M) == list("012345")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tool", help="the tool, if it's already built")
    parser.add_argument("--stand-in", help="the stand-in, if it's already built")
    parser.add_argument("--only", default="", help="only the checks with this in their name")
    a = parser.parse_args()
    chosen = [f for f in CHECKS if a.only.replace(" ", "_") in f.__name__]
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
                return f, str(e) or repr(e), time.monotonic() - began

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
