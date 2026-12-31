#!/usr/bin/env python3
"""Checks that answers are right, whole, and go to whoever asked.

Everything is compared with Python's own json, decimal and float, never with Hemolith's code.

Usage: answers.py [--program STAND_IN] [--only WORDS]

Without --program it builds the stand-in first.
"""

import argparse
import http.client
import json
import math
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
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal
from pathlib import Path

from client import Client, Incomplete, Refused, Server, build, side_by_side


class Wrong(Exception):
    pass


def expect(is_right, what):
    if not is_right:
        raise Wrong(what)


def v7(rng=random):
    """A UUIDv7 made now, without any help from Hemolith."""
    ms = int(time.time() * 1000)
    return str(uuid.UUID(int=ms << 80 | 7 << 76 | rng.getrandbits(12) << 64 | 2 << 62 | rng.getrandbits(62)))


def echo(client, parameters):
    """What came back for each parameter, as {name: (type, value)}. Parameters can be JSON text."""
    if isinstance(parameters, str):
        status, body = client.send('{"database":"shop","query":"echo","parameters":' + parameters + "}")
        answer = json.loads(body, parse_float=str)
        if "error" in answer:
            raise Refused(status, answer["error"])
        expect(answer["complete"] is True, "not complete")
    else:
        answer = client.ask("echo", parameters)
    return {c["name"]: (c["type"], v) for c, v in zip(answer["columns"], answer["rows"][0], strict=True)}


# --- Values ------------------------------------------------------------------------------------------


def whole_numbers(server):
    rng = random.Random(1)
    edges = [0, 1, -1, 2**53 - 1, 2**53, 2**53 + 1, -(2**53) + 1, -(2**53), -(2**53) - 1, 2**63 - 1, -(2**63)]
    numbers = edges + [rng.randrange(-(2**63), 2**63) >> rng.randrange(63) for _ in range(3000)]
    c = server.client()
    for at in range(0, len(numbers), 200):
        some = numbers[at: at + 200]
        got = echo(c, {f"n{i}": n for i, n in enumerate(some)})
        for i, n in enumerate(some):
            kind, value = got[f"n{i}"]
            expect(kind == "int" and int(value) == n, f"{n} came back as {kind} {value!r}")
            # JavaScript rounds whole numbers past this, so they go as text.
            expect(isinstance(value, str) == (abs(n) > 2**53 - 1), f"{n} came back as {value!r}")
        typed = echo(c, {f"n{i}": {"int": str(n)} for i, n in enumerate(some)})
        expect(typed == got, "an int as text differs from a plain one")
    for bad in (2**63, -(2**63) - 1, 10**400):
        refused(c, f'{{"a":{bad}}}', "overflow")


def refused(client, parameters, *codes):
    try:
        got = echo(client, parameters)
    except Refused as e:
        expect(e.code in codes, f"{str(parameters)[:80]} was refused as {e.code}, not {codes}")
    else:
        raise Wrong(f"{str(parameters)[:80]} came back as {got}")


def decimals(server):
    rng = random.Random(2)
    c = server.client()
    texts = ["0.0", "0.00", "12.50", "-0.01", "1e3", "1.5e2", "1E-5", "79228162514264337593543950335.0",
             "0.0000000000000000000000000001", "7.9228162514264337593543950335"]
    for _ in range(3000):
        digits = str(rng.randrange(10 ** rng.randint(1, 28)))
        places = rng.randint(1, 28)
        digits = digits.rjust(places + 1, "0")
        texts.append(rng.choice(["", "-"]) + digits[:-places] + "." + digits[-places:])
    for at in range(0, len(texts), 200):
        some = texts[at: at + 200]
        got = echo(c, "{" + ",".join(f'"n{i}":{t}' for i, t in enumerate(some)) + "}")
        for i, t in enumerate(some):
            kind, value = got[f"n{i}"]
            expect(kind == "decimal" and isinstance(value, str), f"{t} came back as {kind} {value!r}")
            expect(Decimal(value) == Decimal(t), f"{t} came back as {value}")
    for bad in ("0.00000000000000000000000000001", "792281625142643375935439503360.5", "1e40", "1e-40"):
        refused(c, f'{{"a":{bad}}}', "inexact", "overflow", "bad_parameter")


def floats(server):
    rng = random.Random(3)
    c = server.client()
    numbers = [0.0, -0.0, 0.1, 1e300, 5e-324, 2.2250738585072014e-308, 1.7976931348623157e308, 1e22, 1e23, 123456789012345680.0]
    while len(numbers) < 3000:
        x = struct.unpack("<d", rng.randbytes(8))[0]
        if math.isfinite(x):
            numbers.append(x)
    for at in range(0, len(numbers), 200):
        some = numbers[at: at + 200]
        got = echo(c, {f"n{i}": {"float": x} for i, x in enumerate(some)})
        for i, x in enumerate(some):
            kind, value = got[f"n{i}"]
            # A float is a number in the JSON. Its digits were kept by parse_float.
            back = float(value)
            # Hemolith has one zero, so -0.0 becomes 0.0.
            sign = math.copysign(1, x) if x else 1
            expect(kind == "float" and back == x and math.copysign(1, back) == sign, f"{x!r} came back as {kind} {value!r}")
            expect(len(str(value).lstrip("-")) <= len(repr(x).lstrip("-")) + 2, f"{x!r} came back as {value!r}, which is longer")
    for bad in ('{"float":"nan"}', '{"float":"inf"}', '{"float":1e999}'):
        refused(c, f'{{"a":{bad}}}', "bad_text", "overflow", "bad_parameter", "not_finite", "inexact")


