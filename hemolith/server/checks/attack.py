#!/usr/bin/env python3
"""Attacks a running server with everything a bad or broken client could send.

After every attack the same process has to answer a normal request, correctly and within a second. Each
attack also says what it should get back, and has its own time limit.

Usage: attack.py [--program STAND_IN] [--only WORDS] [--list]
       attack.py --other PORT    attack some other server that answers POST /query, and only check it lives

Without --program it builds the stand-in first.
"""

import argparse
import contextlib
import json
import os
import random
import re
import resource
import signal
import socket
import subprocess
import struct
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

from client import Client, Incomplete, Refused, Server, basic, build, check_marks, side_by_side

MB = 1024 * 1024
# Short enough to reach in a check.
TIMES = {"head_time_ms": 1500, "request_time_ms": 2500, "idle_time_ms": 2500}

GOOD_BODY = b'{"database":"shop","query":"who"}'


class Wrong(Exception):
    """The server did something it shouldn't have."""


class Late(Wrong):
    """The server did the right thing, and took too long. On a busy machine that can happen with nothing wrong."""


def expect(is_right, what):
    if not is_right:
        raise Wrong(what)


def in_time(is_right, what):
    """For what has come and was right, and only its time counts. Whatever is wrong or never comes goes to `expect`."""
    if not is_right:
        raise Late(what)


def soon(what, is_true, seconds, pause=0.02):
    """Waits until something is there, and gives it back. It's late after `seconds`, and it never came if it takes 40 more."""
    started = time.monotonic()
    while not (found := is_true()):
        expect(time.monotonic() - started < seconds + 40, f"{what}, and not {seconds + 40} seconds later either")
        time.sleep(pause)
    in_time(took_since(started) < seconds, f"{what} for more than {seconds} seconds")
    return found


# --- Raw connections --------------------------------------------------------------------------------


def connect(port, timeout=20, small_window=False):
    s = socket.socket()
    if small_window:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.settimeout(timeout)
    s.connect(("127.0.0.1", port))
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return s


def reset(s):
    """Closes with a reset rather than a goodbye."""
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    s.close()


def send(s, data):
    """Sends all it can. The server may well close first."""
    try:
        s.sendall(data)
    except (BrokenPipeError, ConnectionResetError):
        pass


def read_all(s):
    """Everything until the server closes, and how that ended: closed, reset or silent."""
    got = b""
    while True:
        try:
            piece = s.recv(65536)
        except socket.timeout:
            return got, "silent"
        except (ConnectionResetError, BrokenPipeError):
            return got, "reset"
        if not piece:
            return got, "closed"
        got += piece


def answers_in(data):
    """Each answer as its status, headers and body. Only what a strict reader could take."""
    found = []
    while data:
        head, blank, rest = data.partition(b"\r\n\r\n")
        expect(blank, f"half a head: {head[:80]!r}")
        first, *lines = head.decode("ascii").split("\r\n")
        expect(re.fullmatch(r"HTTP/1\.1 [1-5]\d\d .*", first), f"a bad status line: {first!r}")
        headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in lines)}
        status = int(first.split()[1])
        if status == 100:
            data = rest
            found.append((100, headers, b""))
            continue
        if headers.get("transfer-encoding") == "chunked":
            body, data = read_chunks(rest)
        else:
            length = int(headers["content-length"])
            expect(len(rest) >= length, "an answer shorter than its Content-Length")
            body, data = rest[:length], rest[length:]
        found.append((status, headers, body))
    return found


def read_chunks(data):
    body = b""
    while True:
        size, end, rest = data.partition(b"\r\n")
        expect(end, "chunks cut short")
        n = int(size, 16)
        expect(rest[n:n + 2] == b"\r\n", "a bad chunk")
        body, data = body + rest[:n], rest[n + 2:]
        if n == 0:
            return body, data


def post(login, body=GOOD_BODY, *extra, line=b"POST /query HTTP/1.1", length=True, host=b"localhost", kind=b"application/json"):
    """A request as bytes, with any of its parts swapped or left out."""
    lines = [line]
    if host is not None:
        lines.append(b"Host: " + host)
    if login is not None:
        lines.append(b"Authorization: " + login)
    if kind is not None:
        lines.append(b"Content-Type: " + kind)
    if length:
        lines.append(b"Content-Length: %d" % len(body))
    return b"\r\n".join([*lines, *extra]) + b"\r\n\r\n" + body


# --- One request, one answer -------------------------------------------------------------------------


