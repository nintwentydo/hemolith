#!/usr/bin/env python3
"""Attacks a running server with everything a bad or broken client could send.

After every attack the same process has to answer a normal request, correctly and within a second. Each
attack also says what it should get back, and has its own time limit.

Usage: attack.py [--program STAND_IN] [--only WORDS] [--list]
       attack.py --other PORT    attack some other server that answers POST /query, and only check it lives

Without --program it builds the stand-in first.
"""

import argparse
import json
import os
import random
import re
import signal
import socket
import struct
import sys
import threading
import time
import traceback

from client import Client, Incomplete, Refused, Server, basic, build, side_by_side

MB = 1024 * 1024
# Short enough to reach in a check.
TIMES = {"head_time_ms": 1500, "request_time_ms": 2500, "idle_time_ms": 2500}

GOOD_BODY = b'{"database":"shop","query":"who"}'


class Wrong(Exception):
    """The server did something it shouldn't have."""


def expect(is_right, what):
    if not is_right:
        raise Wrong(what)


# --- Raw connections --------------------------------------------------------------------------------


def connect(port, timeout=8, small_window=False):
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
        expect(re.fullmatch(r"HTTP/1\.1 [1-5]\d\d .+", first), f"a bad status line: {first!r}")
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
        ("8 MB of open brackets", post(ann, b"[" * (8 * MB)), "bad_request_field"),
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
        ("saved just past the time limit", post(ann, b'{"database":"shop","query":"late 300","time_limit_ms":100}'), ok),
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
        ("health by another name", b"GET /health HTTP/1.1\r\nHost: evil.example\r\n\r\n", "unknown_host"),
        ("POST on health", b"POST /health HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n", "wrong_method"),
        ("health with a body", b"GET /health HTTP/1.1\r\nHost: localhost\r\nContent-Length: 9999\r\n\r\n", ok),
    ]


def code_of(body):
    document = json.loads(body)
    return document["error"]["code"] if "error" in document else "ok"


def one_shot(server, data, want):
    """Sends everything, says there's no more once the answers are in, and compares them."""
    s = connect(server.port, 6)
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
    expect(took < 5, f"it took {took:.1f} s")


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
        expect(time.monotonic() - started < 6, f"{start!r} went on for {time.monotonic() - started:.1f} s")
        s.close()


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
    expect(time.monotonic() - started < 3.5, "it kept reading an endless head")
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
    s = connect(server.port, small_window=True)
    s.sendall(post(ann, b'{"database":"shop","query":"rows 1000000","time_limit_ms":1000}'))
    time.sleep(2)
    got, end = read_all(s)
    expect(b'"complete"' not in got, "a cut answer said it was complete")
    expect(not got.endswith(b"0\r\n\r\n"), "a cut answer had HTTP's ending")
    s.close()
    wait_for_log(server, "code=out_of_time")


def reader_leaves(server, ann):
    """The query stops soon after its reader has gone."""
    for query in (b"rows 50000000", b"wait 60000", b"work 60000"):
        s = connect(server.port)
        s.sendall(post(ann, b'{"database":"shop","query":"%s"}' % query))
        time.sleep(0.2)
        before = server.log().count("code=client_left")
        s.close()
        started = time.monotonic()
        while server.log().count("code=client_left") == before:
            expect(time.monotonic() - started < 2, f"{query} went on after its reader left")
            time.sleep(0.01)


def wait_for_log(server, text, seconds=5):
    until = time.monotonic() + seconds
    while text not in server.log():
        expect(time.monotonic() < until, f"the log never had {text}")
        time.sleep(0.02)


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
    until = time.monotonic() + 8
    n = 0
    while time.monotonic() < until and n < 4000:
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
    expect(n > 300, f"only {n} requests in 8 seconds")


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
    # One that leaves makes room for one more.
    held.pop().close()
    time.sleep(0.2)
    expect(server.client().value("who") == "ann", "there was no room after one left")
    for c in held:
        c.close()