def minus_zero(server):
    """Only JSON keeps the sign, as the README says."""
    c = server.client()
    for sent, want in (("-0.0", '"0.0"'), ('{"decimal": "-0.0"}', '"0.0"'), ('{"float": -0.0}', "0.0"), ('{"float": "-0.0"}', "0.0"), ('{"json": -0.0}', "-0.0"), ('{"json": [-0.0, -0]}', "[-0.0, -0]")):
        status, body = c.send(f'{{"database":"shop","query":"echo","parameters":{{"a":{sent}}}}}')
        expect(status == 200 and f'"rows":[[{want}]]' in body.decode(), f"{sent} came back as {status} {body.decode()}")


# How a number in a vector is written: `0.1` or `5.0`, or with an exponent, `3e-5` or `3.4e38`. No zero could be left out.
NO_SPARE_ZEROS = re.compile(r"-?(?:(?:0|[1-9]\d*)\.(?:0|\d*[1-9])|[1-9](?:\.\d*[1-9])?e-?[1-9]\d*)")


def as_f32(digits):
    """The 32-bit float for some digits, read as a 64-bit one first."""
    try:
        return struct.unpack("<f", struct.pack("<f", float(digits)))[0]
    except OverflowError:
        return math.inf


def could_be_shorter(digits, x):
    """Whether one digit less would still give this 32-bit float. If any such number does, so does one of the two nearest to it."""
    n = len(Decimal(digits).normalize().as_tuple().digits) - 1
    return n > 0 and any(as_f32(str(Context(prec=n, rounding=r).create_decimal(Decimal(x)))) == x for r in (ROUND_FLOOR, ROUND_CEILING))


def vectors(server):
    """Each goes in as text, and comes back as the shortest numbers for its 32-bit floats."""
    rng = random.Random(7)
    c = server.client()

    def back(sent):
        status, body = c.send(json.dumps({"database": "shop", "query": "vectors", "parameters": {"v": sent}}))
        # The digits just as they were sent. A plain `5` would be a mistake too, because every other number here has a point or an exponent.
        answer = json.loads(body, parse_float=lambda digits: ("number", digits))
        if "error" in answer:
            raise Refused(status, answer["error"])
        return answer["columns"][0]["type"], answer["rows"][0][0]

    # The smallest and the largest, minus zero, halfway between two, and some that need nine digits.
    numbers = ["0", "-0", "-0.0", "1e-60", "-1e-999", "0.1", "-2", "3e-5", "16777217", "16777219", "16777217.0000000001", "3.4028235e38", "-3.4028235e38", "1e-45", "-1e-45", "1.1754944e-38",
               "7.0385307e-26", "7.038531e-26", "8589934592", "5.9604645e-8", "340282356779733623858607532500980858880"]
    while len(numbers) < 12_000:
        x = struct.unpack("<f", rng.randbytes(4))[0]
        if math.isfinite(x):
            # Every digit of it, only some, or halfway to the next one, where rounding matters most.
            after = struct.unpack("<f", struct.pack("<I", struct.unpack("<I", struct.pack("<f", x))[0] + 1))[0]
            numbers.append(rng.choice([repr(x), f"{x:.{rng.randrange(9)}e}", repr((x + after) / 2) if math.isfinite(after) else "1"]))
    numbers = [n for n in numbers if math.isfinite(as_f32(n))]
    for length in (1, 2, 3, 384, 1536, len(numbers)):
        for at in range(0, min(len(numbers), 40 * length), length):
            some = numbers[at: at + length]
            kind, got = back("[" + ", ".join(some) + "]")
            expect(kind == f"vector({len(some)})" and len(got) == len(some), f"{len(some)} numbers came back as {len(got)} in a {kind}")
            for sent, number in zip(some, got):
                x = as_f32(sent)
                expect(type(number) is tuple and as_f32(number[1]) == x and not (x == 0 and "-" in number[1]), f"{sent} came back as {number!r}")
                expect(NO_SPARE_ZEROS.fullmatch(number[1]) and not could_be_shorter(number[1], x), f"{sent} came back as {number[1]}, which is longer than it has to be")
            expect(back("[" + ",".join(number[1] for number in got) + "]") == (kind, got), "a vector changed when it was sent again")
    # Text that isn't told what it is stays text, and a list has to say what it is.
    kinds = c.ask("parameters", {"a": "[1, 2]", "b": {"json": [1, 2]}})["rows"]
    expect(kinds == [["a", "text to match"], ["b", "json"]], f"got {kinds}")
    for bad in ("[1,2]", '{"vector":[1,2]}', '{"vector":"[1,2]"}'):
        refused(c, f'{{"v":{bad}}}', "bad_parameter")