def one_shot_attacks(ann):
    """(what, bytes, the code it should get). A tuple of codes is one answer for each. None is a close
    without an answer."""
    ok, line = "ok", lambda text: post(ann, line=text)
    chunks = lambda body, *extra: post(ann, body, b"Transfer-Encoding: chunked", *extra, length=False)
    sized = lambda size: post(ann, GOOD_BODY, b"Content-Length: " + size, length=False)
    whole = b"%x\r\n%s\r\n0\r\n\r\n" % (len(GOOD_BODY), GOOD_BODY)
    asked = lambda **more: post(ann, json.dumps({"database": "shop", "query": "who", **more}).encode())
    given = lambda text: post(ann, b'{"database":"shop","query":"echo","parameters":{"a":' + text + b"}}")
    return [
        ("a good request", post(ann), ok),
        ("a good request in chunks", chunks(whole), ok),
        ("a good request in one-byte chunks", chunks(b"".join(b"1\r\n%c\r\n" % c for c in GOOD_BODY) + b"0\r\n\r\n"), ok),
        # Broken request lines
        ("only line endings", b"\r\n\r\n\r\n\r\n", "bad_http"),
        ("a bare word", b"hello\r\n\r\n", "bad_http"),
        ("no version", line(b"POST /query"), "bad_http"),
        ("two spaces", line(b"POST  /query HTTP/1.1"), "bad_http"),
        ("a tab for a space", line(b"POST\t/query HTTP/1.1"), "bad_http"),
        ("a version that isn't one", line(b"POST /query HTTP/1.x"), "bad_http"),
        ("HTTP/9.9", line(b"POST /query HTTP/9.9"), "http_version"),
        ("HTTP/1.0", line(b"POST /query HTTP/1.0"), "http_version"),
        ("the start of HTTP/2", b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", ("bad_http", "http_version", "not_supported")),
        ("the start of TLS", bytes.fromhex("16030100c8010000c40303") + bytes(range(200)) + b"\r\n\r\n", "bad_http"),
        ("bytes of 0xff", b"\xff" * 300 + b"\r\n\r\n", "bad_http"),
        ("a NUL in the path", line(b"POST /que\x00ry HTTP/1.1"), "bad_http"),
        ("a small method", line(b"post /query HTTP/1.1"), ("not_supported", "bad_http")),
        ("an unknown method", line(b"BREW /query HTTP/1.1"), "not_supported"),
        ("CONNECT", post(ann, b"", line=b"CONNECT localhost:80 HTTP/1.1"), ("bad_target", "unknown_path", "bad_http", "wrong_method")),
        ("OPTIONS", line(b"OPTIONS /query HTTP/1.1"), "wrong_method"),
        ("OPTIONS on everything", line(b"OPTIONS * HTTP/1.1"), ("unknown_path", "wrong_method")),
        ("a whole address", line(b"POST http://localhost/query HTTP/1.1"), "bad_target"),
        ("GET on a query", post(ann, b"", line=b"GET /query HTTP/1.1"), "wrong_method"),
        ("another path", line(b"POST /admin HTTP/1.1"), "unknown_path"),
        ("a question mark", line(b"POST /query?x=1 HTTP/1.1"), "unknown_path"),
        ("dots", line(b"POST /x/../query HTTP/1.1"), "unknown_path"),
        # Headers
        ("no Host", post(ann, host=None), "bad_http"),
        ("two Hosts", post(ann, GOOD_BODY, b"Host: localhost"), "bad_http"),
        ("a header without a colon", post(ann, GOOD_BODY, b"nonsense"), "bad_http"),
        ("a space before a colon", post(ann, GOOD_BODY, b"X-A : 1"), "bad_http"),
        ("a folded header", post(ann, GOOD_BODY, b"X-A: 1\r\n and more"), "bad_http"),
        ("a header with no name", post(ann, GOOD_BODY, b": 1"), "bad_http"),
        ("a NUL in a header", post(ann, GOOD_BODY, b"X-A: 1\x002"), "bad_http"),
        ("line feeds alone", post(ann).replace(b"\r\n", b"\n") + b"\r\n\r\n", "bad_http"),
        ("a bare return", post(ann, GOOD_BODY, b"X-A: 1\rX-B: 2"), "bad_http"),
        ("65 headers", post(ann, GOOD_BODY, *[b"X-%d: 1" % i for i in range(61)]), "head_too_big"),
        ("a header of 17 KB", post(ann, GOOD_BODY, b"X-A: " + b"a" * 17_000), "head_too_big"),
        ("a header of 1 MB", post(ann, GOOD_BODY, b"X-A: " + b"a" * MB), "head_too_big"),
        ("a path of 20 KB", line(b"POST /" + b"a" * 20_000 + b" HTTP/1.1"), "head_too_big"),
        ("an unknown Expect", post(ann, GOOD_BODY, b"Expect: a-miracle"), "bad_expectation"),
        # Lengths
        ("a length of -1", sized(b"-1"), "bad_http"),
        ("a length of +5", sized(b"+5"), "bad_http"),
        ("a length in hex", sized(b"0x21"), "bad_http"),
        ("a length of 1e3", sized(b"1e3"), "bad_http"),
        ("an empty length", sized(b""), "bad_http"),
        ("a length of 30 digits", sized(b"9" * 30), ("bad_http", "body_too_big")),
        ("the longest length there is", sized(b"18446744073709551615"), ("bad_http", "body_too_big")),
        ("a length of 2^63", sized(b"9223372036854775808"), ("bad_http", "body_too_big")),
        ("one byte over the limit", sized(b"8388609"), "body_too_big"),
        ("two lengths that differ", post(ann, GOOD_BODY, b"Content-Length: 5"), "bad_http"),
        ("a list of lengths", sized(b"33, 5"), "bad_http"),
        ("a length and chunks", post(ann, whole, b"Transfer-Encoding: chunked"), "bad_http"),
        # Chunks
        ("a chunk size that isn't one", chunks(b"zz\r\nabc\r\n0\r\n\r\n"), "bad_chunks"),
        ("a chunk of -1", chunks(b"-1\r\nabc\r\n0\r\n\r\n"), "bad_chunks"),
        ("a chunk with no size", chunks(b"\r\nabc\r\n0\r\n\r\n"), "bad_chunks"),
        ("the biggest chunk there is", chunks(b"ffffffffffffffff\r\nabc"), ("bad_chunks", "body_too_big")),
        ("a chunk size past 64 bits", chunks(b"1" + b"0" * 40 + b"\r\nabc"), ("bad_chunks", "body_too_big")),
        ("a chunk over the limit", chunks(b"800001\r\nabc"), "body_too_big"),
        ("a chunk longer than it says", chunks(b"3\r\nabcdef\r\n0\r\n\r\n"), "bad_chunks"),
        ("chunks twice over", post(ann, whole, b"Transfer-Encoding: chunked, chunked", length=False), ("bad_http", "not_supported")),
        ("chunks and gzip", post(ann, whole, b"Transfer-Encoding: gzip, chunked", length=False), ("bad_http", "not_supported")),
        ("another transfer encoding", post(ann, whole, b"Transfer-Encoding: identity", length=False), ("bad_http", "not_supported")),
        ("a body in gzip", post(ann, GOOD_BODY, b"Content-Encoding: gzip"), "compressed_body"),
        # Logging in
        ("no login", post(None), "not_logged_in"),
        ("another way to log in", post(b"Bearer abc"), "not_logged_in"),
        ("two logins", post(ann, GOOD_BODY, b"Authorization: " + ann), "repeated_header"),
        ("a login that isn't base64", post(b"Basic !!!!"), "bad_login_header"),
        ("a login with no colon", post(b"Basic YW5u"), "bad_login_header"),
        ("a login that isn't UTF-8", post(b"Basic /zr/"), "bad_login_header"),
        ("an empty login", post(b"Basic Og=="), "bad_login"),
        ("a bare % in the name", post(b"Basic MTAwJTpwYXNz"), "bad_login_name"),
        ("the wrong password", post(basic("ann", "wrong").encode()), "bad_login"),
        ("the wrong name", post(basic("nobody", "wrong").encode()), "bad_login"),
        ("a password of 2 KB", post(basic("ann", "x" * 2048).encode()), "password_too_long"),
        # Web pages
        ("a page's Origin", post(ann, GOOD_BODY, b"Origin: https://example.com"), "web_page"),
        ("an Origin of null", post(ann, GOOD_BODY, b"Origin: null"), "web_page"),
        ("a page on this site", post(ann, GOOD_BODY, b"Sec-Fetch-Site: same-origin"), "web_page"),
        ("a typed address", post(ann, GOOD_BODY, b"Sec-Fetch-Site: none"), "web_page"),
        ("another host", post(ann, host=b"evil.example"), "unknown_host"),
        ("a host that starts with an address", post(ann, host=b"127.0.0.1.evil.example"), "unknown_host"),
        ("localhost inside another host", post(ann, host=b"localhost.evil.example"), "unknown_host"),
        ("a host with a name in front", post(ann, host=b"x@localhost"), ("unknown_host", "bad_http")),
        ("an empty host", post(ann, host=b""), ("unknown_host", "bad_http")),
        ("127.0.0.1 with a port", post(ann, host=b"127.0.0.1:7654"), ok),
        ("[::1] with a port", post(ann, host=b"[::1]:7654"), ok),
        ("LOCALHOST", post(ann, host=b"LOCALHOST:1"), ok),
        ("a form", post(ann, kind=b"application/x-www-form-urlencoded"), "wrong_content_type"),
        ("plain text", post(ann, kind=b"text/plain"), "wrong_content_type"),
        ("no content type", post(ann, kind=None), "wrong_content_type"),
        ("JSON with a charset", post(ann, kind=b"application/json; charset=utf-8"), ok),
        # What's asked
        ("an empty body", post(ann, b""), "bad_json"),
        ("a list", post(ann, b"[]"), "bad_request_field"),
        ("two documents", post(ann, GOOD_BODY + GOOD_BODY), "bad_json"),
        ("half a document", post(ann, GOOD_BODY[:20]), "bad_json"),
        ("bad UTF-8", post(ann, b'{"database":"shop","query":"\xff\xfe"}'), "bad_utf8"),
        ("half a character", post(ann, b'{"database":"shop","query":"\\ud800"}'), ("bad_json", "bad_utf8")),
        ("100,000 lists inside each other", given(b"[" * 100_000), "json_too_deep"),
        ("100,000 closed lists inside each other", given(b"[" * 100_000 + b"]" * 100_000), "json_too_deep"),
        ("100,000 objects inside each other", given(b'{"json":' * 100_000 + b"1" + b"}" * 100_000), "json_too_deep"),
        ("8 MB of open brackets", post(ann, b"[" * (8 * MB)), "json_too_deep"),
        ("a number of 1,000,000 digits", given(b"9" * MB), ("overflow", "inexact", "bad_parameter")),
        ("a fraction of 1,000,000 digits", given(b"0." + b"3" * MB), "too_long"),
        ("a huge exponent", given(b"1e999999999"), ("overflow", "inexact", "bad_parameter")),
        ("an exponent past 64 bits", given(b"1e99999999999999999999"), ("overflow", "inexact", "bad_parameter")),
        ("a tiny exponent", given(b"1e-999999999"), ("overflow", "inexact", "bad_parameter")),
        ("a float of nothing", given(b'{"float":"nan"}'), ("bad_text", "bad_parameter", "not_finite")),
        ("a repeated field", post(ann, b'{"database":"shop","query":"who","query":"runs"}'), "repeated_request_field"),
        ("a misspelt field", asked(write_ids="x"), "unknown_request_field"),
        ("10,001 parameters", asked(parameters={f"p{i}": i for i in range(10_001)}), "too_many_parameters"),
        ("a transaction", asked(transaction="x"), "not_supported"),
        ("a write ID that isn't one", asked(write_id="x" * 100_000), "bad_write_id"),
        ("a write ID of lists", asked(write_id=[[]]), "bad_write_id"),
        ("a time limit of nothing", asked(time_limit_ms=0), "bad_request_field"),
        ("a time limit of 11 minutes", asked(time_limit_ms=660_000), "time_limit_too_long"),
        ("the longest time limit there is", asked(time_limit_ms=2**63 - 1), "time_limit_too_long"),
        ("a time limit past 64 bits", asked(time_limit_ms=2**64), ("bad_request_field", "time_limit_too_long")),
        ("a row limit of -1", asked(row_limit=-1), "bad_request_field"),
        ("too many rows", post(ann, b'{"database":"shop","query":"rows 20","row_limit":19}'), "too_many_rows"),
        ("just enough rows", post(ann, b'{"database":"shop","query":"rows 20","row_limit":20}'), ok),
        ("out of time while busy", post(ann, b'{"database":"shop","query":"work 3000","time_limit_ms":100}'), "out_of_time"),
        ("out of time while waiting", post(ann, b'{"database":"shop","query":"wait 3000","time_limit_ms":100}'), "out_of_time"),
        ("saved just past the time limit", post(ann, b'{"database":"shop","query":"late 300 1","time_limit_ms":100}'), ok),
        ("a big answer that fails", post(ann, b'{"database":"shop","query":"fail after 100"}'), "made_to_fail"),
        # Several at once
        ("two at once", post(ann) + post(ann), (ok, ok)),
        ("fifty at once", post(ann) * 50, (ok,) * 50),
        ("a good one, then nonsense", post(ann) + b"nonsense\r\n\r\n", (ok, "bad_http")),
        ("a bad one, then a good one", post(ann, b"[]") + post(ann), ("bad_request_field", ok)),
        ("a refused one, then a good one hidden in its body", post(None, post(ann)), "not_logged_in"),
        ("a request hidden after chunks", chunks(whole) + post(ann), (ok, ok)),
        ("health", b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n", ok),
        ("health from a browser", b"GET /health HTTP/1.1\r\nHost: localhost\r\nSec-Fetch-Site: none\r\n\r\n", ok),
        ("health from a page", b"GET /health HTTP/1.1\r\nHost: localhost\r\nSec-Fetch-Site: cross-site\r\n\r\n", "web_page"),
        ("health with an Origin", b"GET /health HTTP/1.1\r\nHost: localhost\r\nOrigin: https://example.com\r\n\r\n", "web_page"),
        ("health by another name", b"GET /health HTTP/1.1\r\nHost: evil.example\r\n\r\n", "unknown_host"),
        ("POST on health", b"POST /health HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n", "wrong_method"),
        ("health with a body", b"GET /health HTTP/1.1\r\nHost: localhost\r\nContent-Length: 9999\r\n\r\n", ok),
    ]


def code_of(body):
    document = json.loads(body)
    check_marks(body)
    return document["error"]["code"] if "error" in document else "ok"


def one_shot(server, data, want):
    """Sends everything, says there's no more once the answers are in, and compares them."""
    s = connect(server.port)
    wanted = want if isinstance(want, tuple) and want[0] == "ok" or isinstance(want, tuple) and "ok" in want else None
    try:
        sender = threading.Thread(target=send, args=(s, data), daemon=True)
        sender.start()
        got, end, n = b"", "silent", len(wanted) if wanted else 1
        while True:
            try:
                piece = s.recv(65536)
            except socket.timeout:
                break
            except ConnectionResetError:
                end = "reset"
                break
            if not piece:
                end = "closed"
                break
            got += piece
            try:
                if len(answers_in(got)) >= n:
                    break
            except (Wrong, ValueError, KeyError):
                pass
        codes = tuple(code_of(body) for _, _, body in answers_in(got))
        expect(end != "reset", f"the answer was lost to a reset, after {codes}")
        if wanted:
            expect(codes == wanted, f"wanted {wanted}, got {codes}")
        else:
            choices = want if isinstance(want, tuple) else (want,)
            expect(len(codes) == 1 and codes[0] in choices, f"wanted {want}, got {codes}, then {end}")
        return codes
    finally:
        s.close()


# --- Attacks that take time or many connections ------------------------------------------------------


def slow_head(server, ann):
    """One byte at a time, and never the end. The whole head has one time limit, not each byte."""
    s = connect(server.port)
    started = time.monotonic()
    try:
        for b in post(ann):
            s.sendall(bytes([b]))
            time.sleep(0.05)
    except (BrokenPipeError, ConnectionResetError):
        pass
    got, _ = read_all(s)
    took = time.monotonic() - started
    expect(b"head_too_slow" in got, f"got {got[-200:]!r}")
    in_time(took < 5, f"it took {took:.1f} s")


def slow_body(server, ann):
    s = connect(server.port)
    s.sendall(post(ann, b"", b"Content-Length: 1000", length=False))
    try:
        for _ in range(100):
            s.sendall(b" ")
            time.sleep(0.05)
    except (BrokenPipeError, ConnectionResetError):
        pass
    got, _ = read_all(s)
    expect(b"request_too_slow" in got, f"got {got[-200:]!r}")


def body_never_comes(server, ann):
    s = connect(server.port)
    s.sendall(post(ann, b"", b"Content-Length: 8000000", length=False))
    got, end = read_all(s)
    expect(b"request_too_slow" in got and end == "closed", f"got {got[-200:]!r}, {end}")


def chunks_never_end(server, ann):
    """Chunk extensions and trailers that go on for ever, sent as fast as they can be."""
    for start in (b"5;", b"0\r\nX: ", b"000000000"):
        s = connect(server.port)
        s.sendall(post(ann, start, b"Transfer-Encoding: chunked", length=False))
        sent = 0
        started = time.monotonic()
        try:
            while sent < 64 * MB and time.monotonic() - started < 6:
                s.sendall(b"0" * 65536)
                sent += 65536
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass
        got, _ = read_all(s)
        expect(not got or b'"error"' in got, f"got {got[-200:]!r}")
        in_time(time.monotonic() - started < 6, f"{start!r} went on for {time.monotonic() - started:.1f} s")
        s.close()


def always_more(server, ann, seconds, begun=None):
    """Sends a body that never ends, and always has its next bytes ready, so the server never waits for any. Gives back the answer, and how
    long it took.

    Each byte of the body comes in a chunk of its own with 4,000 that don't count, so its size never gets near the limit. If nothing ends
    it, the client gives up after so many seconds. One call sends 32 MB, so that Python isn't needed in between and leaves no gap."""
    pieces = (b"1;" + b"e" * 4000 + b"\r\n \r\n") * 8000
    s = connect(server.port, seconds + 20)
    started = time.monotonic()
    s.sendall(post(ann, b"", b"Transfer-Encoding: chunked", length=False))
    if begun:
        begun.wait()

    def keep_sending():
        while time.monotonic() < started + seconds:
            try:
                s.sendall(pieces)
            except OSError:
                return

    sender = threading.Thread(target=keep_sending)
    sender.start()
    try:
        got = read_to(s, b"}}")
        return got, took_since(started)
    finally:
        # That stops the sender too.
        with contextlib.suppress(OSError):  # The server may have closed it by now.
            s.shutdown(socket.SHUT_RDWR)
        sender.join()
        s.close()


def never_a_gap(server, ann):
    """It hears that its time is up while it's still sending, and not only when it first makes a pause."""
    # Three, because a busy machine can make one of them pause.
    for got, took in side_by_side([lambda: always_more(server, ann, 12)] * 3, 3):
        expect(got.startswith(b"HTTP/1.1 408 ") and b"request_too_slow" in got, f"got {got[:300]!r}")
        in_time(took < 4, f"it had 1 s, and heard that after {took:.1f} s")


def here_before_its_time_was_up(server, ann):
    """The body arrives at once, but the server only gets to it after the time is up, because the login took so long. That isn't the
    client's fault. Twice on one connection, because what counted for one request mustn't change the next."""
    idle, h = server.client(), Hanging(server)
    s = connect(server.port)
    in_one_chunk = b"%x\r\n%s\r\n0\r\n\r\n" % (len(GOOD_BODY), GOOD_BODY)
    for body, kind in ((GOOD_BODY, b"Content-Length: %d" % len(GOOD_BODY)), (in_one_chunk, b"Transfer-Encoding: chunked")):
        for end in ("hangs", "go"):
            h.file("log_in", end).unlink(missing_ok=True)
        idle.value("hang log_in")
        s.sendall(post(ann, b"", kind, length=False))
        h.wait_for("log_in")
        s.sendall(body)
        time.sleep(1.5)
        h.let_go("log_in")
        got = read_to(s, b'"complete":true}')
        expect(got.startswith(b"HTTP/1.1 200 ") and got.endswith(b'"complete":true}'), f"got {got[:300]!r}")
    s.close()


def stop_while_more_comes(server, ann):
    """Nothing else ends these within a minute."""
    begun = threading.Barrier(4)

    def stop():
        begun.wait()
        # On a busy machine they can have sent it all before the server has taken any of them, and then it closes them without an answer.
        wait_until_held(server, "connections", 3)
        time.sleep(0.5)
        return server.stop()

    *answers, (code, took) = side_by_side([lambda: always_more(server, ann, 12, begun)] * 3 + [stop], 4)
    for got, _ in answers:
        expect(got.startswith(b"HTTP/1.1 503 ") and b'"stopping"' in got, f"got {got[:300]!r}")
    expect(code == 0, f"exit {code} after {took:.1f} s")
    in_time(took < 5, f"it took {took:.1f} s to stop")


def stop_while_all_is_quiet(server, ann):
    """Each client has sent part of a request, says nothing more, and has a minute left for the rest."""
    in_a_chunk = post(ann, b"%x\r\n" % len(GOOD_BODY) + GOOD_BODY[:9], b"Transfer-Encoding: chunked", length=False)
    clients = []
    for part in (post(ann)[:40], post(ann, GOOD_BODY)[:-5], in_a_chunk):
        clients.append(connect(server.port))
        clients[-1].sendall(part)
    wait_until_held(server, "connections", 3)
    time.sleep(0.5)
    code, took = server.stop()
    for s in clients:
        got = read_to(s, b"}}")
        expect(got.startswith(b"HTTP/1.1 503 ") and b'"stopping"' in got, f"got {got[:300]!r}")
        s.close()
    expect(code == 0, f"exit {code} after {took:.1f} s")
    in_time(took < 5, f"it took {took:.1f} s to stop")


def endless_head(server, ann):
    """It's refused at once. The server drops what still comes for 2 seconds, then closes."""
    s = connect(server.port)
    started = time.monotonic()
    line = b"X-A: " + b"a" * 65_000 + b"\r\n"
    try:
        s.sendall(b"POST /query HTTP/1.1\r\n")
        while time.monotonic() - started < 5:
            s.sendall(line)
    except (BrokenPipeError, ConnectionResetError):
        pass
    in_time(time.monotonic() - started < 3.5, "it kept reading an endless head")
    s.close()


def login_before_body(server, ann):
    """Without a login, nobody gets to make the server wait for, or hold, a body."""
    s = connect(server.port, 1)
    s.sendall(post(basic("ann", "wrong").encode(), b"", b"Content-Length: 8000000", length=False))
    got, _ = read_all(s)
    expect(b"bad_login" in got, f"got {got[-200:]!r}")
    s.close()


def refusal_reaches_a_sender(server, ann):
    """A client that's busy sending a big body still gets to read why it was refused."""
    for _ in range(5):
        s = connect(server.port)
        send(s, post(None, b"x" * (4 * MB)))
        got, end = read_all(s)
        expect(b"not_logged_in" in got, f"got {got[-200:]!r}, {end}")
        s.close()
        # Python's own client only reads the answer if it could send everything.
        c = Client(server.port, "ann", "wrong")
        try:
            status, _ = c.send(b"x" * (7 * MB))
        except OSError as e:
            raise Wrong(f"the client couldn't finish sending: {e!r}") from None
        expect(status == 401, f"got {status}")
        c.close()


def refused_early(server):
    """A connection whose request was refused before its body came, and when."""
    s = connect(server.port, timeout=40)
    s.sendall(post(None, b"", b"Content-Length: 7000000", length=False))
    return s, time.monotonic()


def still_sending(server, ann):
    """A client that goes on sending after it was refused hears within about 3 seconds that nobody is there, and can still read the answer
    then. One that has nothing more to send, or closes in time, gets no reset.

    Once, one didn't hear for a minute: Linux told it that there's no room for more, and by the time it asked again nobody was there to say
    otherwise. Nothing here brings that about, not even on a server with the fault. So this also looks at what mends it: the server stays for
    a second after it has stopped reading, and Linux asks again well within that."""

    def reads_why(s):
        s.settimeout(5)
        got, end = read_all(s)
        s.close()
        expect(b"not_logged_in" in got and got.endswith(b"}"), f"the answer couldn't be read any more: {got!r}")
        return end

    def sends(s, started, piece, pause):
        """Until it hears that nobody is there."""
        try:
            while time.monotonic() - started < 45:
                s.sendall(piece)
                time.sleep(pause)
        except (BrokenPipeError, ConnectionResetError):
            in_time(took_since(started) < 4, f"it went on with pieces of {len(piece)} bytes for {took_since(started):.1f} s")
            return
        except socket.timeout:
            pass
        raise Wrong(f"it sent pieces of {len(piece)} bytes for 40 seconds, and never heard that nobody is there")

    def goes_on(piece, pause):
        s, started = refused_early(server)
        sends(s, started, piece, pause)
        reads_why(s)

    def closes(sent):
        s, started = refused_early(server)
        s.sendall(sent)
        expect(s.recv(1, socket.MSG_PEEK), "it got no answer")
        s.shutdown(socket.SHUT_WR)
        end = reads_why(s)
        expect(end == "closed" or took_since(started) > 1.5, f"it closed after {len(sent)} bytes, and got a {end}")

    # The first of these to go counts, because a busy machine can keep any of them for longer.
    quiet = [refused_early(server) for _ in range(3)]
    for s, _ in quiet:
        expect(s.recv(1, socket.MSG_PEEK), "it got no answer")
    while server.held()["connections"] == 3:
        expect(time.monotonic() - quiet[0][1] < 45, "it never closed a quiet connection")
        time.sleep(0.02)
    stayed = time.monotonic() - quiet[0][1]
    expect(stayed > 2.9, f"the server closed a quiet connection after {stayed:.1f} s, which leaves no time for a byte to come")
    in_time(stayed < 4.5, f"the server kept a quiet connection for {stayed:.1f} s")
    for s, _ in quiet:
        end = reads_why(s)
        expect(end == "closed", f"it sent nothing more, and got a {end}")
    side_by_side([lambda: goes_on(b"x" * 65536, 0), lambda: goes_on(b"x", 0.1)] + [lambda n=n: closes(b"x" * n) for n in (0, 1, 100_000)], 5)
    # The server gets no processor for longer than it would read, while the client fills all the room there is. So there's nothing it could send
    # until Linux says that there's room again, or that nobody is there.
    s, started = refused_early(server)
    time.sleep(0.2)
    server.process.send_signal(signal.SIGSTOP)
    s.settimeout(0.5)
    try:
        while True:
            s.sendall(b"x" * 65536)
    except socket.timeout:
        pass
    time.sleep(max(0, started + 2.5 - time.monotonic()))
    server.process.send_signal(signal.SIGCONT)
    s.settimeout(40)
    sends(s, time.monotonic(), b"x" * 65536, 0)
    reads_why(s)


# A body that no pair of sockets can hold, so a client that sends all of it relies on the server to take it.
WHOLE_BODY = 12 * MB


def early_refusals(ann):
    """Every way to be refused before the body has all arrived: what, the code, what the client sends first, how long it
    waits then, and what it sends after that."""
    def head(*extra, login=ann, size=WHOLE_BODY, **more):
        return post(login, b"", b"Content-Length: %d" % size, *extra, length=False, **more)

    def chunked(*extra):
        return post(ann, b"", b"Transfer-Encoding: chunked", *extra, length=False)

    line = lambda text: head(line=text)
    body = b"x" * WHOLE_BODY
    chunks = in_chunks(body, MB)
    return [
        ("a broken request line", "bad_http", line(b"POST /query HTTP/1.x"), 0, body),
        ("HTTP/1.0", "http_version", line(b"POST /query HTTP/1.0"), 0, body),
        ("a head that's too big", "head_too_big", head(b"X-A: " + b"a" * 17_000), 0, body),
        ("a head that's too slow", "head_too_slow", head()[:-2], 2.2, b"\r\n" + body),
        ("an unknown Expect", "bad_expectation", head(b"Expect: a-miracle"), 0, body),
        ("an unknown method", "not_supported", line(b"BREW /query HTTP/1.1"), 0, body),
        ("a bad name for the request", "bad_request_id", head(b"Hemolith-Request: a b"), 0, body),
        ("a header twice", "repeated_header", head(b"Authorization: " + ann), 0, body),
        ("another host", "unknown_host", head(host=b"evil.example"), 0, body),
        ("a whole address", "bad_target", line(b"POST http://localhost/query HTTP/1.1"), 0, body),
        ("a page's Origin", "web_page", head(b"Origin: https://example.com"), 0, body),
        ("another path", "unknown_path", line(b"POST /admin HTTP/1.1"), 0, body),
        ("PUT", "wrong_method", line(b"PUT /query HTTP/1.1"), 0, body),
        ("a form", "wrong_content_type", head(kind=b"application/x-www-form-urlencoded"), 0, body),
        ("a body in gzip", "compressed_body", head(b"Content-Encoding: gzip"), 0, body),
        ("no login", "not_logged_in", head(login=None), 0, body),
        ("a login that isn't base64", "bad_login_header", head(login=b"Basic !!!!"), 0, body),
        ("a bare % in the name", "bad_login_name", head(login=b"Basic MTAwJTpwYXNz"), 0, body),
        ("a password of 2 KB", "password_too_long", head(login=basic("ann", "x" * 2048).encode()), 0, body),
        ("the wrong password", "bad_login", head(login=basic("ann", "wrong").encode()), 0, body),
        ("a body that's too big", "body_too_big", head(size=WHOLE_BODY + 5 * MB), 0, body + b"x" * 5 * MB),
        ("chunks that are too big together", "body_too_big", chunked() + in_chunks(b"x" * 16 * MB, MB)[:-5], 0, chunks),
        ("broken chunks", "bad_chunks", chunked() + chunks[:MB + 9], 0, b"zz\r\n" + chunks),
        ("a chunk size that never ends", "bad_chunks", chunked(), 0, b"1;" + body),
        ("a body that's too slow", "request_too_slow", head() + body[:MB], 3.2, body[MB:]),
        # Not a refusal, but the answer is ready before the body as well.
        ("health with a body", "ok", line(b"GET /health HTTP/1.1"), 0, body),
    ]


def sends_it_all_first(s, first, pause, rest, slowly):
    """A client that reads nothing until it has sent its whole request, or can't any more. Gives back whether it could,
    the code in its answer if it got a whole one, how the connection was then, and the seconds since `pause` was over."""
    s.settimeout(8)
    started, sent, got, code, end = time.monotonic(), True, b"", None, "open"
    try:
        s.sendall(first)
        time.sleep(pause)
        started = time.monotonic()
        # Slowly would take over 9 seconds.
        for piece in (rest[i:i + 65536] for i in range(0, len(rest), 65536)) if slowly else (rest,):
            s.sendall(piece)
            time.sleep(0.05 if slowly else 0)
    except (BrokenPipeError, ConnectionResetError):
        sent = False
    except socket.timeout:
        return False, None, "stuck while sending", took_since(started)
    while code is None and end == "open":
        try:
            piece = s.recv(65536)
            got += piece
            end = "open" if piece else "closed"
            ((_, _, body),) = answers_in(got)
            code = code_of(body)
        except socket.timeout:
            end = "silent"
        except ConnectionResetError:
            end = "reset"
        except (Wrong, ValueError, KeyError):
            pass  # nothing yet, or half an answer
    s.close()
    return sent, code, end, took_since(started)


def refused_before_the_end(server, ann):
    """However a request is refused before all of it has arrived, a client that sends everything before it reads anything
    can still read why. If it sends slowly, it's cut off within 4 seconds and can read it then."""
    kinds = early_refusals(ann)
    # A new refusal in the code has to be tried here as well, unless it only comes once the whole body is there.
    later = {"time_limit_too_long", "client_left", "too_busy", "structure_busy", "memory_busy", "answers_busy", "answer_too_big"}
    tried = {code for _, code, *_ in kinds} | {"too_many_connections", "too_many_bodies", "stopping"}
    code = "".join((Path(__file__).parents[1] / f"{name}.blood").read_text() for name in ("connection", "head", "room"))
    new = set(re.findall(r'"([a-z]+(?:_[a-z]+)+)"', code)) - later - tried
    expect(not new, f"nobody has tried a client that sends everything first with {new}")

    body, jobs = b"x" * WHOLE_BODY, []

    def add(what, want, port, first, pause, rest, before=b""):
        for slowly in (False, True):
            s = connect(port)
            s.sendall(before)
            jobs.append((what, want, slowly, lambda s=s, slowly=slowly: sends_it_all_first(s, first, pause, rest, slowly)))

    # There's room for one of these bodies at a time, or for many.
    sizes = {"max_body_bytes": 16 * MB, "max_bodies_bytes": 60 * MB, "idle_time_ms": 60_000, "head_time_ms": 60_000, "request_time_ms": 60_000}
    with Server(server.program, connections=1) as full, Server(server.program, **sizes) as no_room, Server(server.program, **{**sizes, "max_bodies_bytes": 1024 * MB}) as stopping:
        head = {s: post(basic("ann", s.passwords["ann"]).encode(), b"", b"Content-Length: %d" % WHOLE_BODY, length=False) for s in (full, no_room, stopping)}
        first, holds = full.client(), connect(no_room.port)
        first.value("who")
        holds.sendall(head[no_room])
        wait_until_held(no_room, "bodies")
        # These are open before the server is told to stop, and go on a second later. By then it has seen that.
        for what, want, before, rest in [("stopping with half a head", "stopping", head[stopping][:60], head[stopping][60:] + body),
                                         ("stopping with half a body", "stopping", head[stopping] + body[:MB], body[MB:]),
                                         ("stopping before anything was sent", None, b"", head[stopping] + body)]:
            add(what, want, stopping.port, b"", 1, rest, before)
        wait_until_held(stopping, "bodies")
        for kind in kinds:
            add(kind[0], kind[1], server.port, *kind[2:])
        add("no room for the body", "too_many_bodies", no_room.port, head[no_room], 0, body)
        stopping.process.send_signal(signal.SIGTERM)
        add("too many connections", "too_many_connections", full.port, head[full], 0, body)
        results = side_by_side([job for *_, job in jobs], len(jobs))
        first.close()
        holds.close()

    wrong = []
    for (what, want, slowly, _), (sent, code, end, took) in zip(jobs, results, strict=True):
        # Without an answer, it has to hear while it's still sending. Many clients only read an answer if they could
        # send everything, so one that's quick has to be able to do that.
        right = not sent if want is None else sent or slowly
        if code != want or not right:
            wrong.append(f"{what}, {'slowly' if slowly else 'at once'}: {'sent it all' if sent else 'cut off'}, then {code}, {end}, after {took:.1f} s")
    expect(not wrong, "\n         ".join(wrong))
    in_time(max(took for *_, took in results) < 4, f"the last one took {max(took for *_, took in results):.1f} s")
    for slowly in (False, True):
        ends = [(what, sent, code, took) for (what, _, how, _), (sent, code, _, took) in zip(jobs, results) if how == slowly]
        print(f"      Sent {'slowly' if slowly else 'at once'}: {sum(code is not None for _, _, code, _ in ends)} of {len(ends)} could read the answer, "
              f"{sum(sent for _, sent, *_ in ends)} of them after sending everything, and it took up to {max(took for *_, took in ends):.1f} s. "
              f"Only an error: {', '.join(what for what, _, code, _ in ends if code is None)}")


def expect_continue(server, ann):
    s = connect(server.port)
    s.sendall(post(ann, b"", b"Expect: 100-continue", b"Content-Length: %d" % len(GOOD_BODY), length=False))
    first = s.recv(1000)
    expect(first == b"HTTP/1.1 100 Continue\r\n\r\n", f"got {first!r}")
    s.sendall(GOOD_BODY)
    expect(b'"complete":true' in s.recv(1000), "no answer after the body")
    s.close()
    s = connect(server.port)
    s.sendall(post(None, b"", b"Expect: 100-continue", b"Content-Length: 33", length=False))
    got, _ = read_all(s)
    expect(b"not_logged_in" in got and b"100 Continue" not in got, f"got {got!r}")
    s.close()


def dropped(server, ann):
    """Hundreds of connections, opened and dropped in every way."""
    data = post(ann)
    room = server.longest_file_table()
    for i in range(600):
        s = connect(server.port)
        if i % 4 == 1:
            s.sendall(data[: i % len(data)])
        if i % 4 == 2:
            s.sendall(data)
        if i % 4 == 3:
            s.sendall(data[: i % len(data)])
            reset(s)
        else:
            s.close()
    # Making room for more open files can stop every thread for seconds, on a busy machine.
    expect(server.longest_file_table() == room >= 512, f"room for {room} open files became {server.longest_file_table()}")


def named_requests(server, ann):
    """Every answer has the name its own request came with, and only a good name is ever repeated."""
    get = lambda *lines: b"\r\n".join([b"GET /health HTTP/1.1", b"Host: localhost", *lines]) + b"\r\n\r\n"
    asks = lambda query, **more: json.dumps({"database": "shop", "query": query, **more}).encode()
    name = lambda n: b"Hemolith-Request: r-%d" % n
    good = [
        ("ok", lambda *h: post(ann, GOOD_BODY, *h)), ("ok", lambda *h: get(*h)), ("ok", lambda *h: post(ann, asks("rows 20000"), *h)),
        ("bad_json", lambda *h: post(ann, b"{", *h)), ("made_to_fail", lambda *h: post(ann, asks("fail after 1"), *h)),
        ("unknown_database", lambda *h: post(ann, b'{"database":"x","query":"who"}', *h)), ("out_of_time", lambda *h: post(ann, asks("wait 500", time_limit_ms=20), *h)),
        ("disk_full", lambda *h: post(ann, asks("full"), *h)), ("saved_without_answer", lambda *h: post(ann, asks("open 0 late"), *h)),
        ("write_id_too_old", lambda *h: post(ann, asks("old"), *h)),
    ]
    # These end the connection, so each comes last.
    last = [
        ("not_logged_in", lambda *h: post(None, GOOD_BODY, *h)), ("bad_login", lambda *h: post(basic("ann", "x").encode(), GOOD_BODY, *h)),
        ("unknown_host", lambda *h: post(ann, GOOD_BODY, *h, host=b"evil.example")), ("web_page", lambda *h: post(ann, GOOD_BODY, *h, b"Origin: x")),
        ("http_version", lambda *h: post(ann, GOOD_BODY, *h, line=b"POST /query HTTP/1.0")), ("unknown_path", lambda *h: post(ann, GOOD_BODY, *h, line=b"POST /x HTTP/1.1")),
        ("wrong_method", lambda *h: post(ann, b"", *h, line=b"GET /query HTTP/1.1")), ("repeated_header", lambda *h: post(ann, GOOD_BODY, *h, b"Authorization: " + ann)),
        ("wrong_content_type", lambda *h: post(ann, GOOD_BODY, *h, kind=b"text/plain")), ("body_too_big", lambda *h: post(ann, b"", *h, b"Content-Length: 8388609", length=False)),
        ("bad_chunks", lambda *h: post(ann, b"x\r\n", *h, b"Transfer-Encoding: chunked", length=False)),
        ("request_too_slow", lambda *h: post(ann, b"", *h, b"Content-Length: 5", length=False)),
    ]
    count = 0
    for (code, ending), named in [(e, n) for e in last for n in (True, False)]:
        # All of them on one connection, every other one without a name.
        sent, want = b"", []
        for i, (each, ask) in enumerate(good):
            count += 1
            has = i % 2 == (count // len(good)) % 2
            sent += ask(*([name(count)] if has else []))
            want.append((each, "r-%d" % count if has else None))
        sent += ending(*([name(9999)] if named else []))
        want.append((code, "r-9999" if named else None))
        s = connect(server.port, 8)
        send(s, sent)
        got, _ = read_all(s)
        s.close()
        found = [(code_of(body), headers.get("hemolith-request")) for _, headers, body in answers_in(got)]
        expect(found == want, f"wanted {want}, got {found}")
        expect(got.lower().count(b"\nhemolith-request:") == len([w for w in want if w[1]]), "a name came twice")
    for bad in (b"", b"a b", b"a_b", b"a" * 65, b"\xff", b"a;b", b"a,b", b"a\r\nHemolith-Request: a", b"a\r\nX: 1\r\nhemolith-request: b"):
        for ask in (lambda *h: post(ann, GOOD_BODY, *h), get, lambda *h: post(None, GOOD_BODY, *h)):
            s = connect(server.port)
            # A name from the request before mustn't come back either.
            send(s, post(ann, GOOD_BODY, name(1)) + ask(b"Hemolith-Request: " + bad))
            got, _ = read_all(s)
            s.close()
            found = [(code_of(body), headers.get("hemolith-request")) for _, headers, body in answers_in(got)]
            expect(found == [("ok", "r-1"), ("bad_request_id", None)], f"{bad!r} got {found}")
    # A saved reply doesn't keep its name.
    write = {"write_id": "%08x-%04x-7000-8000-000000000001" % divmod(int(time.time() * 1000), 65536)}
    found = []
    for n in (1, 2, None):
        s = connect(server.port, 2)
        send(s, post(ann, asks("add 1", **write), *([name(n)] if n else []), b"Connection: close"))
        ((status, headers, body),) = answers_in(read_all(s)[0])
        s.close()
        found.append((status, headers.get("hemolith-request"), body))
    expect([f[1] for f in found] == ["r-1", "r-2", None] and len({(f[0], f[2]) for f in found}) == 1, f"got {found}")


def half_then_reset(server, ann):
    big = post(ann, b'{"database":"shop","query":"rows 200000"}')
    for data in (post(ann)[:100], post(ann)[:-5], big, post(ann) * 20):
        for wait in (0, 0.02):
            s = connect(server.port)
            s.sendall(data)
            time.sleep(wait)
            reset(s)


def slow_reader(server, ann):
    """A reader that takes almost nothing holds up its own query, and only until its time is up."""
    before = server.log().count("code=out_of_time")
    s = connect(server.port, small_window=True)
    s.sendall(post(ann, b'{"database":"shop","query":"rows 1000000","time_limit_ms":3000}'))
    # Nothing is read until it's over. The answer is far more than the connection can hold, so the server is stuck
    # sending it, and only its look at the time there can end this.
    started = time.monotonic()
    while server.log().count("code=out_of_time") == before:
        expect(took_since(started) < 10, "a query went on after its time was up, because nobody read its answer")
        time.sleep(0.02)
    got, _ = read_all(s)
    expect(b'"complete"' not in got, "a cut answer said it was complete")
    expect(not got.endswith(b"0\r\n\r\n"), "a cut answer had HTTP's ending")
    s.close()


def saved_too_late(server, ann):
    """Work that's saved just after its time is up still gets its whole answer, however big."""
    got = server.client().ask("late 300 200000", time_limit_ms=100)
    expect(len(got["rows"]) == 200_000, "the answer came back wrong")


def reader_leaves(server, ann):
    """The query stops soon after its reader has gone."""
    for query in (b"rows 50000000", b"wait 60000", b"work 60000"):
        s = connect(server.port)
        s.sendall(post(ann, b'{"database":"shop","query":"%s"}' % query))
        time.sleep(0.2)
        before = server.log().count("code=client_left")
        s.close()
        soon(f"{query} went on after its reader left", lambda: server.log().count("code=client_left") > before, 2)


def deaf_work_ends(server, ann):
    """Work that can't look for its client itself ends soon after its client has left, however it went. What others asked for goes on, and
    nothing ever says to it that its client may have gone, even if the client has sent more."""
    leave = (lambda s: s.close(), reset, lambda s: s.shutdown(socket.SHUT_WR))

    def ask(ms, more):
        s = connect(server.port, timeout=60)
        s.sendall(post(ann, query(f"deaf {ms}", time_limit_ms=60_000)) + more)
        return s

    gone = [ask(60_000, b"X" * n) for n in (0, 1, 70_000) for _ in leave]
    stays = [ask(4_000, more) for more in (b"", post(ann, query("echo", parameters={"n": 7}))) for _ in range(6)]
    wait_until_held(server, "running", len(gone) + len(stays))
    time.sleep(0.2)
    before = server.log().count(" code=client_left ")
    for i, s in enumerate(gone):
        leave[i % len(leave)](s)
    soon("deaf work went on after its client had left", lambda: server.log().count(" code=client_left ") == before + len(gone), 2)
    for i, s in enumerate(stays):
        want = [0, 7] if i >= 6 else [0]
        got, _ = take_answers(s, b"", len(want))
        expect(got == want, f"a client that stayed got {got}, and not {want}")
    for s in gone + stays:
        s.close()


def gone_holds_nothing(server, ann):
    """A client that has gone gives up its turn, however it went and whatever it sent before that.

    That's for as much as the socket can hold. If a client sends more, Linux only passes on that it closed after the
    server has read the rest, which it does when the request is over."""
    ways = {
        "closed": lambda s: s.close(),
        "reset": reset,
        "closed its side": lambda s: s.shutdown(socket.SHUT_WR),
    }
    for query, reads in ((b"wait 60000", False), (b"rows 60000 60000", True)):
        for how, leave in ways.items():
            for early in (0, 1, 70_000):
                gone = [connect(server.port, small_window=reads) for _ in range(2)]
                for s in gone:
                    s.sendall(post(ann, b'{"database":"shop","query":"%s","time_limit_ms":60000}' % query) + b"X" * early)
                wait_until_held(server, "running", 2)
                if reads:
                    # The answer fills what the connection can hold, so the server has to wait for this client to read.
                    # After that it has nothing to send for a long time.
                    time.sleep(0.2)
                    for s in gone:
                        got, began = 0, time.monotonic()
                        s.settimeout(0.3)
                        # It's quiet once all of it has come. On a busy machine it can also be quiet before that.
                        while True:
                            try:
                                piece = s.recv(65536)
                                expect(piece, f"it closed after {got} bytes")
                                got += len(piece)
                            except socket.timeout:
                                if got > 5 * MB:
                                    break
                                expect(time.monotonic() - began < 20, f"only {got} bytes came in 20 seconds")
                for s in gone:
                    leave(s)
                started = time.monotonic()
                while server.held()["running"]:
                    # Far less than the 60 seconds they'd take, and enough for a busy machine.
                    expect(took_since(started) < 15, f"'{query.decode()}' held its turn after its client {how} with {early} bytes waiting")
                    time.sleep(0.02)
                still_right(server)
                for s in gone:
                    if how == "closed its side":
                        s.settimeout(5)
                        rest, end = read_all(s)
                        expect(b'"complete"' not in rest and end in ("closed", "reset"), f"after closing its side it got {rest[-200:]!r}, {end}")
                    s.close()


def leaves_before_the_save(server, ann):
    """A write isn't saved if its client leaves after it began and before it's saved, however short that is.

    The write looks for its client, works for 40 ms, and looks again. So a client that has left within 40 ms of sending it has always
    gone before that second look."""
    ways, ms, asked, in_time = (lambda s: s.close(), reset, lambda s: s.shutdown(socket.SHUT_WR)), 40, 0, 0
    before = int(server.client().value("total"))
    for _ in range(6):
        lines, group = len(re.findall(" request=", server.log())), []
        for n in range(12):
            s, more = connect(server.port), {"write_id": v7()} if n % 2 else {}
            group.append((s, time.monotonic(), ways[n % 3]))
            s.sendall(post(ann, query(f"add_slowly 1 {ms}", **more)))
        # Long enough for most of them to begin.
        time.sleep(0.01)
        for s, sent, leave in group:
            leave(s)
            in_time += time.monotonic() - sent < ms / 1000
        asked += len(group)
        until = time.monotonic() + 10
        while len(re.findall(" request=", server.log())) < lines + len(group):
            expect(time.monotonic() < until, "a write never ended")
            time.sleep(0.01)
        for s, _, _ in group:
            s.close()
    saved = int(server.client().value("total")) - before
    expect(in_time >= asked / 3, f"only {in_time} of {asked} clients left in time, so this shows nothing")
    expect(saved <= asked - in_time, f"{saved} of {asked} writes were saved, and {in_time} clients had left before that was decided")
    left = server.log().count(" code=client_left ")
    expect(left == asked - saved, f"{asked - saved} writes weren't saved, and the log says of {left} that the client left")


def ask_echo(ann, n, *extra):
    return post(ann, b'{"database":"shop","query":"echo","parameters":{"n":%d}}' % n, *extra)


def take_answers(s, buffer, count):
    """The next answers on a connection, as the numbers they echo, and what's left over. It never reads past what's there."""
    found = []
    while len(found) < count:
        while b"\r\n\r\n" not in buffer or len(buffer) < (size := buffer.index(b"\r\n\r\n") + 4 + int(re.search(rb"Content-Length: (\d+)", buffer)[1])):
            piece = s.recv(65536)
            expect(piece, f"the server closed after {found}, with {count} asked for")
            buffer += piece
        ((status, _, body),) = answers_in(buffer[:size])
        expect(status == 200, f"got {status} {body[:200]}")
        ((value,),) = json.loads(body)["rows"]
        found.append(int(value))
        buffer = buffer[size:]
    return found, buffer


def sent_early(server, ann):
    """Requests that arrive before the last one is answered, and requests in pieces. Each gets its own answer, in order. None waits for
    the server's next look at whether it's stopping, which is every 500 ms."""
    s, rest, n = connect(server.port), b"", 0

    def in_time(what, pieces, count, first):
        """Sends the pieces and reads the answers. The machine can be slow once, so this looks at the best of three."""
        nonlocal rest
        best = 9.0
        for _ in range(3):
            started = time.monotonic()
            for piece in pieces:
                s.sendall(piece)
                if len(pieces) > 1:
                    time.sleep(0.001)
            got, rest = take_answers(s, rest, count)
            expect(got == list(range(first, first + count)) and rest == b"", f"{what} got {got} and then {rest[:100]!r}, not {count} from {first}")
            best = min(best, took_since(started))
            if best < 0.4:
                return
        raise Wrong(f"{what} took {best:.2f} s at best")

    for count in (1, 2, 3, 2, 1, 3, 20):
        in_time(f"{count} in one packet", [b"".join(ask_echo(ann, n + i) for i in range(count))], count, n)
        n += count
    both = ask_echo(ann, 0) + ask_echo(ann, 1)
    for at in range(1, len(both)):
        in_time(f"two requests, cut after {at} bytes", [both[:at], both[at:]], 2, 0)
    # Each packet has the end of one request and the start of the next.
    whole = [ask_echo(ann, i) for i in range(12)]
    for cut in (1, 60, 150, len(whole[0]) - 1):
        in_time(f"the end of one with {cut} bytes of the next", [whole[0][:cut], *(a[cut:] + b[:cut] for a, b in zip(whole, whole[1:])), whole[-1][cut:]], len(whole), 0)
    # The next one comes while the server is still busy with this one, so it waits in the socket and not in the server.
    for cut in (1, 60, len(whole[0])):
        s.sendall(post(ann, b'{"database":"shop","query":"wait 100"}'))
        time.sleep(0.03)
        s.sendall(whole[7][:cut])
        time.sleep(0.03)
        s.sendall(whole[7][cut:])
        buffer = b""
        while buffer.count(b'"complete":true') < 2:
            piece = s.recv(65536)
            expect(piece, "the server closed instead of answering what came early")
            buffer += piece
        rows = [json.loads(body)["rows"] for _, _, body in answers_in(buffer)]
        expect(rows == [[["yes"]], [[7]]], f"what came early got {rows}")
    s.close()


def early_and_stopping(server, ann):
    """What has arrived when the server begins to stop is treated the same, however it's waiting for the next request.

    A connection that has nothing to do gets an answer to a request that was there before the signal: a good one, or that the server is
    stopping. After an answer that's sent while it stops, the connection closes, and a request that came early isn't run."""
    waiting = [connect(server.port, 10) for _ in range(12)]
    busy = [connect(server.port, 10) for _ in range(12)]
    for i, s in enumerate(waiting + busy):
        s.sendall(ask_echo(ann, i))
        take_answers(s, b"", 1)
    for i, s in enumerate(busy):
        # Three in one packet, or the later ones on their own, or half of the next.
        next_one = [ask_echo(ann, 1) * 2, ask_echo(ann, 1), ask_echo(ann, 1)[:80]][i % 3]
        s.sendall(post(ann, b'{"database":"shop","query":"wait 700"}') + next_one)
    wait_until_held(server, "running", len(busy))
    for i, s in enumerate(waiting):
        s.sendall(ask_echo(ann, i) * (1 + i % 3))
    code, took = server.stop()
    for i, s in enumerate(waiting):
        got = [(status, code_of(body)) for status, _, body in answers_in(read_all(s)[0])]
        expect(got and all(g in ((200, "ok"), (503, "stopping")) for g in got), f"a connection that was waiting got {got}")
        s.close()
    for s in busy:
        got = [(status, json.loads(body).get("rows")) for status, _, body in answers_in(read_all(s)[0])]
        expect(got == [(200, [["yes"]])], f"a connection that was busy got {got}")
        s.close()
    expect(code == 0 and took < 5, f"exit {code} after {took:.1f} s")


def in_chunks(body, size):
    """A body in chunks of up to this many bytes."""
    return b"".join(b"%x\r\n%s\r\n" % (len(body[i:i + size]), body[i:i + size]) for i in range(0, len(body), size)) + b"0\r\n\r\n"


def biggest_body_in_chunks(server, ann):
    """With the least room for bodies that the server accepts, a body of exactly the limit still gets in, however
    it's cut up and whatever comes right after it."""
    for limits in ((MB, MB // 2), (MB // 2, MB)):
        settings = {"max_body_bytes": limits[0], "max_structure_body_bytes": limits[1]}
        refused = subprocess.run([server.program, "serve", server.folder / "users", "port=0", "max_bodies_bytes=1", *(f"{k}={v}" for k, v in settings.items())],
                                 capture_output=True, timeout=60, text=True)
        least = re.search(r"max_bodies_bytes is 1\. It has to be from (\d+) ", refused.stdout + refused.stderr)
        expect(least, f"it started with no room for bodies: {refused}")
        with Server(server.program, max_bodies_bytes=int(least[1]), **settings) as small:
            login = basic("ann", small.passwords["ann"]).encode()
            for path, limit in ((b"/query", limits[0]), (b"/structure", limits[1])):
                start, end = b'{"database":"shop","query":"who","parameters":{"a":"', b'"}}'
                body = start + b"x" * (limit - len(start) - len(end)) + end
                shapes = {
                    "one chunk": in_chunks(body, limit), "chunks of 4 KB": in_chunks(body, 4096),
                    "a last part in chunks of 1 byte": in_chunks(body[:-30_000], 65536)[:-5] + in_chunks(body[-30_000:], 1),
                    "long lines between the last chunks": in_chunks(body[:-100], 65536)[:-5] + b"".join(b"1;" + b"y" * 4000 + b"\r\n%c\r\n" % b for b in body[-100:]) + b"0\r\n\r\n",
                }
                for shape, sent in shapes.items():
                    s = connect(small.port)
                    s.sendall(post(login, sent, b"Transfer-Encoding: chunked", b"Connection: close", line=b"POST " + path + b" HTTP/1.1", length=False) + b" " * 200_000)
                    got = b""
                    # What came after the request can make the server close with a reset, once it has answered.
                    while b'"complete":true}' not in got and b'"error"' not in got and (piece := s.recv(65536)):
                        got += piece
                    s.close()
                    expect(got.startswith(b"HTTP/1.1 200 ") and b'"complete":true}' in got, f"{path.decode()}, {shape}: got {got[:600]!r}")


def says_when_it_closes(server, ann):
    """An answer says that the connection closes after it, if that's what the client asked for, and only then."""
    for text in ("who", "rows 200", "fail after 0"):
        for asked in (True, False):
            s = connect(server.port, 1)
            s.sendall(post(ann, query(text), *([b"Connection: close"] if asked else [])))
            got, end = read_all(s)
            s.close()
            ((_, headers, _),) = answers_in(got)
            expect(headers.get("connection") == ("close" if asked else None) and end == ("closed" if asked else "silent"), f"{text}, asked to close: {asked}. Got {headers}, {end}")
            expect(("transfer-encoding" in headers) == (text == "rows 200"), f"{text} has {headers}")


def memory_comes_back(server, ann):
    """However many connections stay open, the server keeps little of the memory that their big requests needed."""
    n, big = 40, "x" * (5 * MB)
    # A value can be up to 1 MiB long, unless it's text.
    json_text, hex_text = '"' + "x" * 900_000 + '"', "ab" * 900_000
    many_names = "{" + ",".join(f'"{i:x}":0' for i in range(100_000)) + "}"
    who = lambda **parameters: query("who", parameters=parameters)
    one_text, in_the_answer, many = who(a=big), query("echo", parameters={"a": big}), who(**{f"p{i}": "x" * 500 for i in range(9_900)})
    names, digits = (b'{"database":"shop","query":"who","parameters":{"a":{"%s":%s}}}' % x for x in ((b"json", many_names.encode()), (b"decimal", b"1" * 5 * MB)))
    write = lambda values: b'{"database":"shop","query":"add 1","write_id":"%s","parameters":%s}' % (new_id().encode(), values)
    texts, jsons, all_bytes = (("{" + ",".join(f'"p{i}":{x}' for i in range(times)) + "}").encode()
                               for x, times in ((f'"{big}"', 1), (f'{{"json":{json_text}}}', 7), (f'{{"bytes":"{hex_text}"}}', 3)))
    root = server.client(timeout=30)
    for i in range(150):
        root.manage("create_database", database=f"d{i}")
    every = [{"allow": what, "database": f"d{i}", "all_tables": True} for i in range(150) for what in ("read", "add", "change", "delete")]
    for i in range(60):
        root.manage("create_role", role=f"r{i}")
        root.manage("grant", role=f"r{i}", permissions=every)

    def short_questions(c):
        took = [c.value("crowd 26") for _ in range(3)]
        return 200 if took == ["26000000"] * 3 else 0, f"{took}"

    shapes = {
        "a long body": (200, lambda c: c.send(one_text)),
        "a long body in chunks": (200, lambda c: c.send(iter([one_text]))),
        "thousands of parameters": (200, lambda c: c.send(many)),
        "a long write": (200, lambda c: c.send(write(texts))),
        "a write with long JSON": (200, lambda c: c.send(write(jsons))),
        "a write with long bytes": (200, lambda c: c.send(write(all_bytes))),
        "JSON with 100,000 names": (200, lambda c: c.send(names)),
        "a number with millions of digits": (400, lambda c: c.send(digits)),
        "a long text in an answer": (200, lambda c: c.send(in_the_answer)),
        "a long answer of short values": (200, lambda c: c.send(query("rows 100000"))),
        "a long body to /manage": (400, lambda c: c.post("/manage", json.dumps({"action": "create_role", "role": "x" * 1_000_000}))),
        "a long list from /manage": (200, lambda c: c.post("/manage", '{"action":"list_roles"}')),
        "short questions that take 26 MB to answer": (200, short_questions),
    }
    clients = [server.client(timeout=30) for _ in range(n)]
    for c in clients:
        c.value("who")
    sockets = [c.http.sock for c in clients]
    still_open = lambda: None not in sockets and [c.http.sock for c in clients] == sockets
    before, most, after = server.memory_now(), 0, ""
    kept = lambda: (server.memory_now() - before) / MB
    for what, (wanted, ask) in shapes.items():
        # Several at once, so that what they need lies between each other's pieces.
        for status, got in side_by_side([lambda c=c: ask(c) for c in clients], 4):
            expect(status == wanted, f"{what} got {status} {got[:300]}")
        expect(still_open(), f"a connection was closed after {what}, and only open ones say how much they keep")
        # Nobody asks for anything now, and the last one's memory has to go back too.
        until = time.monotonic() + 10
        while kept() > MOST_KEPT_MB and time.monotonic() < until:
            time.sleep(0.05)
        if kept() > most:
            most, after = kept(), what
        expect(most <= MOST_KEPT_MB, f"after {what}, {n} connections kept {most:.0f} MB between them")
    # A client only finds out that its connection was closed when it asks for something.
    for c in clients:
        c.value("who")
    expect(still_open(), "a connection was closed at the end, and only open ones say how much they keep")
    for c in clients:
        c.close()
    print(f"      {n} connections kept {most:.0f} MB between them once it was under {MOST_KEPT_MB}, after {after}")


# There are 16 pools of memory, and each gives some back once 8 MB is free at its end, as heap.blood says. That's 128 MB, and some
# small pieces stay on top of it. Without those limits, the first 40 long bodies leave far more.
MOST_KEPT_MB = 150


def memory_is_used_again(server, ann):
    """A big request uses memory that an earlier one gave back. Asking the machine for fresh memory every time made big
    requests from many clients 24 times as slow. This counts the pages, which a busy machine hardly changes."""
    # Otherwise Linux may hand out 2 MB at once and count that as one page.
    with Server(server.program, before=[sys.executable, "-c", ONLY_SMALL_PAGES]) as small:
        used_again(small)


# 41 is PR_SET_THP_DISABLE. The program that's started next keeps it.
ONLY_SMALL_PAGES = '''
import ctypes, os, sys
if ctypes.CDLL(None).prctl(41, 1, 0, 0, 0): sys.exit("Linux won't do without big pages")
os.execv(sys.argv[1], sys.argv[1:])
'''


def used_again(server):
    c = server.client(timeout=30)
    body = query("who", parameters={"a": "x" * (2 * MB)})
    pages = lambda: int(open(f"/proc/{server.process.pid}/stat").read().rsplit(")", 1)[1].split()[7])
    def ask(n):
        for _ in range(n):
            status, got = c.send(body)
            expect(status == 200 and '"complete":true' in str(got), f"got {status} {got[:300]}")

    ask(10)
    before, n = pages(), 100
    ask(n)
    fresh = (pages() - before) / n
    c.close()
    print(f"      a request of 2 MB needed {fresh:.0f} fresh pages of memory")
    expect(fresh < 256, f"a request of 2 MB needed {fresh:.0f} fresh pages of memory, and it is only 512 pages long")


def new_id():
    """A UUIDv7 made now."""
    return str(uuid.UUID(int=int(time.time() * 1000) << 80 | 7 << 76 | random.getrandbits(12) << 64 | 2 << 62 | random.getrandbits(62)))


class Waiting:
    """A server that runs one request at a time, with one running and one waiting for its turn."""

    def __init__(self, server, first, second, **settings):
        self.server = Server(server.program, running=1, **{"turn_wait_ms": 20_000, **settings})
        self.texts, self.got, self.took = (first, second), {}, {}

    def ask(self, which):
        text, more = self.texts[which]
        c = self.server.client(timeout=40)
        c.http.connect()
        started = time.monotonic()
        try:
            c.ask(text, **more)
            self.got[which] = "yes"
        except Refused as e:
            self.got[which] = (e.status, e.code, e.settled, e.maybe_done)
        self.took[which] = took_since(started)
        c.close()

    def __enter__(self):
        self.server.__enter__()
        self.threads = [threading.Thread(target=self.ask, args=(i,)) for i in range(2)]
        self.threads[0].start()
        one = wait_until_held(self.server, "running")["bodies"]
        self.threads[1].start()
        # Its body has been read by now, so the only thing left to wait for is its turn.
        wait_until_held(self.server, "bodies", one + 1)
        return self

    def __exit__(self, *_):
        for t in self.threads:
            t.join(40)
        self.server.__exit__()


def waiting_ends(server, ann):
    """A request that's waiting for its turn never runs once the server is stopping, or its own time is up."""
    # `late` never looks at anything, so only the server can keep it from running.
    # Stopping: the one that runs still gets its time to finish.
    with Waiting(server, ("wait 3000", {}), ("late 0 1", {})) as w:
        w.server.process.send_signal(signal.SIGTERM)
        w.threads[1].join(10)
        expect(w.got.get(1) == (503, "stopping", False, False) and 0 not in w.got, f"after the first signal: {w.got}")
        code, _ = w.server.stop()
        w.threads[0].join(10)
        expect(w.got[0] == (503, "stopping", False, False) and code == 0 and w.server.ran == 1, f"after the second signal: {w.got}, and {w.server.ran} ran")
    with Waiting(server, ("wait 2000", {}), ("late 0 1", {})) as w:
        code, _ = w.server.stop()
        w.threads[0].join(10)
        expect(w.got == {0: "yes", 1: (503, "stopping", False, False)} and code == 0 and w.server.ran == 1, f"after one signal: {w.got}, and {w.server.ran} ran")
    # Two signals at nearly the same moment. The turn comes free just after, while the other one still waits for it.
    for _ in range(3):
        with Waiting(server, ("wait 20000", {}), ("late 0 1", {})) as w:
            w.server.process.send_signal(signal.SIGTERM)
            code, _ = w.server.stop(signal.SIGINT)
            for t in w.threads:
                t.join(10)
            expect(w.got == {i: (503, "stopping", False, False) for i in range(2)} and code == 0 and w.server.ran == 1, f"after two signals: {w.got}, and {w.server.ran} ran")
    # Out of its own time.
    with Waiting(server, ("wait 2500", {}), ("late 0 1", {"time_limit_ms": 300})) as w:
        w.threads[1].join(10)
        expect(w.got.get(1) == (422, "out_of_time", False, False) and 0 not in w.got, f"out of time: {w.got} after {w.took} s")
        w.threads[0].join(10)
        # This one is the second to run.
        expect(w.got[0] == "yes" and w.server.client().value("runs") == 2 and not w.server.held()["running"], f"after that: {w.got}")
    # The server's limit on waiting is still the shorter one here.
    with Waiting(server, ("wait 2500", {}), ("late 0 1", {}), turn_wait_ms=300) as w:
        w.threads[1].join(10)
        expect(w.got.get(1) == (503, "too_busy", False, False), f"waited too long: {w.got}")


def wait_for_log(server, text, seconds=5):
    soon(f"the log didn't have {text}", lambda: text in server.log(), seconds)


def failing_part_way(server, ann):
    """A plain HTTP library has to notice an answer that failed after it began."""
    for rows in (5_000, 20_000, 60_000):
        c = server.client()
        try:
            c.ask(f"fail after {rows}")
        except Incomplete as e:
            tail = bytes(e.args[0])[-300:]
            expect(b'"error":{"code":"made_to_fail"' in tail and b'"complete"' not in tail, f"it ended {tail!r}")
        else:
            raise Wrong("an answer that failed part way looked whole")


def random_bytes(server, ann):
    """Good requests with a few bytes changed, dropped or doubled."""
    rng = random.Random(7)
    good = [post(ann), post(ann, b"%x\r\n%s\r\n0\r\n\r\n" % (len(GOOD_BODY), GOOD_BODY), b"Transfer-Encoding: chunked", length=False),
            post(ann, b'{"database":"shop","query":"echo","parameters":{"a":12.50,"b":{"date":"2026-12-31"},"c":{"json":[1,{"x":null}]}}}')]
    began = time.monotonic()
    n = 0
    # For 8 seconds, and for longer if the machine is so busy that there haven't been enough by then.
    while n < 4000 and (time.monotonic() - began < 8 or n <= 300):
        expect(time.monotonic() - began < 60, f"only {n} requests in a minute")
        data = bytearray(rng.choice(good))
        for _ in range(rng.randint(1, 4)):
            at = rng.randrange(len(data))
            how = rng.randrange(4)
            if how == 0:
                data[at] = rng.randrange(256)
            elif how == 1:
                del data[at: at + rng.randint(1, 20)]
            elif how == 2:
                data[at:at] = data[at: at + rng.randint(1, 20)]
            else:
                data[at:at] = rng.choice([b"\r\n", b"\0", b":", b"{", b'"', b"-", b"99999999999999999999", b"\xff"])
        s = connect(server.port, 5)
        s.sendall(bytes(data))
        s.shutdown(socket.SHUT_WR)
        got, end = read_all(s)
        expect(end != "silent", f"no answer and no close for {bytes(data)!r}")
        s.close()
        n += 1


# --- Limits, each on a server where it's small ---------------------------------------------------------


def too_many_connections(server, ann):
    held = [server.client() for _ in range(20)]
    for c in held:
        c.value("who")
    for _ in range(10):
        s = connect(server.port)
        send(s, post(ann))
        got, end = read_all(s)
        expect(b" 503 " in got and b"too_many_connections" in got and b"Retry-After" in got, f"got {got!r}, {end}")
        s.close()
    # This refusal doesn't name the write, so it says nothing about it.
    try:
        server.client().ask("add 1", write_id=new_id())
        raise Wrong("a write got in")
    except Refused as e:
        expect((e.code, e.error["maybe_done"], e.settled, e.maybe_done) == ("too_many_connections", False, False, True), f"got {e}, with {e.settled} and {e.maybe_done}")
    s = connect(server.port)
    send(s, b"HEAD /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
    got, end = read_all(s)
    expect(b" 503 " in got and got.endswith(b"\r\n\r\n"), f"HEAD got {got!r}, {end}")
    s.close()
    # The server waits a tenth of a second for the first letter, and some clients send a line ending or two before it.
    rest = b" /health HTTP/1.1\r\nHost: localhost\r\n\r\n"
    for pieces in ([b"\r\n", b"HEAD" + rest], [b"\r\n", b"\r", b"\nHEAD" + rest], [b"HE", b"AD" + rest]):
        for _ in range(50):
            started = time.monotonic()
            s = connect(server.port)
            send(s, pieces[0])
            for piece in pieces[1:]:
                time.sleep(0.01)
                send(s, piece)
            quick = time.monotonic() - started < 0.08
            got, end = read_all(s)
            s.close()
            if quick:
                break
        in_time(quick, "this machine never sent a few bytes in 80 ms")
        expect(b" 503 " in got and got.endswith(b"\r\n\r\n"), f"HEAD in {len(pieces)} pieces got {got!r}, {end}")
    # Without a letter, nobody can know. The README says so.
    for nothing in (b"", b"\r\n"):
        s = connect(server.port)
        send(s, nothing)
        got, end = read_all(s)
        s.close()
        expect(b" 503 " in got and b"too_many_connections" in got and end == "closed", f"sending {nothing!r} got {got!r}, {end}")
    # One that leaves makes room for one more.
    held.pop().close()
    time.sleep(0.2)
    expect(server.client().value("who") == "ann", "there was no room after one left")
    for c in held:
        c.close()


def too_busy(server, ann):
    with_time = [threading.Thread(target=lambda: server.client().ask("wait 3000")) for _ in range(2)]
    for t in with_time:
        t.start()
    wait_until_held(server, "running", 2)
    try:
        server.client().ask("who")
        raise Wrong("a third request ran beside two")
    except Refused as e:
        expect(e.code == "too_busy" and e.status == 503, str(e))
    # Health doesn't need a turn.
    healthy(server)
    for t in with_time:
        t.join()
    expect(server.client().value("who") == "ann", "no turn came free")


def one_database_has_most(server, ann):
    """However many requests one database gets, there's a turn left for another one."""
    got = []

    def ask():
        try:
            server.client().ask("wait 3000")
            got.append("ok")
        except Refused as e:
            got.append(e.code)
    many = [threading.Thread(target=ask) for _ in range(8)]
    for t in many:
        t.start()
    wait_until_held(server, "running", 3)
    time.sleep(0.6)  # By now each of the others has waited as long as it may.
    expect(server.held()["running"] == 3, f"one database has {server.held()['running']} of 4 turns")
    expect(server.client().value("who", database="vault") == "ann", "another database got no turn")
    for t in many:
        t.join()
    expect(sorted(got) == ["ok"] * 3 + ["too_busy"] * 5, f"8 requests to one database got {got}")
    # Now that they've ended, any database can have three again.
    expect(side_by_side([lambda: server.client().value("who", database="vault")] * 3, 3) == ["ann"] * 3, "the turns didn't come back")


def too_many_bodies(server, ann):
    half = post(ann, b"", b"Content-Length: 900000", length=False)
    held = []
    for _ in range(2):
        s = connect(server.port)
        s.sendall(half + b" " * 1000)
        held.append(s)
    time.sleep(0.2)
    s = connect(server.port)
    s.sendall(half)
    got, _ = read_all(s)
    expect(b" 503 " in got and b"too_many_bodies" in got, f"got {got!r}")
    # A client that asks first hears about it before it's told to go on.
    s = connect(server.port)
    s.sendall(post(ann, b"", b"Content-Length: 900000", b"Expect: 100-continue", length=False))
    got, _ = read_all(s)
    expect([a[0] for a in answers_in(got)] == [503] and b"too_many_bodies" in got, f"after asking first, got {got!r}")
    for h in held:
        h.close()
    time.sleep(0.3)
    expect(server.client().value("who", {"a": "x" * 900_000}) == "ann", "the room wasn't given back")


def v7():
    now = int(time.time() * 1000)
    return f"{now >> 16:08x}-{now & 0xffff:04x}-7{random.randrange(1 << 12):03x}-8{random.randrange(1 << 12):03x}-{random.randrange(1 << 48):012x}"


def query(text, **more):
    return json.dumps({"database": "shop", "query": text, **more}).encode()


def more_memory_than_there_is(server, ann):
    """12 requests that each set aside 32 MB, where 128 MB is all there is. Four run at a time, some never get
    a place, small ones carry on beside them, and the server never uses more than it said it would.

    That's over in 1.4 seconds, so it starts again until enough small ones have run beside big ones."""
    before, began = server.memory(), time.monotonic()
    slowest = small = rounds = worked = 0
    while small <= 20:
        expect(time.monotonic() - began < 60, f"only {small} small ones ran beside big ones in a minute, and {rounds} rounds of those")
        results = []

        def big():
            try:
                results.append(server.client(timeout=30).value("read 700 " + "x" * 16_000))
            except Refused as e:
                results.append((e.status, e.code))

        threads = [threading.Thread(target=big) for _ in range(12)]
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            started = time.monotonic()
            still_right(server)
            slowest = max(slowest, took_since(started))
            small += 1
            time.sleep(0.005)
        for t in threads:
            t.join()
        here = sum(isinstance(r, str) for r in results)
        expect(len(results) == 12 and all(r in (f"query {32 * MB}", (503, "memory_busy")) for r in results), f"got {results}")
        expect(here < 12, "all 12 found a place, so none had to wait too long")
        expect(here >= 4, f"only {here} big ones worked")
        worked, rounds = worked + here, rounds + 1
    in_time(slowest < 0.5, f"the slowest small one took {slowest:.2f} s")
    grew = server.memory() - before
    # Its 16 pools of memory may keep 8 MB each of what was freed, beside what's in use. All 12 at once would take 384 MB.
    expect(grew < (128 + 128 + 26) * MB, f"it used {grew / MB:.0f} MB more, where 128 MB was set aside and 128 MB may be kept")
    print(f"      {worked} of {12 * rounds} big ones ran beside {small} small ones (slowest {slowest * 1000:.0f} ms), in {grew / MB:.0f} MB")


def wait_until_held(server, what, least=1):
    """What the server holds, once it holds this much of one thing. A fixed wait is too short on a busy machine."""
    return soon(f"nothing was held for {what}", lambda: held if (held := server.held())[what] >= least else None, 5)


def two_structures_at_once(server, ann):
    """One structure at a time, with its own limits, and queries carry on beside it."""
    c = server.client(timeout=30)
    got = []

    def structure():
        status, body = c.post("/structure", query("read 3000 " + "x" * 5_000))
        got.append((status, json.loads(body).get("rows")))

    t = threading.Thread(target=structure)
    t.start()
    held = wait_until_held(server, "reading")
    expect(held["structures"] == 1 and held["reading"] == 16 * MB, f"while a structure was read, {held}")
    status, body = server.client().post("/structure", query("who"))
    expect(status == 503 and code_of(body) == "structure_busy", f"a second structure got {status} {body[:200]}")
    still_right(server)
    t.join()
    expect(got == [(200, [["structure 16777216"]])], f"got {got}")
    status, body = server.client().post("/structure", query("who"))
    expect(status == 200, f"a structure after that got {status} {body[:200]}")
    # The two paths have limits of their own.
    long = query("who", parameters={"a": "x" * (MB + MB // 2)})
    expect(server.client().send(long)[0] == 413, "a query was let past its own limit")
    expect(server.client().post("/structure", long)[0] == 200, "a structure had a query's limit")


def bodies_cost_what_is_counted(server, ann):
    """What bodies really take has to stay within what's counted for them, whatever is in them."""
    shapes = {
        "one long text": {"a": "x" * (15 * MB // 2)},
        "10,000 small numbers": {str(i): 1 for i in range(10_000)},
        "small lists of JSON": {"a": {"json": [[1]] * 200_000}},
        # With an ID, a fingerprint is worked out from all of it. Quotes and backslashes get longer in JSON.
        "one long text and an ID": {"a": "x" * (15 * MB // 2)},
        "text that gets longer and an ID": {"a": '"' * (15 * MB // 4)},
        "one long name and an ID": {"x" * (15 * MB // 2): 1},
        "10,000 small numbers and an ID": {str(i): 1 for i in range(10_000)},
    }
    for name, parameters in shapes.items():
        body = query("wait 700", parameters=parameters, **({"write_id": v7()} if name.endswith("ID") else {}))
        clients = [server.client(timeout=30) for _ in range(8)]
        for c in clients:
            c.value("who")
        before, got = server.memory_now(), []
        threads = [threading.Thread(target=lambda c=c: got.append(c.send(body))) for c in clients]
        for t in threads:
            t.start()
        most = counted = 0
        while any(t.is_alive() for t in threads):
            counted = max(counted, server.held()["bodies"])
            most = max(most, server.memory_now() - before)
            time.sleep(0.05)
        for t in threads:
            t.join()
        codes = [code_of(b) for _, b in got]
        expect(set(codes) <= {"ok", "too_many_bodies"} and codes.count("ok") >= 3, f"{name}: got {codes}")
        expect(most <= counted, f"{name}: used {most / MB:.1f} MB, and only {counted / MB:.1f} MB was counted")
        print(f"      {codes.count('ok')} of 8 bodies with {name} were let in, counted as {counted / MB:.0f} MB, and used {most / MB:.0f} MB")


def leaving_gives_memory_back(server, ann):
    """Every way out: a client that leaves, one that resets, time that runs out, and an error."""
    big = "x" * 16_000
    for text, limit in ((f"read 60000 {big}", 60_000), (f"read 60000 {big}", 200), (f"fail after 3 {big}", 5000), (f"nonsense {big}", 5000)):
        for path in (b"/query", b"/structure"):
            s = connect(server.port)
            s.sendall(post(ann, query(text, time_limit_ms=limit), line=b"POST " + path + b" HTTP/1.1"))
            if limit == 60_000:
                wait_until_held(server, "reading")
                (reset if path == b"/query" else socket.socket.close)(s)
            else:
                expect(b'"error"' in s.recv(65536), "no error")
                s.close()
            all_room_is_free(server)


def idle_ends(server, ann):
    s = connect(server.port)
    started = time.monotonic()
    got, end = read_all(s)
    took = time.monotonic() - started
    expect(got == b"" and end == "closed" and took > 2, f"got {got!r}, {end} after {took:.1f} s")
    in_time(took < 4.5, f"it closed after {took:.1f} s")


def idle_after_an_answer(server, ann):
    """After an answer the limit is the same, and a client that goes while it's idle doesn't keep its place."""
    s = connect(server.port)
    s.sendall(ask_echo(ann, 5))
    take_answers(s, b"", 1)
    started = time.monotonic()
    got, end = read_all(s)
    took = time.monotonic() - started
    expect(got == b"" and end == "closed" and 2 < took < 4.5, f"got {got!r}, {end} after {took:.1f} s")
    # The limit starts again with each answer.
    s, started = connect(server.port), time.monotonic()
    for n in range(4):
        s.sendall(ask_echo(ann, n))
        take_answers(s, b"", 1)
        time.sleep(1.2)
    expect(time.monotonic() - started > 4, "that was too quick to show anything")
    s.close()
    for leave in (lambda s: s.close(), reset, lambda s: s.shutdown(socket.SHUT_WR)):
        gone = [connect(server.port) for _ in range(10)]
        for s in gone:
            s.sendall(ask_echo(ann, 1))
            take_answers(s, b"", 1)
        started = time.monotonic()
        for s in gone:
            leave(s)
        while server.held()["connections"]:
            # Far less than the 2.5 seconds that they may sit there.
            expect(took_since(started) < 1.5, f"{server.held()['connections']} connections are still there after their clients left")
            time.sleep(0.01)
        for s in gone:
            s.close()


def strangers_leave(server, ann):
    """Until a request has a right name and password, a connection lasts 2 seconds here, whatever it does. After that it can be quiet for 6."""
    health, wrong = b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n", basic("ann", "wrong").encode()
    good, slow = post(ann), b"GET /health HTTP/1.1\r\nHost: localhost\r\nX-Slow: " + b"x" * 200
    # What each sends, how long it waits after each piece, and whether it has logged in by the end.
    shapes = {
        "nothing": ([], 0, False), "one /health": ([health], 0, False), "a /health every half second": ([health] * 30, 0.5, False),
        "half a head": ([slow[:30]], 0, False), "a head at 20 bytes a second": ([slow[i:i + 1] for i in range(len(slow))], 0.05, False),
        "half a head after a second": ([b"", slow[:30]], 1, False), "a wrong password": ([post(wrong)], 0, False),
        "a good request": ([good], 0, True), "a good request after /health": ([health, good], 0.1, True), "/health after a good request": ([good, health], 0.1, True),
        "a right password and a bad request": ([post(ann, b"{}")], 0, True),
        "a good request after a second, and /health every second": ([b"", good] + [health] * 5, 1, True),
    }

    def one(what):
        pieces, pause, known = shapes[what]
        opened = time.monotonic()
        s = connect(server.port, 60)
        got = []
        reading = threading.Thread(target=lambda: got.extend([*read_all(s), time.monotonic()]))
        reading.start()
        for piece in pieces:
            with contextlib.suppress(OSError):
                s.sendall(piece)
            last = time.monotonic()
            if reading.is_alive():
                time.sleep(pause)
        reading.join()
        s.close()
        answer, end, closed = got
        if known:
            quiet = closed - last
            expect(end == "closed" and quiet > 5, f"after {what}, the connection was {end} after {quiet:.1f} quiet seconds, with {answer[-100:]!r}")
            in_time(quiet < 9, f"after {what}, the connection was open for {quiet:.1f} quiet seconds")
        else:
            stayed = closed - opened
            expect(stayed > 1.9 or what == "a wrong password", f"after {what}, the connection was {end} after only {stayed:.1f} s, with {answer[-100:]!r}")
            in_time(stayed < 4.5, f"after {what}, the connection was open for {stayed:.1f} s")
            # The message names the limit that ran out. The one for headers alone is 60 seconds here.
            expect("head" not in what or b"head_too_slow" in answer and b"right name and password have to arrive within 2000 ms" in answer, f"after {what}, it got {answer!r}")

    side_by_side([lambda w=w: one(w) for w in shapes], len(shapes))


def healthy(server):
    started = time.monotonic()
    s = connect(server.port, 5)
    s.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
    got, _ = read_all(s)
    s.close()
    expect(b'{"status":"up"}' in got, f"health said {got!r}")
    return took_since(started)


def head_has_no_body(server, ann):
    """An answer to HEAD never has a body, and that goes for refusals too. Its headers are the ones that a GET would get."""

    def ask(request):
        s = connect(server.port)
        send(s, request)
        got, end = read_all(s)
        s.close()
        head, blank, body = got.partition(b"\r\n\r\n")
        expect(blank and end == "closed", f"{request[:60]!r} got {got[:300]!r}, {end}")
        return re.sub(rb"\r\nDate: [^\r]*", b"", head), body

    host = b"Host: localhost\r\n"
    for what, code, rest in (
        ("one that worked", b"up", b" /health HTTP/1.1\r\n" + host + b"Connection: close\r\n\r\n"),
        ("a path that takes POST", b"", b" /query HTTP/1.1\r\n" + host + b"\r\n"),
        ("a path that isn't there", b"", b" /nothing HTTP/1.1\r\n" + host + b"\r\n"),
        ("another host", b"", b" /health HTTP/1.1\r\nHost: example.com\r\n\r\n"),
        ("an old version", b"http_version", b" /health HTTP/1.0\r\n\r\n"),
        ("a bad header", b"bad_http", b" /health HTTP/1.1\r\nno colon\r\n\r\n"),
        ("a bad name for the request", b"", b" /health HTTP/1.1\r\n" + host + b"Hemolith-Request: a b\r\n\r\n"),
        ("a head that's too big", b"head_too_big", b" /health HTTP/1.1\r\n" + host + b"A: " + b"x" * 20_000 + b"\r\n\r\n"),
        ("a head that never ends", b"head_too_slow", b" /health HTTP/1.1\r\n" + host),
    ):
        head, body = ask(b"HEAD" + rest)
        usual, usual_body = ask(b"GET" + rest)
        expect(code in usual_body and b"\r\nContent-Length: %d" % len(usual_body) in usual, f"{what}: GET got {usual!r} {usual_body!r}")
        expect(body == b"", f"{what}: HEAD got a body: {body!r}")
        expect(head == usual, f"{what}: HEAD got {head!r}, and GET got {usual!r}")
    head, body = ask(b"HE")
    expect(b" 408 " in head and body == b"", f"half a method got {head!r} {body!r}")
    # What comes after it on the same connection isn't taken for its body.
    s = connect(server.port)
    send(s, b"HEAD /health HTTP/1.1\r\n" + host + b"\r\nGET /health HTTP/1.1\r\n" + host + b"Connection: close\r\n\r\n")
    got, _ = read_all(s)
    s.close()
    first, _, rest = got.partition(b"\r\n\r\n")
    expect(first.startswith(b"HTTP/1.1 200 ") and rest.startswith(b"HTTP/1.1 200 ") and rest.endswith(b'{"status":"up"}'), f"HEAD and then GET got {got!r}")


def accepting_cannot_start(server, ann):
    """If the server can't even begin to accept connections, whoever started it has to see it fail."""
    for _ in range(8):
        said = server.folder / "cannot-accept"
        with open(said, "wb") as log:
            starting = subprocess.Popen([server.program, "serve", server.folder / "users", "port=0", "connections=500"], stdout=log, stderr=log)
        try:
            # It has opened and closed all the files it could need once its threads start, and it only watches for connections once they
            # all have. A limit that comes between the two leaves it no file for that.
            while starting.poll() is None and len(os.listdir(f"/proc/{starting.pid}/task")) < 50:
                pass
            expect(starting.poll() is None, f"it ended before its threads started: {said.read_text(errors='replace')!r}")
            resource.prlimit(starting.pid, resource.RLIMIT_NOFILE, (3, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
            code = starting.wait(5)
        except subprocess.TimeoutExpired:
            continue  # It was accepting already.
        finally:
            starting.kill()
            starting.wait()
        # The stand-in has nowhere to write its notes either, and ends with 1 for that too. What `serve` failed with comes first.
        text = said.read_text(errors="replace")
        expect(code == 1 and text.splitlines()[-2:] == ["Stopping", "Can't accept connections: Too many open files"], f"it ended with {code}, and said {text!r}")
        # Whoever starts a server waits for this, and takes it that the server is up.
        expect("Listening on" not in text, f"it said that it was listening, and then it couldn't accept anyone: {text!r}")
        return
    raise Wrong("the limit on files came too late 8 times in a row")


def few_files(server, ann):
    """A server that isn't allowed enough open files says so and doesn't start. One that runs out later,
    because the database has too many open, keeps accepting once some are free."""
    try:
        with Server(server.program, before=["prlimit", "--nofile=64"]):
            expect(False, "it started with room for 64 open files")
    except SystemExit as e:
        expect("200 connections need 858 open files" in str(e), f"it said {e}")
    subprocess.run(["prlimit", "--nofile=64", "--pid", str(server.process.pid)], check=True)
    held = []
    try:
        for _ in range(120):
            held.append(connect(server.port, 2))
    except OSError:
        pass
    time.sleep(0.5)
    expect(server.alive(), "it stopped")
    for s in held:
        s.close()

    def is_back():
        try:
            healthy(server)
            return True
        except (OSError, Wrong):
            return False

    soon("it didn't come back", is_back, 5)


def files_for_every_connection(server, ann):
    """Every connection takes a file, and so does everything that watches it. Either there's room for all of them, or the
    server says so and doesn't start. These connections never log in, and most of them never send anything."""
    most, limit = 300, 870
    try:
        small = Server(server.program, before=["prlimit", f"--nofile={limit}"], connections=most).__enter__()
    except SystemExit as e:
        expect("open files" in str(e), f"it said {e}")
        return
    try:
        held = [connect(small.port) for _ in range(most)]
        time.sleep(1)
        used = len(os.listdir(f"/proc/{small.process.pid}/fd"))
        for s in held:
            send(s, b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        up, until = 0, time.monotonic() + 8
        for s in held:
            s.settimeout(max(0.01, until - time.monotonic()))
            try:
                up += s.recv(4096).startswith(b"HTTP/1.1 200 ")
            except OSError:
                pass
            s.close()
        expect(up == most, f"it started with room for {limit} open files and {most} connections, had {used} open, and {most - up} connections got no answer")
    finally:
        small.__exit__()


def table_stays_as_long(server, ann):
    """Linux makes its table of open files longer when it's full, and that can stop accepting for seconds. So start-up has to
    make it long enough for every connection."""
    with Server(server.program, connections=350) as full:
        room = full.longest_file_table()
        held = [connect(full.port) for _ in range(350)]
        time.sleep(1.5)
        after = full.longest_file_table()
        for s in held:
            s.close()
    expect(after == room, f"room for {room} open files became {after} with 350 connections that sent nothing")


def says_it_has_no_files(server, ann):
    """With no open files left, the log says why nobody can connect, but not once for each connection. It's
    also in there once they can again."""
    # The next file it opens gets the lowest number that's free.
    used = {int(n) for n in os.listdir(f"/proc/{server.process.pid}/fd")}
    free = next(n for n in range(1000) if n not in used)
    usual = Path(f"/proc/{server.process.pid}/limits").read_text().split("Max open files")[1].split()[:2]
    # First it can't accept a connection at all. Then it can, but it can't open what watches the connection.
    for what, limit in (("accept", free), ("watch", free + 1)):
        before = server.log().count("Taking connections")
        subprocess.run(["prlimit", f"--nofile={limit}:{usual[1]}", "--pid", str(server.process.pid)], check=True)
        for _ in range(20):
            s = connect(server.port, 0.05)
            try:
                s.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                expect(not s.recv(100), f"it answered with no file to {what} the connection with")
            except OSError:
                pass
            s.close()
        soon("it didn't say that it can't take connections", lambda: server.log().count("Taking connections") > before, 10)
        said = server.log().split("Taking connections")[before + 1:]
        expect(len(said) == 1 and said[0].startswith(" failed: Too many open files\n"), f"with no file to {what} a connection with, it said {said}")
        subprocess.run(["prlimit", f"--nofile={':'.join(usual)}", "--pid", str(server.process.pid)], check=True)
        until = time.monotonic() + 10
        while "Taking connections works again" not in server.log().split("Taking connections failed")[-1]:
            expect(time.monotonic() < until, f"it never said that it could {what} connections again")
            healthy(server)
            time.sleep(0.05)
        expect(server.log().count("Taking connections") == before + 2, "it said it more than once")


def files_are_closed(server, ann):
    """Its log goes into a pipe here. Whatever it opens for a request, a connection or a piece of the log is
    closed again, so it can run for years."""
    c = server.client()

    def one_line():
        # Waits for the line, so each is written on its own.
        before = server.log().count(" request=")
        c.value("who")
        until = time.monotonic() + 10
        while server.log().count(" request=") == before:
            expect(time.monotonic() < until, "the log stopped")
            time.sleep(0.002)

    def settled():
        # Nothing opens a file while it's idle, apart from upkeep for a moment.
        return min(server.open_files() for _ in range(20) if not time.sleep(0.01))

    def many():
        other = server.client()
        for _ in range(50):
            other.value("who")
        other.close()

    for _ in range(3):
        one_line()
    before = settled()
    for _ in range(40):
        one_line()
    after = settled()
    expect(after == before, f"{before} files were open, and {after} after 40 more pieces of the log")
    side_by_side([many] * 80, 8)
    one_line()
    soon(f"more files than the {before} from before were open after 80 connections and 4,000 requests", lambda: settled() == before, 5)


ANSWERS = {"max_answers_bytes": 64 * MB, "idle_time_ms": 60_000}
# This answer takes a buffer of 8 MB, and 7 MB of that is counted.
LONG = 8 * MB - 4096
# How many of those are held in the check of how much memory they take, and how many more are refused. The server keeps up to MOST_KEPT_MB
# of freed memory as well, and may need 1 MB for each connection. A second copy of each answer has to be more than that, or it could hide
# there: 36 times 8 MB is 288 MB, and the rest comes to 195 MB.
UNREAD, REFUSED = 36, 9


def ask_and_leave_unread(server, ann, text, path=b"/query", **more):
    s = connect(server.port, timeout=20, small_window=True)
    send(s, post(ann, query(text, **{"time_limit_ms": 600_000, **more}), line=b"POST " + path + b" HTTP/1.1"))
    return s


def read_now(s):
    """All of an answer that was left unread, or as much as comes before the connection closes. The bigger window makes it quick."""
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * MB)
    got, wanted = bytearray(), None
    try:
        while wanted is None or len(got) < wanted:
            piece = s.recv(MB)
            if not piece:
                break
            got += piece
            if wanted is None and (at := got.find(b"\r\n\r\n")) >= 0:
                length = re.search(rb"\r\nContent-Length: (\d+)", got[:at])
                wanted = at + 4 + int(length[1]) if length else float("inf")
    except ConnectionResetError:
        pass
    return bytes(got)


def fill_answers(server, ann):
    """Slow readers that take so much of the room for answers that another one like theirs has none."""
    held = [ask_and_leave_unread(server, ann, f"pad 0 {LONG}") for _ in range(12)]
    until = time.monotonic() + 15
    while (took := server.held()["answers"]) <= 57 * MB or server.held()["running"]:
        expect(time.monotonic() < until, f"12 long answers took {took} bytes of the room, and {server.held()['running']} requests are still running")
        time.sleep(0.02)
    return held


def answers_nobody_reads(server, ann):
    """Answers that wait for slow readers take memory too, so they have to stay within what the settings allow. An answer is only held
    once, a small one needs no room, and a write that's refused for want of room changed nothing."""
    c = server.client()
    small = [ask_and_leave_unread(server, ann, "pad 0 900000") for _ in range(20)]
    time.sleep(1)
    held = server.held()
    expect(held["answers"] == 0 and held["running"] == 0, f"20 small answers that nobody reads hold {held}")
    for s in small:
        s.close()
    total, before = int(c.value("total")), server.memory_now()
    waiting = [ask_and_leave_unread(server, ann, f"pad 1 {LONG}") for _ in range(UNREAD + REFUSED)]
    until = time.monotonic() + 30
    while server.held()["running"] or server.log().count("code=answers_busy") < REFUSED:
        expect(time.monotonic() < until, f"{len(waiting)} long answers with room for {UNREAD} hold {server.held()}, and {server.log().count('code=answers_busy')} were refused")
        time.sleep(0.05)
    took, counted = server.memory_now() - before, server.held()["answers"]
    expect(counted == UNREAD * 7 * MB, f"{UNREAD} answers that take 7 MB each past the first count as {counted}")
    most = (UNREAD * 8 + MOST_KEPT_MB + len(waiting)) * MB
    while took > most and time.monotonic() < until:
        # Freed memory goes back after a request.
        c.value("who")
        time.sleep(0.1)
        took = server.memory_now() - before
    expect(took <= most, f"{UNREAD} answers of 8 MB took {took / MB:.0f} MB, and {most / MB:.0f} MB is the most they can with what the server keeps")
    # Nobody waits for them.
    slowest = 0
    for i in range(40):
        started = time.monotonic()
        expect(c.value("who") == "ann" and c.ask("add 0")["complete"], "a small request got a wrong answer")
        slowest = max(slowest, took_since(started))
    in_time(slowest < 0.5, f"a small request took {slowest:.2f} s beside answers that nobody read")
    statuses = []
    for s in waiting:
        got = read_now(s)
        s.close()
        (status, headers, body), = answers_in(got)
        statuses.append(status)
        if status == 200:
            answer = json.loads(body)
            expect(answer["complete"] and answer["rows"] == [["x" * LONG]], f"a long answer came back wrong: {body[:80]!r} {body[-80:]!r}")
        else:
            error = json.loads(body)["error"]
            expect(status == 503 and error["code"] == "answers_busy" and not error["maybe_done"] and "retry-after" in headers, f"got {status} {headers} {error}")
    now = int(c.value("total"))
    expect(statuses.count(200) == UNREAD == now - total, f"{statuses.count(200)} writes worked, and {now - total} were saved")
    all_room_is_free(server)
    print(f"      {UNREAD} of {len(waiting)} answers of 8 MB were held in {took / MB:.0f} MB, and the slowest small request beside them took {slowest * 1000:.0f} ms")


def answers_give_room_back(server, ann):
    """Every way out: an answer that's read, a client that leaves or resets, time that runs out, and an error part way."""
    for how, text, more in (
        ("read", f"pad 0 {LONG}", {}), ("closed", f"pad 0 {LONG}", {}), ("reset", f"pad 0 {LONG}", {}), ("out of time once it's saved", f"pad 0 {LONG}", {"time_limit_ms": 1000}),
        ("out of time part way", "wide 40 7000000 1 0", {"time_limit_ms": 1000}), ("too many rows", "wide 5 7000000 1 0", {"row_limit": 3}),
        # The stand-in only gives this error once the whole answer has its room. The error is short, so that room is free again at once.
        ("an error after its ending", f"clash 1 {LONG}", {}),
    ):
        s = ask_and_leave_unread(server, ann, text, **more)
        if how != "an error after its ending":
            wait_until_held(server, "answers", 7 * MB)
        ending = {"read": b'"complete":true}', "too many rows": b'"too_many_rows"', "an error after its ending": b'"clash"'}.get(how)
        if ending:
            got = read_now(s)
            expect(ending in got[-400:], f"{how}: it ended with {got[-300:]!r}")
        elif how.startswith("out of time"):
            # What's left of a whole answer gets 5 seconds, even when its time is up.
            time.sleep(6 if "saved" in how else 1.5)
        elif how == "reset":
            reset(s)
        else:
            s.close()
        try:
            all_room_is_free(server)
        except Wrong as e:
            raise Wrong(f"{how}: {e}")
        s.close()


def no_room_for_answers(server, ann):
    """With no room left for answers, whatever is refused has changed nothing, whatever is saved gets its whole answer, and a request that
    isn't finished never passes for one that is."""
    c = server.client(timeout=30)
    # Each sent row gives its room back, so a long answer only needs as much as one of its pieces.
    part_way = {}
    for why, more in (("answers_busy", {}), ("too_many_rows", {"row_limit": 1})):
        s = connect(server.port, timeout=30)
        send(s, post(ann, query("wide 3 7000000 1 6000", time_limit_ms=60_000, **more)))
        got = b""
        while len(got) < 7_000_000:
            piece = s.recv(MB)
            expect(piece, f"it closed after {len(got)} bytes, which end with {got[-300:]!r}")
            got += piece
        part_way[why] = s, got
    time.sleep(0.5)
    held = server.held()
    expect(held["answers"] == 0 and held["running"] == 2, f"between two rows, they hold {held}")
    again = query("pad 1 1000000", write_id=v7())
    first = c.send(again)
    expect(first[0] == 200, f"a write with an ID got {first[0]}")
    waiting = fill_answers(server, ann)
    total = int(c.value("total"))
    # The next row has no room. Its answer has begun, so it can only be cut short. If something else is wrong with that row, that's the error,
    # and the row still doesn't go out. Nobody has read this yet, and both have ended all the same.
    for why, (s, got) in part_way.items():
        rest, end = read_all(s)
        got += rest
        s.close()
        expect(end == "closed" and not got.endswith(b"0\r\n\r\n"), f"an answer without room ended as if it were whole, {end}")
        body, _ = read_chunks(got.partition(b"\r\n\r\n")[2] + b"0\r\n\r\n")
        answer = json.loads(body)
        expect(answer["error"]["code"] == why and "complete" not in answer and len(answer["rows"]) == 1, f"{why}: it had {len(answer['rows'])} rows, and ended with {body[-300:]!r}")
    # One that hasn't sent anything gets an ordinary refusal.
    for text in (f"pad 1 {LONG}", "wide 1 7000000 1 0"):
        status, body = c.send(query(text))
        expect(status == 503 and code_of(body) == "answers_busy", f"{text} got {status} {body[:200]}")
    # A saved write gets its answer: a reply that's kept, a new one, and one that `send` never saw. That one keeps its turn.
    expect(c.send(again) == first, "a write that was sent again got something else")
    status, body = c.send(query("pad 1 1000000", write_id=v7()))
    expect(status == 200 and code_of(body) == "ok", f"a new write with an ID got {status} {body[:200]}")
    late = ask_and_leave_unread(server, ann, "late 1 200000")
    held = wait_until_held(server, "running")
    time.sleep(1)
    expect(server.held()["running"] == 1, f"an answer that found no room gave up its turn: {held}")
    got = read_now(late)
    late.close()
    (status, _, body), = answers_in(got)
    expect(status == 200 and len(json.loads(body)["rows"]) == 200_000, f"an answer from after the save got {status} {body[:200]}")
    expect(int(c.value("total")) == total + 1, "the total isn't what was answered")
    for w in waiting:
        w.close()
    all_room_is_free(server)
    expect(c.send(query(f"pad 1 {LONG}"))[0] == 200, "there was still no room after the slow readers left")
    # This can't ever fit, so it's no use trying again.
    status, body = c.send(query("wide 12 7000000 12 0"))
    expect(status == 422 and code_of(body) == "answer_too_big", f"an answer that can never fit got {status} {body[:200]}")


def lists_nobody_reads(server, ann):
    """The answers to lists and changes can be long too, so they're counted and can be refused. A change that's refused isn't made."""
    c = server.client(timeout=30)

    def manage(**what):
        status, body = c.post("/manage", json.dumps(what).encode())
        return status, code_of(body), len(body)

    # Each character takes 6 bytes in JSON.
    roles = [f"{i:08}" + "\x01" * 120 for i in range(100)]
    for r in roles:
        expect(manage(action="create_role", role=r)[0] == 200, "a role couldn't be made")
    for i in range(40):
        expect(manage(action="create_user", user=f"user {i}", roles=roles, password="x" * 20)[0] == 200, "a user couldn't be made")
    status, _, length = manage(action="list_users")
    expect(status == 200 and length > 2 * MB, f"the list got {status}, and has {length} bytes")
    s = connect(server.port, small_window=True)
    send(s, post(ann, b'{"action":"list_users"}', line=b"POST /manage HTTP/1.1"))
    held = wait_until_held(server, "answers", 2 * MB)
    expect(held["running"] == 0, f"a list that nobody reads holds {held}")
    s.close()
    all_room_is_free(server)
    # Whoever may change or delete may read too, so taking away only the reading names the other two for each of these.
    databases = [f"{i:08}" + "\x01" * 120 for i in range(700)]
    for d in databases:
        expect(manage(action="create_database", database=d)[0] == 200, "a database couldn't be made")
    every = lambda what: [{"allow": what, "database": d, "all_tables": True} for d in databases]
    for what in ("read", "change", "delete"):
        expect(manage(action="grant", role=roles[0], permissions=every(what))[0] == 200, f"{what} couldn't be granted")
    waiting = fill_answers(server, ann)
    got = manage(action="list_users")
    expect(got[:2] == (503, "answers_busy"), f"a long list without room got {got}")
    got = manage(action="revoke", role=roles[0], permissions=every("read"))
    expect(got[:2] == (503, "answers_busy"), f"a change with a long answer and no room for it got {got}")
    for w in waiting:
        w.close()
    all_room_is_free(server)

    def allowed():
        _, body = c.post("/manage", b'{"action":"list_roles"}')
        return next(len(r["permissions"]) for r in json.loads(body)["roles"] if r["name"] == roles[0])

    expect(allowed() == 3 * 700, f"a change that was refused left {allowed()} of 2,100 permissions")
    # Nor does one that can't be saved, once it had room for its answer.
    c.value("disk n")
    got = manage(action="revoke", role=roles[0], permissions=every("read"))
    expect(got[:2] == (503, "not_saved"), f"a change that couldn't be saved got {got}")
    all_room_is_free(server)
    expect(allowed() == 3 * 700, f"a change that wasn't saved left {allowed()} of 2,100 permissions")
    got = manage(action="revoke", role=roles[0], permissions=every("read"))
    expect(got[:2] == (200, "ok") and got[2] > MB, f"a change with a long answer got {got}")
    expect(allowed() == 2 * 700, f"a change that was saved left {allowed()} of 2,100 permissions")


def read_to(s, words):
    """Everything up to these words, or up to the end if they never come. One read can end anywhere."""
    got = b""
    while words not in got and (more := s.recv(1000)):
        got += more
    return got


def late_threads(server, ann):
    """A thread that was woken for a connection can't get a processor. Others are woken until one takes it, and
    nothing says that they were all asleep."""
    tasks = Path(f"/proc/{server.process.pid}/task")
    waits_in = lambda thread: (tasks / thread / "wchan").read_text()
    # A thread with a connection waits for that, and one without waits for a lock. The first thread waits for new ones.
    with_one = lambda: {t.name for t in tasks.iterdir() if t.name != str(server.process.pid) and "poll" in waits_in(t.name)}
    # Any will do, so that two of these at once don't share one.
    processor = random.choice(sorted(os.sched_getaffinity(0)))
    kept_waiting = set()

    def one_try():
        held = {}
        for _ in range(4):
            before = with_one()
            s = connect(server.port)
            s.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            expect(b'"up"' in read_to(s, b'"up"'), "no answer about health")
            (thread,) = soon("no thread has the connection", lambda: new if len(new := with_one() - before) == 1 else None, 5)
            held[thread] = s
        # Three of them get one very busy processor, where everything else goes first.
        for thread in list(held)[:3] if not kept_waiting else []:
            os.sched_setaffinity(int(thread), {processor})
            os.sched_setscheduler(int(thread), os.SCHED_IDLE, os.sched_param(0))
            kept_waiting.add(thread)
        # Linux wakes them in the order in which they began to wait, so the one that can run comes last.
        for thread in sorted(held, key=lambda t: t not in kept_waiting):
            held[thread].close()
            soon("a thread kept its connection", lambda: "futex" in waits_in(thread), 5)
        helped = server.held()["helped"]
        busy = [subprocess.Popen([sys.executable, "-c", "import signal\nsignal.alarm(20)\nwhile True: pass"]) for _ in range(8)]
        try:
            for p in busy:
                os.sched_setaffinity(p.pid, {processor})
            soon("nothing kept the processor busy", lambda: all(int(Path(f"/proc/{p.pid}/schedstat").read_text().split()[0]) > 5e7 for p in busy), 5)
            others = with_one()
            started = time.monotonic()
            s = connect(server.port)
            s.sendall(post(ann))
            got = read_to(s, b'"complete":true')
            took = took_since(started)
            took_it = soon("no thread has the connection", lambda: with_one() - others, 5)
            s.close()
        finally:
            for p in busy:
                p.kill()
                p.wait()
        counts = server.held()
        expect(b'"complete":true' in got and counts["unsure"] == 0, f"got {got[-100:]!r}, with {counts}")
        return took, counts["helped"] - helped, not took_it & kept_waiting

    # On a busy machine, one of the three can get the processor after all, or the server waits for one itself.
    tries = []
    for _ in range(5):
        tries.append(one_try())
        took, helped, by_the_last = tries[-1]
        # The first is woken for the connection itself, and the fourth can take it.
        if took < 0.5 and helped >= 3 and by_the_last:
            print(f"      with 3 of 4 threads kept waiting for a processor, an answer took {took * 1000:.0f} ms and {helped} more wake-ups, at try {len(tries)}")
            return
    in_time(False, f"seconds, more wake-ups, and whether the thread that could run took it: {tries}")


def every_thread_starts_first(server, ann):
    """Blood starts a thread once a processor is free. If busy queries came before the threads for other
    connections had started, those connections would wait until the queries end."""
    found = server.threads()
    expect(found >= 205, f"it said it was listening with {found} threads, and 200 connections need 205")


def busy_processors(server, ann):
    """On two processors, 32 busy queries mustn't stop others from being answered."""
    got = []

    def work():
        try:
            got.append(server.client(timeout=60).value("work 3000"))
        except (Refused, OSError) as e:
            got.append(repr(e))

    busy = [threading.Thread(target=work) for _ in range(32)]
    for t in busy:
        t.start()
    time.sleep(0.5)
    slowest = 0
    for _ in range(20):
        slowest = max(slowest, healthy(server))
    for t in busy:
        t.join()
    in_time(slowest < 1, f"health took {slowest:.2f} s")
    expect(len(got) == 32 and set(got) <= {"0", "1"}, f"got {set(got)}")
    print(f"      health took {slowest * 1000:.0f} ms at worst, beside 32 busy queries on 2 processors")


def places(server, ann):
    """Two requests never have the same place at once, over thousands of them, whatever they do."""
    c = server.client()
    expect({c.value("place 0") for _ in range(50)} == {"0"}, "a quiet server uses more than one place")

    def all_at_once(n):
        # They have to overlap, so on a slow machine it takes a few goes.
        for ms in (300, 1000, 3000):
            got = side_by_side([lambda: server.client().value(f"place {ms}")] * n, n)
            expect(set(got) <= {str(i) for i in range(n)}, f"{n} at once got the places {got}")
            if len(set(got)) == n:
                return
        raise Wrong(f"{n} at once got the places {got}")

    all_at_once(3)
    all_at_once(8)
    until, asked, wrong = time.monotonic() + 8, [], []

    def ask(seed):
        rng, n = random.Random(seed), 0
        mine = server.client()
        try:
            while time.monotonic() < until and n < 400:
                n += 1
                query, code = rng.choice([("place 0", "ok"), ("place 3", "ok"), ("who", "ok"), ("rows 2000", "ok"), ("fail after 3", "made_to_fail"), ("nonsense", "unknown_query"),
                                          ("wait 500", "out_of_time"), ("add 1", "ok"), ("open 0 late", "saved_without_answer"), ("leave", None), ("part way", None)])
                if code is None:
                    s = connect(server.port)
                    s.sendall(post(ann, b'{"database":"shop","query":"%s"}' % (b"wait 5000" if query == "leave" else b"fail after 20000")))
                    time.sleep(rng.random() / 100)
                    reset(s)
                    continue
                status, body = mine.send(json.dumps({"database": "shop", "query": query, "time_limit_ms": 10 if code == "out_of_time" else 5000}))
                if code_of(body) != code:
                    wrong.append((query, status, body[:200]))
        except Exception as e:
            wrong.append(repr(e))
        asked.append(n)

    threads = [threading.Thread(target=ask, args=(i,)) for i in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    expect(not wrong, f"{len(wrong)} went wrong: {wrong[:3]}")
    clashes, highest = server.client().value("places").split()
    expect(clashes == "0" and highest == "7", f"{clashes} of {sum(asked)} had a place that wasn't free, and the highest was {highest}")
    # None of them was lost.
    all_at_once(8)
    print(f"      {sum(asked)} requests never shared a place")


def upkeep(server, ann):
    """It's called by itself, and neither a slow one nor one that fails gets in the way of requests."""
    c = server.client()
    calls = lambda: int(c.value("upkeep"))
    before, started = calls(), time.monotonic()
    time.sleep(1)
    rate = (calls() - before) / (time.monotonic() - started)
    expect(0 < rate <= 10.5, f"it was called {rate:.1f} times a second")
    in_time(rate > 2, f"it was only called {rate:.1f} times a second")
    c.ask("upkeep 0 It's \nfull.")
    wait_for_log(server, "Upkeep failed: It's \\u{a}full.\n")
    before = calls()
    time.sleep(1)
    after = calls()
    expect(after > before, "it's not called again after it fails")
    in_time(after > before + 2, f"it was only called {after - before} times in a second after it failed")
    expect(server.log().count("Upkeep") == 1, "the same failure was logged twice")
    c.ask("upkeep 0")
    wait_for_log(server, "Upkeep works again\n")
    c.ask("upkeep 2000")
    time.sleep(0.3)
    before, started = calls(), time.monotonic()
    slowest = max(healthy(server) for _ in range(20))
    now = calls()
    expect(now <= before + 1 + (time.monotonic() - started) / 2, f"it was called {now - before} times while each call takes 2 seconds")
    in_time(slowest < 1, f"a request took {slowest:.2f} s beside a slow one")
    expect(server.log().count("Upkeep") == 2, "it said more about upkeep than it should")


def stop_after_upkeep(server, ann):
    """The last request ends while a slow upkeep runs. It's still called once more, which `stop` checks."""
    c, got = server.client(), []
    before = int(c.value("upkeep 3000"))
    # Once there's another call, it's one that takes 3 seconds, and the request ends long before it does.
    until = time.monotonic() + 10
    while int(c.value("upkeep")) == before:
        expect(time.monotonic() < until, "upkeep isn't called")
        time.sleep(0.01)
    t = threading.Thread(target=lambda: got.append(server.client().value("wait 1500")))
    t.start()
    wait_until_held(server, "running")
    code, _ = server.stop()
    t.join()
    expect(got == ["yes"] and code == 0, f"got {got}, exit {code}")


def start_with_log(program, folder, port, stderr):
    process = subprocess.Popen([program, "serve", str(folder / "users"), f"port={port}", "idle_time_ms=60000"], stdout=subprocess.DEVNULL, stderr=stderr)
    until = time.monotonic() + 15
    while time.monotonic() < until:
        try:
            connect(port, 1).close()
            return process
        except OSError:
            time.sleep(0.02)
    process.kill()
    raise Wrong("it didn't start")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def log_nobody_reads(server, ann):
    """The log's reader gets stuck, or closes, or has no room. Requests don't notice, and lines that can't go
    out are counted."""
    # Each line about this user is nearly 1 KB, so a few thousand are more than the log ever keeps.
    name = "\n" * 128
    made = subprocess.run([server.program, "setup", name, server.folder / "users"], capture_output=True, timeout=10, text=True)
    login = made.stdout.strip()
    count, at_once = 4000, 16

    def ask_all(port):
        def some(_):
            c = Client(port, name, login)
            for _ in range(count // at_once):
                started = time.monotonic()
                expect(c.value("add 0") == "0", "a wrong answer")
                worst.append(time.monotonic() - started)
            c.close()

        worst = []
        started = time.monotonic()
        side_by_side([lambda i=i: some(i) for i in range(at_once)], at_once)
        expect(len(worst) == count, f"only {len(worst)} were answered")
        return max(worst), time.monotonic() - started

    def stop(process, most):
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        code = process.wait(20)
        took = took_since(started)
        expect(code == 0, f"exit {code} after {took:.1f} s")
        in_time(took < most, f"it took {took:.1f} s to stop")

    # Stuck, and then it reads again.
    for reads_again in (True, False):
        port = free_port()
        read, write = os.pipe()
        process = start_with_log(server.program, server.folder, port, write)
        os.close(write)
        try:
            worst, took = ask_all(port)
            got = b""
            if reads_again:
                reader = threading.Thread(target=lambda: seen.append(read_pipe(read)))
                seen = []
                reader.start()
                time.sleep(0.5)
                ask_one = Client(port, name, login).value("add 0")
                expect(ask_one == "0", "it stopped answering")
            stop(process, 5)
            if reads_again:
                reader.join()
                got = seen[0]
                lines = got.decode().splitlines()
                asked = [int(re.search(r" request=(\d+) ", line)[1]) for line in lines if " request=" in line]
                left_out = sum(int(re.match(r"(\d+) lines were left out", line)[1]) for line in lines if "left out" in line)
                expect(len(asked) == len(set(asked)) and all(line.endswith('"') for line in lines if " request=" in line), "a line was cut, or came twice")
                expect(len(asked) + left_out == count + 1 and left_out > 0, f"{len(asked)} lines, and {left_out} left out, of {count + 1}")
                expect("Stopping" in lines and lines[-1] == "Stopped", "the last lines are missing")
                print(f"      with nobody reading the log, {count} requests took {took:.1f} s, the slowest {worst * 1000:.0f} ms, and {left_out} lines were left out")
        finally:
            process.kill()
            process.wait()
            os.close(read)
    # Closed from the start, and a disk with no room.
    for where in ("closed", "full"):
        port = free_port()
        read, write = os.pipe()
        if where == "full":
            os.close(write)
            write = os.open("/dev/full", os.O_WRONLY)
        os.close(read)
        process = start_with_log(server.program, server.folder, port, write)
        os.close(write)
        try:
            ask_all(port)
            expect(process.poll() is None, f"it died when its log was {where}")
            stop(process, 3)
        finally:
            process.kill()
            process.wait()


def read_pipe(read):
    got = b""
    while piece := os.read(read, 65536):
        got += piece
    return got


def log_has_everything(server, ann):
    """Every request has its line by the time the server has stopped, even the last ones."""
    side_by_side([lambda: [server.client().value("who") for _ in range(100)]] * 8, 8)
    before = len(re.findall(r" request=\d+ ", server.log()))
    code, _ = server.stop()
    after = [int(n) for n in re.findall(r"^\S+ request=(\d+) ", server.log(), re.M)]
    expect(code == 0 and sorted(after) == list(range(1, 801)), f"{len(after)} lines for 800 requests, and {before} of them before it stopped")
    expect(server.log().endswith("\nStopped\n") and server.log().splitlines().count("Stopped") == 1, f"'Stopped' has to be said once, as the last line: {server.log()[-200:]!r}")


def last_lines_wait_for_a_reader(server, ann):
    """Whoever reads the log falls behind, and only catches up after the server has said its last word. Everything still
    comes out."""
    server.reading.clear()
    # The pipe holds 64 KB, which is about 700 lines. After that the lines wait in the server.
    c = server.client()
    for _ in range(3000):
        c.value("who")
    c.close()
    # It gives up on the log a second after its last word, and gets there in about a tenth of one.
    threading.Timer(0.5, server.reading.set).start()
    code, _ = server.stop()
    numbers = [int(n) for n in re.findall(r"^\S+ request=(\d+) ", server.log(), re.M)]
    expect(code == 0 and numbers == list(range(1, 3001)), f"exit {code}, and {len(numbers)} lines for 3,000 requests")
    expect(server.log().endswith("\nStopping\nStopped\n"), f"the log ends with {server.log()[-100:]!r}")


def reader_misses_some(server, ann):
    """The reader only comes back once the server has given up on some lines, and just before its last one. Then the log says how many
    are missing, and still ends with a line that's only "Stopped", even if the one that it gave up on is cut in half."""
    # Each line about this user is nearly 1 KB. The pipe holds 64 KB, and the server up to 1 MB.
    name, asked = "\n" * 128, 600
    made = subprocess.run([server.program, "setup", name, server.folder / "users"], capture_output=True, timeout=10, text=True)
    normal = re.compile(r'\S+ request=\d+ .*"|(\d+) lines were left out .*|Listening on .*|Warning: .*|Stopping|Stopped')
    # The server gives up a second after its last request, and on the last line a second later. A busy machine can miss that moment.
    for wait in (1.5, 1.7, 1.3, 1.5, 1.6, 1.4):
        port = free_port()
        read, write = os.pipe()
        process = start_with_log(server.program, server.folder, port, write)
        os.close(write)
        try:
            c = Client(port, name, made.stdout.strip())
            for _ in range(asked):
                c.value("add 0")
            c.close()
            process.send_signal(signal.SIGTERM)
            time.sleep(wait)
            log = read_pipe(read).decode()
            code = process.wait(20)
        finally:
            process.kill()
            process.wait()
            os.close(read)
        lines = log.splitlines()
        expect("Stopped" not in lines[:-1], f"something comes after the last line: {log[-300:]!r}")
        if not log.endswith("Stopped\n"):
            continue  # It came too late for the last line too.
        cut = [line for line in lines if not normal.fullmatch(line)]
        expect(code == 0 and lines[-1] == "Stopped", f"exit {code}, and the last line is {lines[-1][-100:]!r}")
        expect(not cut or len(cut) == 1 and "left out" not in cut[0], f"something comes after half of another line: {[line[-150:] for line in cut]}")
        missing = sum(int(found[1]) for line in lines if (found := normal.fullmatch(line)) and found[1])
        whole = sum(" request=" in line for line in lines if line not in cut) + ("Stopping" in lines)
        # A line can be cut just before its line break. Then it's counted as missing and looks whole. It's only ever one.
        expect(whole + missing - (asked + 1) in ((0,) if cut else (0, 1)), f"{whole} lines, and {missing} left out, of {asked + 1}")
        if missing and cut:
            return
    raise Wrong("the reader never came back at the right moment")


# --- Stopping ----------------------------------------------------------------------------------------------


def stop_when_idle(server, ann):
    idle = [server.client() for _ in range(5)]
    for c in idle:
        c.value("who")
    code, took = server.stop()
    # An idle connection may wait 60 seconds here, so this is far less than waiting for one.
    expect(code == 0, f"exit {code} after {took:.1f} s")
    in_time(took < 5, f"it took {took:.1f} s to stop")


def stop_lets_a_request_finish(server, ann):
    got = []
    t = threading.Thread(target=lambda: got.append(server.client().value("wait 1500")))
    t.start()
    time.sleep(0.4)
    code, took = server.stop()
    t.join()
    expect(got == ["yes"] and code == 0, f"got {got}, exit {code} after {took:.1f} s")
    in_time(took < 3, f"it took {took:.1f} s to stop")


def stop_ends_a_long_request(server, ann, how=signal.SIGTERM):
    """It's told to stop after 2 seconds. Then it takes a while to end, and upkeep goes on until it has, which `stop`
    checks."""
    got = []

    def ask():
        try:
            got.append(server.client(timeout=30).value("outlast 20000"))
        except Refused as e:
            got.append((e.status, e.code))

    t = threading.Thread(target=ask)
    t.start()
    wait_until_held(server, "running")
    code, took = server.stop(how)
    t.join()
    # It gets 2 seconds to finish, and would have taken 20.
    expect(got == [(503, "stopping")] and code == 0 and took > 1.5, f"got {got}, exit {code} after {took:.1f} s")
    in_time(took < 15, f"it took {took:.1f} s to stop")


def stop_ends_deaf_work(server, ann):
    """Work that can't look for itself hears that the server is stopping, and ends. Without that, the server would have to end with 1. What's
    over in time gets its answer."""
    asked = []
    for ms in (20_000, 1_500, 20_000, 1_500, 20_000):
        s = connect(server.port, timeout=30)
        s.sendall(post(ann, query(f"deaf {ms}", time_limit_ms=60_000)))
        asked.append((ms, s))
    wait_until_held(server, "running", len(asked))
    code, took = server.stop()
    for ms, s in asked:
        got, _ = read_all(s)
        expect(got, f"work for {ms} ms got no answer at all")
        ((status, _, body),) = answers_in(got)
        answer = json.loads(body)
        right = answer.get("rows") == [["0"]] if ms < 2_000 else (status, answer.get("error", {}).get("code")) == (503, "stopping")
        expect(right, f"work for {ms} ms got {status} {body[:200]!r}")
        s.close()
    expect(code == 0 and took > 1.5, f"exit {code} after {took:.1f} s")
    in_time(took < 8, f"it took {took:.1f} s to stop")


def stop_twice(server, ann):
    t = threading.Thread(target=lambda: stop_quietly(server))
    t.start()
    time.sleep(0.4)
    server.process.send_signal(signal.SIGINT)
    time.sleep(0.2)
    code, took = server.stop(signal.SIGINT)
    t.join()
    # The first signal alone would have given it 10 seconds.
    expect(code == 0, f"exit {code}, {took:.1f} s after the second signal")
    in_time(took < 5, f"it took {took:.1f} s to stop after the second signal")


def stop_quietly(server):
    try:
        server.client(timeout=30).value("wait 20000")
    except Refused:
        pass


# --- Things that hang ----------------------------------------------------------------------------------------

# How long the server waits before it says so, and between the first two lines.
LAST_PIECE, LINGER, PAST, PAUSE = 5, 2, 10, 10


# There can be this after any line, because the machine may be busy.
LATE = r"(?: The looks for this should come every second, and were (\d+) s late in all\.)?"


class Hanging:
    """Has things hang in the server, and notes each line about that with when it came."""

    def __init__(self, server):
        self.server, self.lines, self.got, self.threads, self.planned = server, [], {}, [], 0
        self.started = time.monotonic()

    def now(self):
        return time.monotonic() - self.started

    def frozen(self, since):
        """For how much of the time since then this script was stopped, and so maybe the server too."""
        return FREEZES.between(self.started + since, time.monotonic())

    def ask(self, name, act):
        def run():
            try:
                self.got[name] = act()
            except Refused as e:
                self.got[name] = e.code

        self.threads.append(threading.Thread(target=run))
        self.threads[-1].start()

    def file(self, place, end):
        return self.server.folder / f"users.{place}.{end}"

    def wait_until(self, what, is_true):
        begun = self.now()
        while not is_true():
            expect(self.now() - begun - self.frozen(begun) < 15, what)
            time.sleep(0.01)

    def wait_for(self, place):
        """Gives back when it was seen to hang there. It began to before that."""
        self.wait_until(f"nothing hangs in {place}", self.file(place, "hangs").exists)
        return self.now()

    def let_go(self, *places):
        for place in places:
            self.file(place, "go").touch()

    def watch(self, until, lines=0):
        """Looks at the log until then, or a bit longer if the machine stood still or there aren't as many lines yet."""
        begun, self.planned = self.now(), until
        while (now := self.now() - self.frozen(begun)) < until or len(self.lines) < lines and now < until + 8:
            found = re.findall(r"^((?:Request \d+ |Upkeep has been ).*)$", self.server.log(), re.M)
            self.lines += [(self.now(), self.frozen(0), line) for line in found[len(self.lines):]]
            time.sleep(0.02)

    def check(self, *wanted):
        """Each is a line, and how long after something it had to come. That began between two times, just before it was
        asked for and when it was seen. A number in brackets is the least it can be, if there was nothing between those.

        A line is never early. It can be up to 5 seconds late, because a look can come almost 2 seconds after the last one
        without saying so, and there can be two of those. It can be later still by as long as the machine stood still, or as the
        line says that the looks were late."""
        left = list(self.lines)
        for (first, last), after, want in wanted:
            least = [int(n) for n in re.findall(r"\((\d+)\)", want)]
            pattern = re.sub(r"\\\(\d+\\\)", r"(\\d+)", re.escape(want))
            here = []
            for at, frozen, line in left:
                if found := re.fullmatch(pattern + LATE, line):
                    *numbers, late = (int(n or 0) for n in found.groups())
                    more = frozen + late
                    if first + after <= at <= last + after + 5 + more and all(n - (last - first) <= m <= n + 4 + more for n, m in zip(least, numbers)):
                        here.append((at, frozen, line))
            expect(here, f"no line like {want!r} {after} s after something between {first:.1f} and {last:.1f} s. These came: {self.lines}")
            left.remove(here[0])
        # One that came after the planned end can be the next reminder, if this script stood still and so looked for longer.
        left = [line for line in left if line[0] <= self.planned]
        expect(not left, f"these lines shouldn't be there: {left}")

    def finish(self):
        for t in self.threads:
            t.join(20)
        expect(not any(t.is_alive() for t in self.threads), f"something still hangs. These ended: {self.got}")


def read_slowly(server, ann, seconds):
    """Reads an answer that's never done, so the server has to cut it off. Gives back how much came in that time."""
    s = connect(server.port, 30, small_window=True)
    s.sendall(post(ann, b'{"database":"shop","query":"rows 100000000","time_limit_ms":19000}'))
    size, until = 0, time.monotonic() + seconds
    while time.monotonic() < until and (piece := s.recv(2048)):
        size += len(piece)
        time.sleep(0.05)
    s.close()
    return size


def requests_that_hang(server, ann):
    """A request hangs in each place where it could. Each gets a line with its number once it's far past its time, and
    another one 10 seconds later. Nothing that only takes long gets one."""
    h = Hanging(server)
    ask = lambda query, **more: server.client(timeout=60).value(query, **more)
    idle = server.client(timeout=60)
    idle.value("hang log_in allowed run save_users")
    # The limit on sending a request, then on running it. A change to users can wait for 2 seconds twice.
    limits = {"log_in": 1, "allowed": 1, "run": 2, "save_users": 2 * 2 + 1}
    began = {}
    for place, act in [("log_in", lambda: ask("who")), ("allowed", lambda: ask("who")), ("run", lambda: ask("who", time_limit_ms=2000)),
                       ("save_users", lambda: server.client(timeout=60).manage("create_role", role="made late"))]:
        before = h.now()
        h.ask(place, act)
        began[place] = (before, h.wait_for(place))
    h.ask("all of its time", lambda: ask("wait 60000", time_limit_ms=20_000))
    h.ask("a slow reader", lambda: read_slowly(server, ann, 28))
    h.watch(5)
    expect(server.held()["stuck"] == 0, "something counts as stuck already")
    h.watch(began["save_users"][1] + limits["save_users"] + LAST_PIECE + LINGER + PAST + PAUSE + 2.5, 8)
    names = {"log_in": ("/query", "Database.log_in"), "allowed": ("/query", "Database.allowed"), "run": ("/query", "Database.run"), "save_users": ("/manage", "Management.with_users")}
    wanted = []
    for number, (place, (path, name)) in enumerate(names.items(), 2):
        wait = limits[place] + LAST_PIECE + LINGER + PAST
        for more in (0, PAUSE):
            # Only a query's own limit is known, and nothing else is said to be past one. It gets there a moment after it began.
            time_is = f"is ({LAST_PIECE + LINGER + PAST + more}) s past its time limit" if place == "run" else f"has been going for ({wait + more}) s"
            wanted.append((began[place], wait + more, f"Request {number} to {path} {time_is}. It has been in {name} for ({wait + more - 1}) s."))
    h.check(*wanted)
    expect(server.held()["stuck"] == 4, f"got {server.held()}")
    still_right(server)
    healthy(server)
    h.let_go(*names)
    h.finish()
    size = h.got.pop("a slow reader")
    expect(h.got == {"log_in": "ann", "allowed": "ann", "run": "out_of_time", "save_users": {}, "all of its time": "out_of_time"}, f"got {h.got}")
    expect(idle.value("who") == "ann" and size > 100_000, f"the slow reader got {size} bytes")
    expect(server.held()["stuck"] == 0, f"got {server.held()}")
    # Each one's own line has the same number, and nothing about it comes after that.
    for number in range(2, 6):
        ends = server.log().index(f" request={number} status=")
        expect(f"Request {number} " not in server.log()[ends:], f"there's a line about request {number} after its own")


def users_lock_hangs(server, ann):
    """Someone holds the lock on the users for good. Two requests look at the users in ways that few do: one that asks for a database
    there isn't, and one that had to wait for its turn. Both lines say what they wait for."""
    h = Hanging(server)
    ask = lambda query, **more: server.client(timeout=60).value(query, **more)
    ask("hang users_lock")
    h.wait_until("the first connection never closed", lambda: server.held()["connections"] == 0)
    # This has the only turn, for long enough that the last one has to wait for it.
    h.ask("has the turn", lambda: ask("wait 3000", time_limit_ms=8000))
    h.wait_until("the turn wasn't taken", lambda: server.held()["running"] == 1)
    before = h.now()
    h.ask("no such database", lambda: ask("who", database="nowhere"))
    h.wait_until("the second one never came", lambda: server.held()["connections"] == 2)
    nowhere = (before, h.now())
    before = h.now()
    h.ask("waited", lambda: ask("who", time_limit_ms=8000))
    h.wait_until("the last one never got its turn", lambda: "has the turn" in h.got and server.held()["running"] == 1)
    waited = (before, h.now())
    h.watch(waited[1] + 8 + LAST_PIECE + LINGER + PAST + 2.5, 3)
    h.check((nowhere, 1 + LAST_PIECE + LINGER + PAST, "Request 3 to /query has been going for (18) s. It has been in Management.with_users for (17) s."),
            (nowhere, 1 + LAST_PIECE + LINGER + PAST + PAUSE, "Request 3 to /query has been going for (28) s. It has been in Management.with_users for (27) s."),
            (waited, 8 + LAST_PIECE + LINGER + PAST, "Request 4 to /query is (17) s past its time limit. It has been in Management.with_users for (24) s."))
    h.let_go("users_lock")
    h.finish()
    expect(h.got == {"has the turn": "yes", "no such database": "unknown_database", "waited": "out_of_time"}, f"got {h.got}")


def upkeep_hangs(server, ann):
    """Upkeep hangs, and so does a request that's far past its time at the same moment. Both get a line. Others take as
    long as they may, and the whole server is stopped for 3 seconds."""
    h = Hanging(server)
    ask = lambda query, **more: server.client(timeout=80).value(query, **more)
    before = h.now()
    ask("hang run upkeep")
    hung = (before, h.wait_for("upkeep"))
    before = h.now()
    h.ask("run", lambda: ask("who", time_limit_ms=43_000))
    began = (before, h.wait_for("run"))
    # This takes the last place, so the next one waits for its turn for longer than all of a request can take to arrive.
    h.ask("all of its time", lambda: ask("wait 90000", time_limit_ms=55_000))
    h.wait_until("the last place wasn't taken", lambda: server.held()["running"] == 2)
    h.ask("its turn", lambda: ask("who", time_limit_ms=60_000))
    h.ask("a slow sender", lambda: send_slowly(server, ann, 22))
    h.watch(30)
    server.process.send_signal(signal.SIGSTOP)
    time.sleep(3)
    server.process.send_signal(signal.SIGCONT)
    h.watch(began[1] + 62.5, 2)
    h.check((began, 43 + LAST_PIECE + LINGER + PAST, "Request 2 to /query is (17) s past its time limit. It has been in Database.run for (59) s."),
            (hung, 60, "Upkeep has been in Database.upkeep for (60) s."))
    late = [int(n) for n in re.findall(r"were (\d+) s late", server.log())]
    expect(len(late) == 2 and min(late) >= 2, f"it was stopped for 3 seconds, and the lines are {h.lines}")
    expect(server.held()["stuck"] == 1, f"got {server.held()}")
    h.let_go("run", "upkeep")
    h.finish()
    expect(h.got == {"run": "out_of_time", "all of its time": "out_of_time", "its turn": "too_busy", "a slow sender": 400}, f"got {h.got}")


def send_slowly(server, ann, seconds):
    """Sends a body at a few bytes a second, and gives back the status of its answer."""
    s = connect(server.port, 60)
    started = time.monotonic()
    s.sendall(post(ann, b"x" * 100)[:-100])
    for i in range(1, 101):
        time.sleep(max(0, started + seconds * i / 100 - time.monotonic()))
        s.sendall(b"x")
    return int(read_to(s, b"\r\n").split()[1])


def stop_while_things_hang(server, ann):
    """While the server waits for its last request, there's still a line about each thing that hangs. Upkeep hangs before its own call
    here, while it looks at the users. What happens when that wait is over is in hemolith/program/checks/hanging.py."""
    h = Hanging(server)
    before = h.now()
    server.client().value("hang run with_users")
    hung = (before, h.wait_for("with_users"))
    before = h.now()
    h.ask("run", lambda: server.client(timeout=60).value("who", time_limit_ms=1000))
    began = (before, h.wait_for("run"))
    # The server isn't told to give up on anything before this has ended.
    h.ask("all of its time", lambda: server.client(timeout=90).value("wait 90000", time_limit_ms=68_000))
    h.watch(1)
    server.process.send_signal(signal.SIGTERM)
    h.watch(began[1] + 20.5, 1)
    h.let_go("run")
    h.watch(hung[1] + 62.5, 2)
    h.check((began, 1 + LAST_PIECE + LINGER + PAST, "Request 2 to /query is (17) s past its time limit. It has been in Database.run for (17) s."),
            (hung, 60, "Upkeep has been in Management.with_users for (60) s."))
    h.let_go("with_users")
    h.finish()
    code, _ = server.stop()
    expect(code == 0 and server.log().endswith("\nStopped\n") and h.got == {"run": "out_of_time", "all of its time": "out_of_time"}, f"exit {code}, {h.got}, {server.log()[-300:]}")


# --- Running them ---------------------------------------------------------------------------------------------

# What, the attack, the settings it needs, and whether the server is stopped by it.
# 16 MB for each big request, and 64 MB between them.
MEMORY = {"reading_bytes_per_byte": 4096, "query_reading_bytes": 16 * MB, "max_reading_bytes": 64 * MB, "small_reading_bytes": MB}
HANGS = {"head_time_ms": 1000, "request_time_ms": 1000, "time_limit_ms": 1000, "turn_wait_ms": 2000, "idle_time_ms": 90_000}
SLOW_ATTACKS = [
    # These wait for a minute, so they're first.
    ("upkeep hangs", upkeep_hangs, {"running": 2, "request_time_ms": 25_000, "turn_wait_ms": 45_000, "idle_time_ms": 90_000}, 0),
    ("stopping while things hang", stop_while_things_hang, {**HANGS, "stop_time_ms": 90_000}, 1),
    ("requests that hang", requests_that_hang, HANGS, 0),
    ("a lock on the users that nobody gives back", users_lock_hangs, {**HANGS, "running": 1, "turn_wait_ms": 10_000}, 0),
    ("a head at one byte a time", slow_head, {}, 0),
    ("a body at one byte a time", slow_body, {}, 0),
    ("a body that never comes", body_never_comes, {}, 0),
    ("chunks that never end", chunks_never_end, {}, 0),
    ("a body with never a gap", never_a_gap, {"request_time_ms": 1000}, 0),
    ("a body that came before its time was up", here_before_its_time_was_up, {"request_time_ms": 1000, "idle_time_ms": 60_000}, 0),
    ("stopping while more of a body comes", stop_while_more_comes, {"request_time_ms": 60_000, "stop_time_ms": 60_000}, 1),
    ("stopping while half a request is there", stop_while_all_is_quiet, {"head_time_ms": 60_000, "request_time_ms": 60_000, "stop_time_ms": 60_000}, 1),
    ("a head that never ends", endless_head, {}, 0),
    ("a big body before a login", login_before_body, {}, 0),
    ("a refusal to someone still sending", refusal_reaches_a_sender, {}, 0),
    ("still sending when the server closes", still_sending, {}, 0),
    ("refused before the body has arrived", refused_before_the_end, {"max_body_bytes": 16 * MB, "max_bodies_bytes": 1024 * MB, "idle_time_ms": 60_000}, 0),
    ("asking before sending the body", expect_continue, {}, 0),
    ("600 connections, opened and dropped", dropped, {}, 0),
    ("half a request, then a reset", half_then_reset, {}, 0),
    # One database can have 8 of these 10.
    ("places are never shared", places, {"running": 10, "turn_wait_ms": 20_000, "idle_time_ms": 60_000}, 0),
    ("upkeep beside requests", upkeep, {"idle_time_ms": 60_000}, 0),
    ("upkeep once more at the end", stop_after_upkeep, {"idle_time_ms": 60_000}, 1),
    ("a log that nobody reads", log_nobody_reads, {}, 0),
    ("a log with every request", log_has_everything, {"idle_time_ms": 60_000}, 1),
    ("a log that's read too late", last_lines_wait_for_a_reader, {"piped": True}, 1),
    ("a log with a gap before its last line", reader_misses_some, {}, 0),
    ("named requests", named_requests, {"request_time_ms": 1000}, 0),
    ("a slow reader", slow_reader, {}, 0),
    ("saved after its time was up", saved_too_late, {}, 0),
    ("a reader that leaves", reader_leaves, {}, 0),
    ("a client that leaves deaf work", deaf_work_ends, {}, 0),
    ("a client that has gone holds nothing", gone_holds_nothing, {"running": 2, "turn_wait_ms": 300, "idle_time_ms": 60_000}, 0),
    ("a client that leaves before the save", leaves_before_the_save, {"idle_time_ms": 60_000}, 0),
    ("requests sent early", sent_early, {"idle_time_ms": 60_000}, 0),
    ("sent early while it stops", early_and_stopping, {"idle_time_ms": 60_000}, 1),
    ("the biggest body in chunks", biggest_body_in_chunks, {}, 0),
    ("says when it closes", says_when_it_closes, {"first_piece_bytes": 1024, "piece_bytes": 1024, "idle_time_ms": 60_000}, 0),
    ("waiting for a turn ends in time", waiting_ends, {}, 0),
    ("a failure part way", failing_part_way, {}, 0),
    ("random changes to good requests", random_bytes, {}, 0),
    ("an idle connection", idle_ends, {}, 0),
    ("idle after an answer", idle_after_an_answer, {}, 0),
    ("a connection that never logs in", strangers_leave, {"login_time_ms": 2000, "idle_time_ms": 6000, "head_time_ms": 60_000, "request_time_ms": 60_000}, 0),
    ("HEAD never has a body", head_has_no_body, {}, 0),
    ("too many connections", too_many_connections, {"connections": 20, "idle_time_ms": 60_000}, 0),
    ("too many requests", too_busy, {"running": 2, "turn_wait_ms": 300}, 0),
    ("too many requests to one database", one_database_has_most, {"running": 4, "turn_wait_ms": 300}, 0),
    ("too many bodies", too_many_bodies, {"max_body_bytes": MB, "max_structure_body_bytes": MB, "max_bodies_bytes": 10 * MB}, 0),
    ("more memory than there is", more_memory_than_there_is, {**MEMORY, "query_reading_bytes": 32 * MB, "max_reading_bytes": 128 * MB, "structure_reading_bytes": 16 * MB}, 0),
    ("two structures at once", two_structures_at_once, {**MEMORY, "structure_reading_bytes": 16 * MB, "max_body_bytes": MB, "turn_wait_ms": 200}, 0),
    ("bodies cost what is counted", bodies_cost_what_is_counted, {"max_structure_body_bytes": 8 * MB, "max_bodies_bytes": 80 * MB, "request_time_ms": 20_000}, 0),
    ("every way out gives memory back", leaving_gives_memory_back, {**MEMORY, "structure_reading_bytes": 16 * MB}, 0),
    ("memory comes back", memory_comes_back, {"idle_time_ms": 60_000, "request_time_ms": 20_000, "first_piece_bytes": 8 * MB}, 0),
    ("memory is used again", memory_is_used_again, {}, 0),
    ("answers that nobody reads", answers_nobody_reads, {**ANSWERS, "max_answers_bytes": UNREAD * 7 * MB + MB}, 0),
    ("answers give their room back", answers_give_room_back, ANSWERS, 0),
    ("no room for answers", no_room_for_answers, ANSWERS, 0),
    ("lists that nobody reads", lists_nobody_reads, {**ANSWERS, "max_answers_bytes": 64 * MB - MB // 2}, 0),
    ("too many open files", few_files, {}, 0),
    ("files for every connection", files_for_every_connection, {}, 0),
    ("accepting can't start", accepting_cannot_start, {}, 0),
    ("the table of open files stays as long", table_stays_as_long, {}, 0),
    ("no open files left", says_it_has_no_files, {}, 0),
    ("every file is closed again", files_are_closed, {"piped": True, "idle_time_ms": 60_000}, 0),
    ("threads that are late for a connection", late_threads, {"connections": 4, "idle_time_ms": 60_000}, 0),
    ("every thread starts first", every_thread_starts_first, {"before": ["taskset", "-c", "2,3"]}, 0),
    ("busy processors", busy_processors, {"before": ["taskset", "-c", "2,3"]}, 0),
    ("stopping while idle", stop_when_idle, {"idle_time_ms": 60_000}, 1),
    ("stopping lets a request finish", stop_lets_a_request_finish, {}, 1),
    ("stopping ends a long request", stop_ends_a_long_request, {"stop_time_ms": 2000}, 1),
    ("stopping ends deaf work", stop_ends_deaf_work, {"stop_time_ms": 4000}, 1),
    ("a second signal stops it now", stop_twice, {}, 1),
]


class Freezes:
    """When this script itself was stopped, because the machine gave its processors to something else.

    A server that hangs doesn't stop this script, so taking these off a time doesn't hide a hang."""

    def __init__(self):
        self.found = []
        threading.Thread(target=self.watch, daemon=True).start()

    def watch(self):
        before = time.monotonic()
        while True:
            time.sleep(0.01)
            now = time.monotonic()
            if now - before > 0.2:
                self.found.append((before, now))
            before = now

    def between(self, start, end):
        return sum(max(0, min(b, end) - max(a, start)) for a, b in list(self.found))


FREEZES = Freezes()


def took_since(started):
    """Seconds since then, without those when this script was stopped too."""
    now = time.monotonic()
    time.sleep(0.02)  # so that a freeze which has just ended is on the list
    return now - started - FREEZES.between(started, now)


def still_right(server, rng=random.Random()):
    """A normal request, on a connection of its own, answered correctly within a second."""
    n = rng.randrange(2**63)
    started = time.monotonic()
    got = server.client(timeout=20).value("echo", {"n": n})
    took = took_since(started)
    expect(int(got) == n, f"a normal request got {got} for {n}")
    in_time(took < 1, f"a normal request took {took:.2f} s")


def all_room_is_free(server):
    """Once an attack is over, nothing it took can still be held. It can take a moment for a query to notice
    that its client has gone. And no connection can have waited while every thread was asleep."""
    held = {}

    def is_free():
        held.update(server.held())
        expect(held["asleep"] == 0, f"a connection waited while every thread was asleep: {held}")
        return not any(held[k] for k in ("answers", "bodies", "structures", "reading", "running"))

    try:
        soon("something was still held afterwards", is_free, 3)
    except Wrong as e:
        raise type(e)(f"{e}: {held}") from None


def attempt(what, server, attack, ends=False):
    """Runs one attack and the check after it. Gives back what went wrong as `Late` or `Wrong`, or `None`."""
    started = time.monotonic()
    try:
        attack()
        if not ends:
            expect(server.alive(), "the server stopped")
            still_right(server)
            all_room_is_free(server)
    except Exception as e:
        why = str(e) if isinstance(e, Wrong) else "".join(traceback.format_exception(e)[-2:])
        print(f"PROBLEM  {what}: {why}")
        if not server.alive() and not ends:
            print(f"         the server is gone, exit {server.process.returncode}. The end of its log:\n{server.log()[-1500:]}")
        return Late if isinstance(e, Late) and (server.alive() or ends) else Wrong
    print(f"fine     {what} ({time.monotonic() - started:.2f} s)")
    return None


def run_one_shots(program, wanted):
    """Gives back the names of the ones that failed, each with whether it was only late."""
    failed = []
    with Server(program, **TIMES) as server:
        ann = basic("ann", server.passwords["ann"]).encode()
        for what, data, want in one_shot_attacks(ann):
            if wanted(what) and (how := attempt(what, server, lambda: one_shot(server, data, want))):
                failed.append((what, how is Late))
                if not server.alive():
                    break
    return failed


def run_slow(program, attack):
    what, act, settings, ends = attack
    with Server(program, **{**TIMES, **settings}) as server:
        ann = basic("ann", server.passwords["ann"]).encode()
        how = attempt(what, server, lambda: act(server, ann), ends)
        return [(what, how is Late)] if how else []


def attack_other(port):
    """Only the attacks that make sense for any server, and only whether it lives."""

    class Other:
        pass

    other = Other()
    other.port = port
    ann = basic("ann", "x" * 20).encode()

    def lives():
        s = connect(port, 2)
        s.sendall(post(ann, GOOD_BODY, b"Connection: close"))
        got, end = read_all(s)
        s.close()
        expect(got.startswith(b"HTTP/1.1 "), f"it no longer answers: {got[:100]!r}, {end}")

    lives()
    bad = 0
    for what, data, _ in one_shot_attacks(ann):
        s = connect(port, 0.5)
        send(s, data)
        got, end = read_all(s)
        s.close()
        try:
            lives()
            print(f"lives    {what}: {got.split(bytes([13]))[0][:60]!r}, {end}")
        except (OSError, Wrong) as e:
            bad += 1
            print(f"PROBLEM  {what}: {e}\n         {data[:300]!r}")
            break
    for what, act in [("dropped", dropped), ("half, then a reset", half_then_reset), ("a head that never ends", endless_head), ("random", random_other)]:
        try:
            act(other, ann)
            lives()
            print(f"lives    {what}")
        except (OSError, Wrong) as e:
            bad += 1
            print(f"PROBLEM  {what}: {e}")
    return bad


def random_other(server, ann):
    rng = random.Random(11)
    for _ in range(1500):
        data = bytearray(post(ann))
        for _ in range(rng.randint(1, 5)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        s = connect(server.port, 0.05)
        send(s, bytes(data))
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        read_all(s)
        s.close()


def one_line(args):
    """A thread whose client is cut off is often part of the attack, and what it got is checked anyway."""
    print(f"      a client in a thread stopped: {args.exc_type.__name__}: {args.exc_value}")


def main():
    threading.excepthook = one_line
    parser = argparse.ArgumentParser()
    parser.add_argument("--program")
    parser.add_argument("--only", default="")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--other", type=int)
    a = parser.parse_args()
    signal.alarm(170)
    if a.list:
        print("\n".join([w for w, _, _ in one_shot_attacks(b"")] + [x[0] for x in SLOW_ATTACKS]))
        return 0
    if a.other:
        return attack_other(a.other)
    slow = [x for x in SLOW_ATTACKS if a.only in x[0]]
    if not slow and not any(a.only in x[0] for x in one_shot_attacks(b"")):
        raise SystemExit("There's no such attack")
    program = a.program or build()
    jobs = [lambda: run_one_shots(program, lambda what: a.only in what)] + [lambda x=x: run_slow(program, x) for x in slow]
    started = time.monotonic()
    first = [found for names in side_by_side(jobs, 8) for found in names]
    # Many of these have to be on time, and a busy machine can stop the server for seconds. So one that was only late gets
    # another go, alone. A crash, a wrong answer or one that never came counts straight away, because a fault that
    # only shows beside others is still a fault.
    failed = [what for what, was_late in first if not was_late]
    late = [what for what, was_late in first if was_late]
    again = []
    for what in late:
        print(f"Late, so again, alone: {what}")
        here = [x for x in SLOW_ATTACKS if x[0] == what]
        again += [name for name, _ in (run_slow(program, here[0]) if here else run_one_shots(program, lambda name: name == what))]
    if len(late) > len(again):
        print(f"{len(late) - len(again)} of these were only late beside the others.")
    failed += again
    print(f"{len(failed)} problems. The machine stopped this script for {FREEZES.between(started, time.monotonic()):.1f} of {time.monotonic() - started:.0f} seconds.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