def too_busy(server, ann):
    with_time = [threading.Thread(target=lambda: server.client().ask("wait 1500")) for _ in range(2)]
    for t in with_time:
        t.start()
    time.sleep(0.3)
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
    for h in held:
        h.close()
    time.sleep(0.3)
    expect(server.client().value("who", {"a": "x" * 900_000}) == "ann", "the room wasn't given back")


def idle_ends(server, ann):
    s = connect(server.port)
    started = time.monotonic()
    got, end = read_all(s)
    took = time.monotonic() - started
    expect(got == b"" and end == "closed" and 2 < took < 4.5, f"got {got!r}, {end} after {took:.1f} s")


def healthy(server):
    started = time.monotonic()
    s = connect(server.port, 5)
    s.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
    got, _ = read_all(s)
    s.close()
    expect(b'{"status":"up"}' in got, f"health said {got!r}")
    return time.monotonic() - started


def few_files(server, ann):
    """A server that runs out of open files keeps accepting once some are free."""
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
    until = time.monotonic() + 5
    while True:
        try:
            healthy(server)
            return
        except (OSError, Wrong):
            expect(time.monotonic() < until, "it never came back")
            time.sleep(0.05)


def busy_processors(server, ann):
    """On two processors, 32 busy queries mustn't stop others from being answered."""
    busy = [threading.Thread(target=lambda: server.client(timeout=60).ask("work 3000")) for _ in range(32)]
    for t in busy:
        t.start()
    time.sleep(0.5)
    slowest = 0
    for _ in range(20):
        slowest = max(slowest, healthy(server))
    for t in busy:
        t.join()
    expect(slowest < 1, f"health took {slowest:.2f} s")
    print(f"      health took {slowest * 1000:.0f} ms at worst, beside 32 busy queries on 2 processors")


# --- Stopping ----------------------------------------------------------------------------------------------


def stop_when_idle(server, ann):
    idle = [server.client() for _ in range(5)]
    for c in idle:
        c.value("who")
    code, took = server.stop()
    expect(code == 0 and took < 1.5, f"exit {code} after {took:.1f} s")


def stop_lets_a_request_finish(server, ann):
    got = []
    t = threading.Thread(target=lambda: got.append(server.client().value("wait 1500")))
    t.start()
    time.sleep(0.4)
    code, took = server.stop()
    t.join()
    expect(got == ["yes"] and code == 0 and took < 3, f"got {got}, exit {code} after {took:.1f} s")


def stop_ends_a_long_request(server, ann, how=signal.SIGTERM):
    got = []

    def ask():
        try:
            got.append(server.client(timeout=30).value("wait 20000"))
        except Refused as e:
            got.append((e.status, e.code))

    t = threading.Thread(target=ask)
    t.start()
    time.sleep(0.4)
    code, took = server.stop(how)
    t.join()
    expect(got == [(503, "stopping")] and code == 0 and 1.5 < took < 4, f"got {got}, exit {code} after {took:.1f} s")


def stop_twice(server, ann):
    t = threading.Thread(target=lambda: stop_quietly(server))
    t.start()
    time.sleep(0.4)
    server.process.send_signal(signal.SIGINT)
    time.sleep(0.2)
    code, took = server.stop(signal.SIGINT)
    t.join()
    expect(code == 0 and took < 1.5, f"exit {code}, {took:.1f} s after the second signal")


def stop_quietly(server):
    try:
        server.client(timeout=30).value("wait 20000")
    except Refused:
        pass


# --- Running them ---------------------------------------------------------------------------------------------