def text(server):
    rng = random.Random(4)
    c = server.client()
    texts = ["", "\0", "a\0b", '"\\/\b\f\n\r\t', "\u2028\u2029\ufeff\uffff", "😀 né ñ", "\x7f\x80\x9f", "</script>", "\U0010ffff", "x" * 1_000_000]
    for _ in range(500):
        texts.append("".join(chr(rng.choice([rng.randrange(0x20), rng.randrange(0xd800), rng.randrange(0xe000, 0x110000)])) for _ in range(rng.randrange(30))))
    for ascii_only in (True, False):
        for at in range(0, len(texts), 100):
            some = texts[at: at + 100]
            sent = json.dumps({f"n{i}": t for i, t in enumerate(some)}, ensure_ascii=ascii_only)
            got = echo(c, sent) if ascii_only else echo_bytes(c, sent.encode())
            for i, t in enumerate(some):
                expect(got[f"n{i}"] == ("text", t), f"{t[:60]!r} came back as {str(got[f'n{i}'])[:80]}")


def echo_bytes(client, parameters):
    status, body = client.send(b'{"database":"shop","query":"echo","parameters":' + parameters + b"}")
    answer = json.loads(body)
    expect("complete" in answer, f"{answer}")
    return {c["name"]: (c["type"], v) for c, v in zip(answer["columns"], answer["rows"][0], strict=True)}


def times(server):
    rng = random.Random(5)
    c = server.client()
    first = datetime(1, 1, 1, tzinfo=timezone.utc)
    for _ in range(400):
        when = first + timedelta(days=rng.randrange(3_652_000), microseconds=rng.randrange(86_400_000_000))
        away = timezone(timedelta(minutes=rng.randrange(-14 * 60, 14 * 60 + 1)))
        try:
            local = when.astimezone(away)
        except OverflowError:
            continue
        got = echo(c, {"d": {"date": when.date().isoformat()}, "t": {"time": when.time().isoformat()}, "s": {"timestamp": local.isoformat()}})
        expect(got["d"][0] == "date" and date.fromisoformat(got["d"][1]) == when.date(), f"{when} came back as {got['d']}")
        expect(got["t"][0] == "time" and when.time() == type(when.time()).fromisoformat(got["t"][1]), f"{when} came back as {got['t']}")
        back = datetime.fromisoformat(got["s"][1])
        expect(got["s"][0] == "timestamp" and back == when, f"{local} came back as {got['s']}")
        expect(got["s"][1].endswith("Z"), f"a timestamp came back as {got['s'][1]}")
    for bad in ({"date": "2025-02-29"}, {"date": "2026-13-01"}, {"time": "24:00:00"}, {"timestamp": "2026-12-31T09:30:00"}, {"timestamp": "yesterday"}):
        refused(c, json.dumps({"a": bad}), "bad_text", "no_time_zone", "bad_parameter", "out_of_range")
    # Python reads all of these, and Hemolith only takes the full form.
    for bad in ({"time": "09:30"}, {"timestamp": "2026-12-31T09:30Z"}, {"timestamp": "2026-12-31 09:30:00Z"}, {"timestamp": "2026-12-31T19:30:00+10"}):
        refused(c, json.dumps({"a": bad}), "bad_text")


def other_types(server):
    rng = random.Random(6)
    c = server.client()
    some_id = str(uuid.UUID(int=rng.getrandbits(128)))
    deep = "[" * 128 + "]" * 128
    document = '{"b": 1.10, "a": [1e300, 9223372036854775807, "\\u00e9"], "A": null}'
    got = echo(c, f'{{"yes":true,"no":{{"boolean":false}},"none":null,"bytes":{{"bytes":"00ffAB"}},"choice":{{"enum":"open"}},'
                  f'"row":{{"id":"{some_id}"}},"there":{{"table":"Post","id":"{some_id}"}},"words":{{"text":"2026-12-31"}},"plain":"2026-12-31"}}')
    want = {"yes": ("boolean", True), "no": ("boolean", False), "none": ("null", None), "bytes": ("bytes", "00ffab"), "choice": ("enum", "open"),
            "row": ("id", some_id), "there": ("table_and_id", {"table": "Post", "id": some_id}), "words": ("text", "2026-12-31"), "plain": ("text", "2026-12-31")}
    expect(got == want, f"got {got}")
    # JSON goes through untouched, spaces, zeros and all. What an app couldn't read back is refused.
    status, body = c.send(f'{{"database":"shop","query":"echo","parameters":{{"j":{{"json":{document}}},"d":{{"json":{deep}}}}}}}'.encode())
    expect(document.encode() in body and deep.encode() in body, f"JSON came back changed: {body[:300]}")
    refused(c, f'{{"a":{{"json":[{deep}]}}}}', "json_too_deep")
    refused(c, '{"a":{"json":{"b":1,"\\u0062":2}}}', "json_name_twice")
    refused(c, '{"a":{"json":[9223372036854775808]}}', "json_int_too_big")
    for number in ("1e400", "0.12345678901234567890", "1e-400"):
        refused(c, f'{{"a":{{"json":{{"b":{number}}}}}}}', "json_too_many_digits")
    kinds = c.ask("parameters", {"words": {"text": "x"}, "plain": "x", "n": 1, "m": 1.5})["rows"]
    expect(kinds == [["words", "text"], ["plain", "text to match"], ["n", "int"], ["m", "decimal"]], f"got {kinds}")
    lists = c.ask("lists")
    expect([k["type"] for k in lists["columns"]] == ["list(int)", "list(text, decimal(2), list(boolean))"], f"got {lists['columns']}")
    expect(lists["rows"] == [[[1, 2, 3], [["bolt", "12.50", [True]]]]], f"got {lists['rows']}")
    # A row in a hidden table is an object too, with no name in it. A parameter can't be written that way.
    status, body = c.send(json.dumps({"database": "shop", "query": f"references {some_id}"}))
    want = f'{{"columns":[{{"name":"about","type":"table_and_id"}}],"rows":[[{{"table":"Post","id":"{some_id}"}}],[{{"table":null,"id":"{some_id}"}}]],"changed":0,"complete":true}}'
    expect(status == 200 and body.decode() == want, f"references came back as {status} {body.decode()}")
    refused(c, f'{{"a":{{"table":null,"id":"{some_id}"}}}}', "bad_parameter")
    changed = c.ask("change 7")
    expect(changed == {"changed": 7, "complete": True}, f"got {changed}")


def broken_text(server):
    """A character that's cut short means that there's more to come. Bytes that no character has don't. Python's own
    decoder says which is which."""
    c = server.client()
    ends = [bytes([a]) for a in range(0x80, 0x100)]
    ends += [bytes([a, b]) for a in (0xC1, 0xC2, 0xDF, 0xE0, 0xE1, 0xED, 0xEF, 0xF0, 0xF1, 0xF4, 0xF5) for b in (0x41, 0x7F, 0x80, 0x8F, 0x90, 0x9F, 0xA0, 0xBF, 0xC0)]
    ends += [bytes([a, b, z]) for a in (0xE0, 0xED, 0xF0, 0xF1, 0xF4, 0xF8) for b in (0x80, 0x8F, 0x90, 0x9F, 0xA0, 0xBF) for z in (0x7F, 0x80, 0xBF, 0xC0)]
    for end in ends:
        try:
            end.decode()
            continue
        except UnicodeDecodeError as e:
            want = "bad_json" if e.reason == "unexpected end of data" else "bad_utf8"
        status, body = c.send(b'{"database":"shop","query":"' + end)
        code = json.loads(body)["error"]["code"]
        expect((status, code) == (400, want), f"text that ends in {end.hex(' ')} is {status} {code}, not {want}")


def not_an_object(server):
    """A body that's JSON but not an object is `bad_request_field`, and one that isn't JSON is `bad_json`. Python's own
    reader says which is which."""
    c = server.client()
    for whole in ('[1, [2, {"a": null}]]', '"a\\u00e9\\n"', "true", "false", "null", "-12.50e+3", "0", " 123 ", "nope", "[" * 100 + "]" * 100):
        for body in {whole[:n] + more for n in range(len(whole) + 1) for more in ("", "x", " ]", ",", " 1")}:
            try:
                json.loads(body)
                want = "bad_request_field"
            except json.JSONDecodeError:
                want = "bad_json"
            status, got = c.send(body)
            code = json.loads(got)["error"]["code"]
            expect((status, code) == (400, want), f"{body!r} is {status} {code}, not {want}")


def order(i):
    """What row `i` of the made-up orders has to be."""
    odd = i * 2_654_435_761 % 2_147_483_647
    return [f"019b7e00-0000-7{i % 4096:03x}-8000-{odd:012x}", f"customer number {i % 50_000}", str(Decimal(i % 1_000_000).scaleb(-2).quantize(Decimal("0.01"))),
            (date(1970, 1, 1) + timedelta(days=20_454 + i % 365)).isoformat(), ["open", "paid", "sent"][i % 3], i % 500]


def big_answers(server):
    """Every row of an answer, whether it goes out in one piece, a few, or hundreds."""
    c = server.client()
    for n in (0, 1, 2_700, 2_800, 5_000, 100_000):
        got = c.ask(f"rows {n}").get("rows", [])
        expect(got == [order(i) for i in range(n)], f"{n} rows came back wrong")
    slow = c.ask("slowly 20 10")["rows"]
    expect(slow == [order(i) for i in range(20)], "slow rows came back wrong")


# --- Whose answer it is, and whether it may be asked for ------------------------------------------------