# What, the attack, the settings it needs, and whether the server is stopped by it.
SMALL = {"connections": 20, "running": 2, "turn_wait_ms": 300, "max_body_bytes": MB, "max_bodies_bytes": 2 * MB, **TIMES}
SLOW_ATTACKS = [
    ("a head at one byte a time", slow_head, {}, 0),
    ("a body at one byte a time", slow_body, {}, 0),
    ("a body that never comes", body_never_comes, {}, 0),
    ("chunks that never end", chunks_never_end, {}, 0),
    ("a head that never ends", endless_head, {}, 0),
    ("a big body before a login", login_before_body, {}, 0),
    ("a refusal to someone still sending", refusal_reaches_a_sender, {}, 0),
    ("asking before sending the body", expect_continue, {}, 0),
    ("600 connections, opened and dropped", dropped, {}, 0),
    ("half a request, then a reset", half_then_reset, {}, 0),
    ("a slow reader", slow_reader, {}, 0),
    ("a reader that leaves", reader_leaves, {}, 0),
    ("a failure part way", failing_part_way, {}, 0),
    ("random changes to good requests", random_bytes, {}, 0),
    ("an idle connection", idle_ends, {}, 0),
    ("too many connections", too_many_connections, {"connections": 20}, 0),
    ("too many requests", too_busy, {"running": 2, "turn_wait_ms": 300}, 0),
    ("too many bodies", too_many_bodies, {"max_body_bytes": MB, "max_bodies_bytes": 2 * MB}, 0),
    ("too many open files", few_files, {"before": ["prlimit", "--nofile=64"]}, 0),
    ("busy processors", busy_processors, {"before": ["taskset", "-c", "2,3"]}, 0),
    ("stopping while idle", stop_when_idle, {"idle_time_ms": 60_000}, 1),
    ("stopping lets a request finish", stop_lets_a_request_finish, {}, 1),
    ("stopping ends a long request", stop_ends_a_long_request, {"stop_time_ms": 2000}, 1),
    ("a second signal stops it now", stop_twice, {}, 1),
]


def still_right(server, rng=random.Random()):
    """A normal request, on a connection of its own, answered correctly within a second."""
    n = rng.randrange(2**63)
    started = time.monotonic()
    got = server.client(timeout=5).value("echo", {"n": n})
    took = time.monotonic() - started
    expect(int(got) == n, f"a normal request got {got} for {n}")
    expect(took < 1, f"a normal request took {took:.2f} s")


def attempt(what, server, attack, ends=False):
    """Runs one attack and the check after it. Gives back whether it went well."""
    started = time.monotonic()
    try:
        attack()
        if not ends:
            expect(server.alive(), "the server stopped")
            still_right(server)
    except Exception as e:
        why = str(e) if isinstance(e, Wrong) else "".join(traceback.format_exception(e)[-2:])
        print(f"PROBLEM  {what}: {why}")
        if not server.alive() and not ends:
            print(f"         the server is gone, exit {server.process.returncode}. The end of its log:\n{server.log()[-1500:]}")
        return False
    print(f"fine     {what} ({time.monotonic() - started:.2f} s)")
    return True


def run_one_shots(program, only):
    failed = 0
    with Server(program, **TIMES) as server:
        ann = basic("ann", server.passwords["ann"]).encode()
        for what, data, want in one_shot_attacks(ann):
            if only in what:
                failed += not attempt(what, server, lambda: one_shot(server, data, want))
                if not server.alive():
                    return failed + 1
    return failed


def run_slow(program, attack):
    what, act, settings, ends = attack
    with Server(program, **{**TIMES, **settings}) as server:
        ann = basic("ann", server.passwords["ann"]).encode()
        return not attempt(what, server, lambda: act(server, ann), ends)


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


def main():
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
    program = a.program or build()
    slow = [x for x in SLOW_ATTACKS if a.only in x[0]]
    jobs = [lambda: run_one_shots(program, a.only)] + [lambda x=x: run_slow(program, x) for x in slow]
    failed = sum(side_by_side(jobs, 8))
    print(f"{failed} problems")
    return 1 if failed else 0


if __name__ == "__main__":
    os.setpgrp()
    sys.exit(main())