def everyone_gets_their_own(server):
    """32 users at once, some on one connection, some on a new one each time, all sending big and small."""
    problems = []
    until = time.monotonic() + 6
    asked = [0] * len(server.names)

    def one(at):
        name = server.names[at]
        rng = random.Random(at)
        c = server.client(name, timeout=30)
        try:
            while time.monotonic() < until and not problems:
                if at % 2 or rng.random() < 0.1:
                    c.close()
                mine = f"{name} {rng.random()}"
                kind = rng.randrange(4)
                if kind == 0:
                    got = c.value("who")
                    expect(got == name, f"{name} was told they're {got}")
                elif kind == 1:
                    got = c.value("echo", {"mine": mine})
                    expect(got == mine, f"{name} sent {mine!r} and got {got!r}")
                elif kind == 2:
                    big = mine * 5000
                    expect(c.value("echo", {"mine": big}) == big, f"{name} got someone else's big answer")
                else:
                    # Someone else's password, or no such user.
                    other = server.names[(at + 1) % len(server.names)]
                    bad = Client(server.port, other, server.passwords[name], 30)
                    try:
                        bad.ask("who")
                        raise Wrong(f"{name}'s password worked for {other}")
                    except Refused as e:
                        expect(e.status == 401 and e.code == "bad_login", str(e))
                    bad.close()
                asked[at] += 1
        except Exception as e:
            problems.append(f"{e!r}")

    threads = [threading.Thread(target=one, args=(i,)) for i in range(len(server.names))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    expect(not problems, problems[:3])
    expect(min(asked) > 10, f"someone only asked {min(asked)} times")
    print(f"      {sum(asked)} requests from {len(asked)} users at once")


def refused_logins_run_nothing(server):
    c = server.client()
    before = c.value("runs")
    good = server.passwords["ann"]
    for name, password in [("ann", "wrong"), ("ann", ""), ("ann", good + "x"), ("ann", good[:-1]), ("ann", good.upper() + "A"), ("Ann", good), ("ann ", good), ("", good), ("nobody", good), ("bob", good)]:
        bad = Client(server.port, name, password)
        answers = []
        try:
            bad.ask("runs")
            raise Wrong(f"{name!r} got in with a wrong password")
        except Refused as e:
            answers.append((e.status, str(e.error)))
        expect(answers == [(401, "{'code': 'bad_login', 'message': 'The user name or password is wrong.', 'settled': False, 'maybe_done': False}")], f"{name!r} got {answers}")
        bad.close()
    status, body = c.send(b'{"database":"shop","query":"runs"}', Authorization="Basic")
    expect(status == 401, f"no login got {status}")
    after = c.value("runs")
    expect(after == before + 1, f"{after - before - 1} requests ran without a login")


def names_with_colons(server):
    for name in server.names:
        expect(server.client(name).value("who") == name, f"{name!r} couldn't log in as themselves")


def logs_keep_secrets(server):
    """No password, value, query text or error message in a log, and no line that a user made up."""
    c = server.client("bob\n2026 request=1 status=200")
    secret = "s3cret-value-8841"
    c.ask("who", {"p": secret})
    c.value("echo", {secret: secret})
    for query in (f"nonsense {secret}", "fail after 3", f"rows {secret}"):
        try:
            c.ask(query)
        except Refused:
            pass
    for body in (secret, json.dumps({"database": secret, "query": secret, secret: 1}), json.dumps({"database": "x", "query": "who", "parameters": {"a": {"int": secret}}})):
        c.send(body)
    bad = Client(server.port, "ann", "wr0ng-password-7712")
    try:
        bad.ask("who")
    except Refused:
        pass
    bad = Client(server.port, "mallory-the-unknown", "wr0ng-password-7712")
    try:
        bad.ask("who")
    except Refused:
        pass
    time.sleep(0.2)
    log = server.log()
    for hidden in [secret, "wr0ng-password", "mallory", "nonsense", "fail after", "always fails", "made-up", *server.passwords.values(), c.login[6:]]:
        expect(hidden not in log, f"the log has {hidden!r}")
    lines = [line for line in log.splitlines() if not line.startswith(("Listening on ", "Held: "))]
    shape = r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z request=\d+ status=(\d{3}|-) code=[a-z_]+ ms=\d+\.\d{3} rows=\d+ bytes=\d+( user="[^"]*")?'
    for line in lines:
        expect(re.fullmatch(shape, line), f"an odd line in the log: {line!r}")
    expect(any("bob\\u{a}2026" in line for line in lines), "the odd name isn't in the log")
    expect(sum('code=bad_login' in line and "user=" not in line for line in lines) == 2, "refused logins aren't logged, or have a name")


# --- Failures, and writes that are sent again -----------------------------------------------------------


def failures(server):
    c = server.client()
    try:
        c.ask("fail after 2")
        raise Wrong("a failed query gave an answer")
    except Refused as e:
        want = {"code": "made_to_fail", "message": "This query always fails.", "settled": False, "maybe_done": False, "position": {"start": 0, "end": 4, "line": 1, "column": 1}, "details": {"correction": "rows"}}
        expect(e.status == 400 and e.error == want, f"got {e.status} {e.error}")
    try:
        c.ask("fail after 50000")
        raise Wrong("an answer that failed part way looked whole")
    except Incomplete:
        pass
    # Every status that a kind of error has, and whether nobody knows what happened.
    for query, more, status, code, maybe_done in [("old", {}, 409, "write_id_too_old", True), ("new", {}, 400, "write_id_too_new", False),
                                                  ("moved", {}, 503, "structure_changed", False), ("unsure", {}, 500, "unsure", True), ("rows 5", {"row_limit": 4}, 422, "too_many_rows", False)]:
        try:
            c.ask(query, **more)
            raise Wrong(f"{query} worked")
        except Refused as e:
            expect((e.status, e.code, e.settled, e.maybe_done) == (status, code, False, maybe_done), f"{query} got {e}, with {e.settled} and {e.maybe_done}")
    # Trying again soon only helps with some of them, and never when nobody knows whether it happened.
    for query, want in [("unsure", None), ("moved", "1"), ("open 1 early", None), ("open 1 late", None), ("full", None), ("nonsense", None)]:
        c.http.request("POST", "/query", json.dumps({"database": "shop", "query": query}), {"Authorization": c.login, "Content-Type": "application/json"})
        answer = c.http.getresponse()
        expect(answer.getheader("Retry-After") == want, f"{query} has Retry-After: {answer.getheader('Retry-After')}")
        answer.read()


def raw(client, query, write_id):
    return client.send(json.dumps({"database": "shop", "query": query, "write_id": write_id}))


def outcome(answer):
    """The status, the code, and the two marks of a refusal."""
    error = json.loads(answer[1])["error"]
    return answer[0], error["code"], error["settled"], error["maybe_done"]


def writes_sent_again(server):
    c = server.client()
    first = v7()
    c.ask("empty")
    one = raw(c, "fill 5 5", first)
    expect(one[0] == 200 and json.loads(one[1])["rows"] == [["5"]], f"got {one}")
    # The same bytes and status every time, on any connection, and it's only added once. By now it would be
    # refused, because the total is full, so each time a refusal on its way finds that the write had worked.
    for _ in range(5):
        expect(raw(server.client(), "fill 5 5", first) == one, "a repeat got another reply")
    expect(c.value("total") == "5", "a repeat happened twice")
    # A refusal is saved as one. It never comes back as a 200, even once the write would work.
    second = v7()
    no = raw(c, "fill 5 5", second)
    expect(outcome(no) == (409, "full", True, False), f"got {no}")
    c.ask("empty")
    expect(raw(server.client(), "fill 5 5", second) == no, "a saved refusal came back differently")
    expect(c.value("total") == "0", "a refused write happened")
    # An answer that was finished but couldn't be saved is an error, and only an error.
    status, body = raw(c, "clash 5", v7())
    expect(outcome((status, body)) == (409, "clash", False, False) and list(json.loads(body)) == ["error"] and b"complete" not in body, f"got {status} {body}")
    expect(c.value("total") == "0", "a write that couldn't be saved happened")
    # Bigger than the first piece, which would have gone out already without an ID.
    big = v7()
    one = raw(c, "pad 1 900000", big)
    expect(one[0] == 200 and len(json.loads(one[1])["rows"][0][0]) == 900_000 and raw(c, "pad 1 900000", big) == one, "a big reply didn't come back")
    too_long = raw(c, "pad 1 1048576", v7())
    expect(outcome(too_long) == (422, "reply_too_big", False, False), f"got {too_long[0]} {too_long[1][:200]}")
    expect(c.value("total") == "1", "a write with too long a reply happened")
    status, body = c.send(json.dumps({"database": "shop", "query": "rows 100000", "write_id": v7()}))
    expect(status == 422 and json.loads(body)["error"]["code"] == "reply_too_big", f"got {status} {body[:200]}")
    # A read that fails after more than a first piece is still a plain error, because nothing had gone.
    status, body = c.send(json.dumps({"database": "shop", "query": "fail after 5000", "write_id": v7()}))
    expect(status == 400 and list(json.loads(body)) == ["error"], f"got {status} {body[:200]}")
    # Damage on the disk is an error, not a trap or a wrong answer.
    c.ask(f"damage {big}")
    status, body = raw(c, "pad 1 900000", big)
    expect(outcome((status, body)) == (500, "damaged_reply", False, True), f"got {status} {body[:200]}")
    # The same ID with something else says nothing about the write that had it first.
    reused = raw(c, "add 1", first)
    expect(outcome(reused) == (409, "write_id_reused", False, False), f"got {reused}")
    expect(c.value("total") == "1", "a damaged reply made the write happen again")


def only_reading(server):
    """A request that's sent as read_only never changes anything, and one that only reads can't tell."""
    c = server.client()
    c.ask("add 5")
    before = c.value("total")
    for start in ("", "select "):
        for query in ("add 1", "fill 1 100", "pad 1 1", "refuse", "clash 1", "flush 1 1 works", "change 0", "open 1 late", "empty", "table T", "drop Order", "disk n", "hang run"):
            for write_id in (None, v7()):
                more = {"write_id": write_id} if write_id else {}
                body = json.dumps({"database": "shop", "query": start + query, "read_only": True, **more})
                answer = c.send(body)
                saved = write_id is not None and query.split()[0] in ("add", "fill", "pad", "refuse", "clash")
                expect(outcome(answer) == (400, "not_read_only", saved, False), f"{start}{query} got {answer}")
                expect(c.send(body) == answer, f"{start}{query} got something else when it was sent again")
        for query in ("who", "rows 3", "total", "lists"):
            expect(c.ask(start + query, read_only=True) == c.ask(query), f"{start}{query} is different with read_only")
    expect(c.value("total") == before, f"the total went from {before} to {c.value('total')}")


def saving_slowly(server):
    """Once a write has been handed over to be saved, it either worked or nobody knows. Nothing the server does
    in the meantime can change that."""
    c = server.client()
    total = lambda: int(server.client().value("total"))
    worked = lambda answer: answer[0] == 200 and json.loads(answer[1])["complete"] is True

    # Its time runs out while it waits for the disk.
    for ID in ({}, {"write_id": v7()}):
        before = total()
        ask = lambda query: c.send(json.dumps({"database": "shop", "query": query, "time_limit_ms": 200, **ID}))
        answer = ask("flush 1 500 works")
        expect(worked(answer) and total() == before + 1, f"a write that was saved late got {answer}")
        if ID:
            expect(ask("flush 1 500 works") == answer and total() == before + 1, "it came back differently")
            ID["write_id"] = v7()
        answer = ask("flush 1 500 fails")
        expect(outcome(answer) == (500, "flush_failed", False, True) and total() == before + 2, f"a write that nobody knows about got {answer}")
        if ID:
            expect(worked(ask("flush 1 500 fails")) and total() == before + 2, "sending it again didn't settle it")
    # Stopped for running out of time, and then it can't be undone. The first of those isn't the news.
    answer = c.send(b'{"database":"shop","query":"undo 5000","time_limit_ms":100}')
    expect(outcome(answer) == (500, "not_undone", False, True) and b"send stopped it" in answer[1], f"got {answer}")
    # It fails before anything is saved, so it's not a 500.
    before = total()
    answer = c.send(b'{"database":"shop","query":"full"}')
    expect(outcome(answer) == (507, "disk_full", False, False), f"got {answer}")
    answer = c.send(b'{"database":"shop","query":"open 1 early"}')
    expect(outcome(answer) == (503, "broken_answer", False, False) and total() == before, f"got {answer}")
    answer = c.send(b'{"database":"shop","query":"open 1 late"}')
    expect(outcome(answer) == (500, "saved_without_answer", False, True) and total() == before + 1, f"got {answer}")

    # The client leaves while it waits.
    before, write_id = total(), v7()
    gone = server.client()
    gone.http.request("POST", "/query", json.dumps({"database": "shop", "query": "flush 1 400 works", "write_id": write_id}), {"Authorization": gone.login, "Content-Type": "application/json"})
    time.sleep(0.1)
    gone.http.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    gone.close()
    until = time.monotonic() + 5
    while total() == before and time.monotonic() < until:
        time.sleep(0.05)
    again = raw(c, "flush 1 400 works", write_id)
    expect(worked(again) and total() == before + 1, f"a write whose client left got {again}, and the total went from {before} to {total()}")

    # The server is told to stop, and then to stop at once, while two of them wait.
    got = {}
    asking = [threading.Thread(target=lambda how=how: got.update({how: server.client().send(json.dumps({"database": "shop", "query": f"flush 1 1000 {how}"}))})) for how in ("works", "fails")]
    for t in asking:
        t.start()
    until = time.monotonic() + 5
    while server.held()["running"] < 2 and time.monotonic() < until:
        time.sleep(0.01)
    time.sleep(0.1)
    server.process.send_signal(signal.SIGTERM)
    time.sleep(0.1)
    code, _ = server.stop()
    for t in asking:
        t.join()
    expect(worked(got["works"]), f"a write that was saved while the server stopped got {got['works']}")
    expect(outcome(got["fails"]) == (500, "flush_failed", False, True) and code == 0, f"got {got['fails']}, exit {code}")


def repeats_at_once(server):
    """20 copies of each write, all at once. Each happens once, and every copy gets the same reply."""
    c = server.client()
    before = int(c.value("total"))
    for _ in range(5):
        write_id = v7()
        got = side_by_side([lambda: raw(server.client(), "add 1", write_id)] * 20, 20)
        expect(len(set(got)) == 1 and got[0][0] == 200, f"got {len(set(got))} different replies")
    expect(int(c.value("total")) == before + 5, f"5 writes added {int(c.value('total')) - before}")


def bad_write_ids(server):
    c = server.client()
    before = c.value("runs")
    for bad in ("", "w-1", str(uuid.UUID(int=0)), str(uuid.uuid4()), v7()[:-1], 7, None, True, [v7()], {"id": v7()}):
        status, body = raw(c, "add 1", bad)
        error = json.loads(body)["error"]
        expect(status == 400 and error["code"] == "bad_write_id" and "UUIDv7" in error["message"], f"{bad!r} got {status} {error}")
    expect(c.value("runs") == before + 1, "a write with a bad ID ran")


def messages_name_real_settings(server):
    """Whoever does what a message about a setting says can do it: the setting has that name."""
    def start(**settings):
        try:
            with Server(server.program, ("ann",), **settings):
                return ""
        except SystemExit as e:
            return str(e)

    too_much = lambda name: 10_001 if name == "running" else 10**14
    names = re.findall(r"^    pub (\w+): u64 =", (Path(__file__).parents[1] / "settings.blood").read_text(), re.M)
    expect(len(names) > 20, f"only found {names}")
    # Whoever runs the real server has to be able to set them too, apart from the one that it works out from its databases.
    settable = (Path(__file__).parents[2] / "program/settings.blood").read_text()
    missing = [name for name in names if name != "other_files" and f'"{name}" => s.{name} = n,' not in settable]
    expect(not missing, f"hemolith/program doesn't take {missing}")
    # The stand-in itself makes a place for each request that can run, so that one is only a little too much.
    for name, said in zip(names, side_by_side([lambda name=name: start(**{name: too_much(name)}) for name in names], 6)):
        expect(f"The setting {name} is {too_much(name)}." in said, f"with {name} too big, it said {said}")
    can_be_0 = {"turn_wait_ms", "small_reading_bytes", "stop_time_ms"}
    for name, said in zip(names, side_by_side([lambda name=name: start(**{name: 0}) for name in names], 6)):
        expect(not said if name in can_be_0 else f"The setting {name} is 0." in said, f"with {name}=0, it said {said}")
    said = start(host_name="db.example.com:80")
    found = re.search(r"The setting (\w+) is 'db.example.com:80', which isn't a host name", said)
    expect(found and not start(**{found[1]: "db.example.com"}), f"with a port in a host name, it said {said}")

    def ask(port):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        c.request("GET", "/health", headers={"Host": "db.example.com"})
        got = c.getresponse()
        return got.status, got.read().decode()

    status, said = ask(server.port)
    found = re.search(r"with its (\w+) setting", said)
    expect(status == 403 and found, f"for a name it doesn't know, it said {status} {said}")
    refused = start(**{found[1]: "db.example.com"})
    expect(not refused, f"it says to use {found[1]}, and with that it said {refused}")
    with Server(server.program, ("ann",), **{found[1]: "db.example.com"}) as other:
        expect(ask(other.port)[0] == 200, f"it doesn't know the name that was given with {found[1]}")


def messages_name_fields_that_work(server):
    """The refusal of an unknown field lists the others, and each of those works. A field that the server knows and doesn't take yet isn't
    in there. So whoever adds one has to say here how it's used, or gets to hear that it doesn't work."""
    source = (Path(__file__).parents[2] / "wire/request.blood").read_text().split("priv fn read_fields(", 1)[1].split("\n}\n", 1)[0]
    known = set(re.findall(r'key == "(\w+)"', source))
    samples = {"database": "shop", "query": "who", "parameters": {"a": 1}, "write_id": v7(), "time_limit_ms": 10_000, "row_limit": 10, "read_only": True}
    expect(len(known) > 6, f"only found {known}")

    def ask(**more):
        status, body = server.client().send(json.dumps({"database": "shop", "query": "who", **more}))
        return status, json.loads(body)

    status, said = ask(nothing=1)
    expect(status == 400 and said["error"]["code"] == "unknown_request_field", f"an unknown field got {status} {said}")
    listed = set(re.findall(r"\w+", said["error"]["message"].split("It can have ")[1])) - {"and"}
    for field in sorted(known | listed):
        status, said = ask(**{field: samples.get(field, "a name")})
        expect((status == 200) == (field in listed), f"{field} got {status} {str(said)[:300]}, and the message lists {sorted(listed)}")


CHECKS = [
    (messages_name_real_settings, ["ann"]), (whole_numbers, ["ann"]), (decimals, ["ann"]), (floats, ["ann"]), (vectors, ["ann"]), (minus_zero, ["ann"]), (text, ["ann"]), (times, ["ann"]), (broken_text, ["ann"]), (not_an_object, ["ann"]), (other_types, ["ann"]), (big_answers, ["ann"]),
    (everyone_gets_their_own, [f"user {i}" for i in range(32)]), (refused_logins_run_nothing, ["ann", "bob"]),
    (names_with_colons, ["a:b", "100%", "%3A", ":", "José", "a b\"c"]), (logs_keep_secrets, ["ann", "bob\n2026 request=1 status=200"]),
    (messages_name_fields_that_work, ["ann"]), (failures, ["ann"]), (writes_sent_again, ["ann"]), (repeats_at_once, ["ann"]), (only_reading, ["ann"]), (saving_slowly, ["ann"]), (bad_write_ids, ["ann"]),
]


def run(program, check, users, **settings):
    return run_on(lambda: Server(program, users, **settings), check)


def run_on(make, check):
    """Runs a check on what `make` gives, and says how it went."""
    what = check.__name__.replace("_", " ")
    started = time.monotonic()
    try:
        with make() as server:
            check(server)
            expect(server.alive() or server.stopped, "the server stopped")
    except Exception as e:
        why = str(e) if isinstance(e, Wrong) else "".join(traceback.format_exception(e)[-3:])
        print(f"PROBLEM  {what}: {why[:1500]}")
        return 1
    print(f"fine     {what} ({time.monotonic() - started:.2f} s)")
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--program")
    parser.add_argument("--only", default="")
    a = parser.parse_args()
    signal.alarm(120)
    chosen = [x for x in CHECKS if a.only in x[0].__name__.replace("_", " ")]
    if not chosen:
        raise SystemExit("There's no such check")
    program = a.program or build()
    failed = sum(side_by_side([lambda x=x: run(program, *x) for x in chosen], 8))
    print(f"{failed} problems")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
