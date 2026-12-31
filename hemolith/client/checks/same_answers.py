#!/usr/bin/env python3
"""Checks that the Blood library and the Python client read every answer the same, and read it right.

    same_answers.py                   with the Blood driver
    same_answers.py --driver stub     with the driver written in Python, which has to pass too
    same_answers.py --only odd        only the checks with this in their name
    same_answers.py --mistakes        plants mistakes in the Python driver, and fails if nothing notices

Values go to the stand-in and back through both clients, and are compared with what was sent. Then a small server
sends answers that the stand-in never would. Both have to read the good ones the same, and refuse the bad ones.
"""

import argparse
import json
import math
import random
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from decimal import Decimal

import typed
from programs import STUB, BadLine, Driver, add_arguments, ready
from typed import Choice, Json, RowId, Typed, Vector

from answers import order
from client import Server

ID = "019b7e00-0000-7000-8000-000000000001"


def same(a, b):
    """The same value and the same type, down to a decimal's places and a float's bits."""
    if type(a) is not type(b):
        return False
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(map(same, a, b))
    if isinstance(a, Decimal):
        return a.as_tuple() == b.as_tuple()
    if isinstance(a, float):
        return struct.pack("<d", a) == struct.pack("<d", b)
    return a == b


# --- Values, as (how to send it, the type it comes back as, the value it has to be) ------------------


def whole_numbers(rng):
    edges = [0, 1, -1, *(s * (2**p + d) for s in (1, -1) for p in (31, 32, 52, 53, 62) for d in (-1, 0, 1)), 2**63 - 1, 2**63 - 2, -(2**63), -(2**63) + 1]
    for n in edges + [rng.randrange(-(2**63), 2**63) >> rng.randrange(63) for _ in range(1500)]:
        yield str(n), "int", n
        yield f'{{"int":"{n}"}}', "int", n


def decimals(rng):
    texts = ["0", "0.0", "0.00", "5", "5.0", "5.00", "-5.10", "0.1", "0.10", "1000", "1000.000", "79228162514264337593543950335", "-79228162514264337593543950335",
             "7.9228162514264337593543950335", "0.0000000000000000000000000001", "0.1000000000000000055511151231", "9007199254740993.1", "0.30000000000000004"]
    for _ in range(2000):
        digits, places = str(rng.randrange(10 ** rng.randint(1, 28))), rng.randint(0, 28)
        digits = digits.rjust(places + 1, "0")
        texts.append(digits[:-places] + "." + digits[-places:] if places else digits)
    for text in texts:
        for signed in (text, "-" + text) if text.strip("0.") and not text.startswith("-") else (text,):
            yield f'{{"decimal":"{signed}"}}', "decimal", Decimal(signed)
            if "." in signed:
                yield signed, "decimal", Decimal(signed)


def floats(rng):
    numbers = [0.0, 0.1, 0.1 + 0.2, 0.3, 5.0, 1e15, 1e16, 1e17, 1e21, 1e22, 1e23, 5e-324, 1e-323, 2.2250738585072014e-308, 2.225073858507201e-308,
               1.7976931348623157e308, 1.7976931348623155e308, 2.0**53, 2.0**53 + 2, 1 / 3, 1e-5, 1e-7, 123456.789]
    for x in list(numbers):
        if x < 1.7e308:
            numbers += [math.nextafter(x, math.inf), math.nextafter(x, 0.0)]
    while len(numbers) < 2500:
        x = struct.unpack("<d", rng.randbytes(8))[0]
        if math.isfinite(x):
            numbers.append(x)
    for x in numbers:
        for signed in (x, -x):
            yield f'{{"float":{signed!r}}}', "float", signed or 0.0        # Hemolith has one zero.


def some_text(rng):
    scripts = ["Dvořák naïve Ångström", "Ελληνικά", "Русский", "日本語 中文 한국어", "עברית mixed אבג 123", "العربية مع English", "ไทย हिन्दी தமிழ்", "🇦🇺👩‍👩‍👧‍👦👍🏽🏴󠁧󠁢󠁥󠁮󠁧󠁿", "e\u0301 e\u0308\u0323 é",
               "\u202eabc\u202c \u2066x\u2069 \u200e\u200f\u061c", "a\u2028b\u2029c", "\ufeffx\ufeff", "\ufffd\ufffe\uffff\U0010ffff", "'single' ''two'' \"double\" `back` ‘curly’ “curly”",
               "\\ \\\\ \\n \\u0041 \\\" /\\/", "null", "true", "5", "5.0", "2026-12-31", "{}", "[1]", " ", "\t", "\r\n", "", "x" * 100_000, "é" * 50_000, "\\" * 5_000, '"' * 5_000]
    texts = scripts + [chr(c) for c in range(0x100)] + [f"a{chr(c)}b" for c in range(0x20)] + ["".join(map(chr, range(0x20)))]
    for _ in range(1000):
        texts.append("".join(chr(rng.choice([rng.randrange(0x80), rng.randrange(0x80), rng.randrange(0x80, 0xd800), rng.randrange(0xe000, 0x110000)])) for _ in range(rng.randrange(40))))
    return texts


def text(rng):
    for t in some_text(rng):
        yield json.dumps(t, ensure_ascii=rng.random() < 0.5), "text", t
        yield f'{{"text":{json.dumps(t, ensure_ascii=False)}}}', "text", t
        if len(t) < 200:
            yield f'{{"enum":{json.dumps(t)}}}', "enum", Choice(t)


def times(rng):
    days = [date(1, 1, 1), date(1, 12, 31), date(9999, 12, 31), date(1969, 12, 31), date(1970, 1, 1), date(2000, 2, 29), date(1900, 2, 28), date(1900, 3, 1), date(2024, 2, 29), date(2026, 12, 31)]
    days += [date.fromordinal(rng.randrange(1, date.max.toordinal() + 1)) for _ in range(1000)]
    clocks = [clock_time(0), clock_time(23, 59, 59, 999_999), clock_time(0, 0, 0, 1), clock_time(9, 30, 0, 500_000), clock_time(12, 0, 0, 100), clock_time(12, 0, 0, 120_000)]
    clocks += [clock_time(rng.randrange(24), rng.randrange(60), rng.randrange(60), rng.choice([0, rng.randrange(1_000_000), rng.randrange(1000) * 1000])) for _ in range(1000)]
    for d in days:
        yield f'{{"date":"{d}"}}', "date", d
    for c in clocks:
        yield f'{{"time":"{c}"}}', "time", c
    for d, c in zip(days, clocks * 2):
        when = datetime.combine(d, c, timezone.utc)
        yield f'{{"timestamp":"{when.isoformat().replace("+00:00", "Z")}"}}', "timestamp", when
        try:
            away = when.astimezone(timezone(timedelta(minutes=rng.randrange(-14 * 60, 14 * 60 + 1))))
        except OverflowError:
            continue
        yield f'{{"timestamp":"{away.isoformat()}"}}', "timestamp", when


def as_f32(text):
    """The 32-bit float for some digits, read as a 64-bit one first. Hemolith has one zero."""
    return struct.unpack("<f", struct.pack("<f", float(text)))[0] or 0.0


def vectors(rng):
    """As text, because that's how a vector is sent. The query is `vectors`, which reads each one."""
    odd = ["0", "-0", "-0.0", "1e-60", "-1e-999", "0.1", "-2", "3e-5", "3.4028235e38", "-3.4028235e38", "1e-45", "-1e-45", "8e-46", "1.1754943508222875e-38", "16777217", "16777219",
           # These need nine digits, or are where the shortest number isn't the usual one.
           "8589934592", "7.0385307e-26", "7.038531e-26", "5.9604645e-8", "154742504910672534362390528", "0.12345679104328156"]
    yield from ((json.dumps(f"[{n}]"), "vector(1)", Vector([as_f32(n)])) for n in odd)
    yield json.dumps(f"[ {' , '.join(odd)} ]"), f"vector({len(odd)})", Vector(map(as_f32, odd))
    for length in [16_000, 1536, 384, *(rng.randrange(1, 60) for _ in range(300))]:
        numbers = []
        while len(numbers) < length:
            x = struct.unpack("<f", rng.randbytes(4))[0]
            if math.isfinite(x):
                numbers.append(rng.choice([repr(x), f"{x:.8e}", f"{x:.3e}"]))
        numbers = [n if abs(float(n)) < 3.4e38 else "1" for n in numbers]
        yield json.dumps(f"[{','.join(numbers)}]"), f"vector({length})", Vector(map(as_f32, numbers))


def everything_else(rng):
    yield "null", "null", None
    yield "true", "boolean", True
    yield '{"boolean":false}', "boolean", False
    for b in [b"", b"\0", bytes(range(256)), *(rng.randbytes(rng.randrange(60)) for _ in range(200))]:
        yield f'{{"bytes":"{b.hex()}"}}', "bytes", b
    yield f'{{"id":"{ID}"}}', "id", RowId(ID)
    yield f'{{"table":"Post","id":"{ID}"}}', "table_and_id", RowId(ID, "Post")
    # A saved JSON null and a missing value look the same in an answer, so this is what a client gets today.
    yield '{"json":null}', "json", None
    documents = ['{"b": 1.10, "a": [1e300, 9223372036854775807, "\\u00e9"], "A": null}', "[]", "{}", '""', '"x"', "5", "-0.0", "1.0", "1E+2", "true", "[ 1 , 2 ]", '{"":{"":[]}}',
                 "[" * 100 + "]" * 100, '["]","}","\\"","\\\\"]', '"\u2028😀"', '{"x":"\\ud83d\\ude00"}']
    for d in documents:
        yield f'{{"json":{d}}}', "json", Json(d)


GROUPS = [whole_numbers, decimals, floats, vectors, text, times, everything_else]


class Both:
    """Asks both clients the same thing."""

    def __init__(self, port, password, command, folder, **settings):
        self.python = Typed(port, "ann", password)
        self.blood = Driver(command, f"127.0.0.1:{port}", "ann", password, folder, tries=2, first_wait_ms=1, longest_wait_ms=1, **settings)
        self.failures, self.count = [], Counter()

    def fail(self, text):
        self.failures.append(text)

    def ask(self, body, do="read", took=()):
        """What each client made of it: an answer, or why there isn't one. `took` can be a list for answers that the driver
        took, and that the client in typed.py is too strict to read back."""
        found = []
        try:
            found.append(self.python.whole(body.encode(), writes=do == "write"))
        except (typed.Unsure, typed.NotRun, typed.Refused) as e:
            found.append(e)
        try:
            said = self.blood.ask(do, body)
        except BadLine as e:        # It never sent this one.
            return [*found, e]
        try:
            found.append(said.answer if said.outcome == "worked" and said.answer_text else said)
        except typed.Bad as e:
            if took == []:
                took.append(said)
                return [*found, said]
            self.fail(f"The driver wrote an answer that can't be read, because {e}: {said}")
            found.append(said)
        return found

    def close(self):
        self.python.close()
        code = self.blood.close()
        if code:
            self.fail(f"The driver ended with {code}")


def check_values(both, rng):
    for group in GROUPS:
        values = list(group(rng))
        # All kinds of names and sizes of request.
        while values:
            some, values = values[:100], values[100:]
            body = f'{{"database":"shop","query":"select {"vectors" if group is vectors else "echo"}","parameters":{{' + ",".join(f'"p{i}":{sent}' for i, (sent, _, _) in enumerate(some)) + "}}"
            for who, answer in zip(("Python", "Blood"), both.ask(body, "read" if rng.random() < 0.7 else "read_each")):
                if not isinstance(answer, typed.Whole):
                    both.fail(f"{who} has no answer for {group.__name__}: {str(answer)[:300]} for {body[:300]}")
                    continue
                if len(answer.rows) != 1 or [(c.name, c.type) for c in answer.columns] != [(f"p{i}", kind) for i, (_, kind, _) in enumerate(some)]:
                    both.fail(f"{who} has other columns for {group.__name__}: {str(answer.columns)[:300]}")
                    continue
                for (sent, kind, want), got in zip(some, answer.rows[0], strict=True):
                    both.count[f"{group.__name__.replace('_', ' ')} ({who})"] += 1
                    if not same(got, want):
                        both.fail(f"{who}: {sent[:200]} came back as {got!r:.200}, and it should be {want!r:.200}")


def check_shapes(both, rng):
    types = (RowId, str, Decimal, date.fromisoformat, Choice, int)
    for n in (1, 2, 1_000, 3_000, 20_000):
        want = [tuple(make(v) for make, v in zip(types, order(i))) for i in range(n)]
        for do in ("read", "read_each"):
            for who, got in zip(("Python", "Blood"), both.ask(f'{{"database":"shop","query":"select rows {n}"}}', do)):
                both.count[f"rows ({who})"] += n
                if not isinstance(got, typed.Whole) or got.changed or not same(got.rows, want):
                    both.fail(f"{who} has {n} rows wrong with {do}: {str(got)[:300]}")
    lists = typed.Whole([typed.Column("numbers", "list(int)"), typed.Column("lines", "list(text, decimal(2), list(boolean))")],
                        [([1, 2, 3], [("bolt", Decimal("12.50"), [True])])], 0)
    references = typed.Whole([typed.Column("about", "table_and_id")], [(RowId(ID, "Post"),), (RowId(ID, hidden=True),)], 0)
    names = [f"{c} name" for c in ("é", "日", '"', "\\", "\u2028", "")]
    kinds = [("5", "int"), ("5.0", "decimal"), ('"x"', "text to match"), ('{"text":"x"}', "text"), ('{"date":"2026-12-31"}', "date"), ("null", "null")]
    body = '{"database":"shop","query":"select parameters","parameters":{' + ",".join(f"{json.dumps(n)}:{k}" for n, (k, _) in zip(names, kinds)) + "}}"
    listed = typed.Whole([typed.Column("name", "text"), typed.Column("type", "text")], [(n, k) for n, (_, k) in zip(names, kinds)], 0)
    for asked, want in (('{"database":"shop","query":"select lists"}', lists), (f'{{"database":"shop","query":"select references {ID}"}}', references), (body, listed)):
        for who, got in zip(("Python", "Blood"), both.ask(asked)):
            both.count[f"other answers ({who})"] += 1
            if not isinstance(got, typed.Whole) or got.columns != want.columns or not same(got.rows, want.rows):
                both.fail(f"{who}: {asked[:100]} gave {got}, and it should be {want}")


# JSON that an app couldn't read back whole. It has to be refused, by the server or before it's even sent.
LOSSY = [("json_name_twice", ['{"a":1,"a":2}', '{"b":[{"a":1,"\\u0061":1}]}']), ("json_int_too_big", ["9223372036854775808", "[-9223372036854775809]"]),
         ("json_too_many_digits", ["1e400", "0.12345678901234567890", "[1e-400]"])]


def check_lossy_json(both):
    for code, documents in LOSSY:
        for document in documents:
            body = f'{{"database":"shop","query":"select echo","parameters":{{"j":{{"json":{document}}}}}}}'
            python, blood = both.ask(body)
            both.count["JSON that would lose something"] += 1
            if not isinstance(python, typed.Refused) or python.code != code:
                both.fail(f"The server should refuse {document} with {code}, and it gave {python}")
            if isinstance(blood, typed.Whole) or getattr(blood, "outcome", "refused") != "refused":
                both.fail(f"Blood should refuse {document}, and it gave {str(blood)[:300]}")


# --- Answers the stand-in never sends ----------------------------------------------------------------


@dataclass
class Case:
    """One reply, and what it has to be read as: a `Whole`, the code of a refusal, or None if nobody may take it for an answer."""

    name: str
    reply: bytes
    want: object = None
    pieces: int = 0         # Send this many bytes at a time.
    cut: bool = False       # Close the connection after it.
    named: bool = True
    says: str = ""          # What the message has to have in it.
    marks: tuple = ()       # A refusal's `settled` and `maybe_done`, if it has them.
    strict: bool = False    # The Python client has to refuse it, even if the page doesn't say so.
    code: str = ""          # What the Blood client has to call it, after one try, because another can't help.


def reply(body, status=200, *headers):
    body = body if isinstance(body, bytes) else body.encode()
    return b"\r\n".join([b"HTTP/1.1 %d OK" % status, b"Content-Type: application/json", b"Content-Length: %d" % len(body), *headers]) + b"\r\n\r\n" + body


def chunked(body, size, extra=b"", ending=b"0\r\n\r\n"):
    body = body if isinstance(body, bytes) else body.encode()
    parts = [body[i:i + size] for i in range(0, len(body), size)]
    return (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
            + b"".join(b"%x%b\r\n%b\r\n" % (len(p), extra, p) for p in parts) + ending)


def one_value(kind, value):
    return f'{{"columns":[{{"name":"a","type":{json.dumps(kind)}}}],"rows":[[{value}]],"changed":0,"complete":true}}'


def one(kind, value):
    return typed.Whole([typed.Column("a", kind)], [(value,)], 0)


GOOD = [
    ("int", "5", 5), ("int", '"9007199254740992"', 2**53), ("int", "-9007199254740991", 1 - 2**53), ("int", '"-9223372036854775808"', -(2**63)), ("int", "null", None),
    ("decimal(2)", '"-12.50"', Decimal("-12.50")), ("decimal(0)", '"12"', Decimal(12)), ("decimal", '"0.0000000000000000000000000001"', Decimal("1E-28")),
    ("float", "5", 5.0), ("float", "1E5", 1e5), ("float", "1e-7", 1e-7), ("float", "5e-324", 5e-324), ("float", "0.1000000000000000055511151231257827", 0.1), ("float", "0", 0.0),
    ("text", '"\\u0041\\ud83d\\ude00\\/\\b\\f\\n\\r\\t\\"\\\\"', 'A😀/\b\f\n\r\t"\\'), ("text", '""', ""), ("text", "null", None), ("enum", '"open"', Choice("open")),
    ("boolean", "false", False), ("bytes", '"00ff"', b"\0\xff"), ("bytes", '""', b""), ("date", '"0001-01-01"', date(1, 1, 1)), ("time", '"09:30:00.5"', clock_time(9, 30, 0, 500_000)),
    ("timestamp", '"9999-12-31T23:59:59.999999Z"', datetime.max.replace(tzinfo=timezone.utc)), ("id", f'"{ID}"', RowId(ID)), ("table_and_id", f'{{"table":"Post","id":"{ID}"}}', RowId(ID, "Post")),
    ("table_and_id", f'{{"table":null,"id":"{ID}"}}', RowId(ID, hidden=True)), ("table_and_id", "null", None),
    ("list(id, table_and_id)", f'[["{ID}",{{"table":null,"id":"{ID}"}}]]', [(RowId(ID), RowId(ID, hidden=True))]),
    ("list(int)", "[]", []), ("list(int)", "[1,null,3]", [1, None, 3]), ("list(int, text)", '[[1,"a"],[2,null]]', [(1, "a"), (2, None)]), ("null", "null", None),
    ("list(list(list(int), text))", '[[[[1],"a"],[[],"b"]],[]]', [[([1], "a"), ([], "b")], []]), ("list(json)", '[{"a":[1,2]},[ ]]', [Json('{"a":[1,2]}'), Json("[ ]")]),
    ("vector(3)", "[0.1,-2.0,3e-5]", Vector(map(as_f32, ("0.1", "-2", "3e-5")))), ("vector(3)", "[0, 5, 1E2]", Vector((0.0, 5.0, 100.0))), ("vector(2)", "null", None),
    ("vector(2)", "[3.4028235e38,1e-45]", Vector((as_f32("3.4028235e38"), 2.0**-149))), ("list(vector(2))", "[[1.0,0.5],null]", [Vector((1.0, 0.5)), None]),
    ("list(int, vector(1))", "[[5,[0.5]],[null,null]]", [(5, Vector((0.5,))), (None, None)]),
    ("json", '{"a": 1.10, "A" : 1e300, "b":[ ]}', Json('{"a": 1.10, "A" : 1e300, "b":[ ]}')), ("json", '"]}\\""', Json('"]}\\""')),
]
BAD = [
    ("int", "5.5"), ("int", "true"), ("int", '"abc"'), ("int", '"9223372036854775808"'), ("int", '"-9223372036854775809"'), ("int", "[5]"), ("int", '""'), ("int", '" 9007199254740993"'),
    ("decimal(2)", '"12.5"'), ("decimal(2)", '"12.500"'), ("decimal(2)", "12.50"), ("decimal", '"NaN"'), ("decimal", '""'), ("decimal", '"1,5"'),
    ("float", '"0.1"'), ("float", "1e999"), ("float", "true"), ("text", "5"), ("text", "{}"), ("text", "true"), ("enum", "5"), ("boolean", "0"), ("boolean", '"true"'),
    ("bytes", '"0"'), ("bytes", '"zz"'), ("bytes", "0"), ("date", '"2026-02-30"'), ("date", '"2026-1-1"'), ("date", '"2025-02-29"'), ("date", "20261231"), ("time", '"25:00:00"'), ("time", '"09:30:00.1234567"'),
    ("timestamp", '"2026-12-31T09:30:00"'), ("timestamp", '"2026-13-31T09:30:00Z"'), ("id", '"abc"'), ("id", f'{{"table":"Post","id":"{ID}"}}'), ("table_and_id", f'"{ID}"'), ("table_and_id", '{"table":"Post"}'), ("table_and_id", f'{{"id":"{ID}"}}'),
    ("vector(3)", "[1,2]"), ("vector(3)", "[1,2,3,4]"), ("vector(1)", "[]"), ("vector(2)", "[1,null]"), ("vector(2)", '[1,"2"]'), ("vector(2)", "[1,true]"), ("vector(2)", "[1,[2]]"), ("vector(1)", "[1e39]"), ("vector(1)", "[1e999]"), ("vector(1)", "[-1e999]"),
    ("vector(1)", "5"), ("vector(1)", '"[5]"'), ("vector(1)", "{}"), ("vector(2)", "[1,2"), ("vector(2)", "[1,2,]"), ("vector(0)", "[]"), ("vector(01)", "[5]"), ("vector(16001)", "null"), ("vector(3, dot)", "[1,2,3]"),
    ("list(int)", "5"), ("list(int)", '["a"]'), ("list(int, text)", "[[1]]"), ("list(int, text)", '[[1,"a",2]]'), ("list(int, text)", '[1,"a"]'), ("table_and_id", '{"table":null}'),
    ("json", '"\\ud83d"'), ("json", '{"a":["\\ude00\\ud83d"]}'), ("json", '{"\\ud83d":1}'), ("table_and_id", f'{{"table":5,"id":"{ID}"}}'), ("null", "5"), ("list(int", "[]"), ("decimal(x)", '"1"'),
    ("text", '"a\nb"'), ("text", '"\\x41"'), ("text", '"\\u00"'), ("text", '"\\ud83d"'), ("text", '"\\ude00\\ud83d"'), ("text", '"a'), ("int", "05"), ("int", "+5"), ("int", "NaN"), ("float", "Infinity"),
    ("float", ".5"), ("float", "5."), ("json", "[1,]"), ("json", "{a:1}"), ("json", "nul"), ("json", ""), ("json", "'a'"), ("json", "[1}"), ("text", "'a'"),
]
# The page doesn't say, so either is fine. But whoever takes it has to get this value.
UNCLEAR = [
    ("int", '"5"', 5), ("int", "9007199254740993", 2**53 + 1), ("int", "5.0", 5), ("int", "5e0", 5), ("int", "-0", 0), ("float", "-0.0", 0.0), ("float", "1e-400", 0.0), ("vector(2)", "[-0.0,1.0]", Vector((0.0, 1.0))), ("decimal(2)", '"-0.00"', Decimal("0.00")),
    ("decimal", '"1e5"', Decimal(100_000)),
    ("decimal(2)", '"012.50"', Decimal("12.50")), ("bytes", '"00FF"', b"\0\xff"), ("time", '"09:30:00.500"', clock_time(9, 30, 0, 500_000)), ("time", '"09:30"', clock_time(9, 30)),
    ("timestamp", '"2026-12-31T09:30:00+11:00"', datetime(2026, 12, 30, 22, 30, tzinfo=timezone.utc)), ("id", f'"{ID.upper()}"', RowId(ID)), ("list(int,text)", '[[1,"a"]]', [(1, "a")]),
    ("decimal( 2 )", '"12.50"', Decimal("12.50")), ("json", '{"a":1,"a":2}', Json('{"a":1,"a":2}')), ("json", "1e999", Json("1e999")),      # The server never saves these two.
]

SMALL = '{"columns":[{"name":"number","type":"int"},{"name":"cost","type":"decimal(2)"}],"rows":[[1,"12.50"],[2,null]],"changed":0,"complete":true}'
SMALL_READ = typed.Whole([typed.Column("number", "int"), typed.Column("cost", "decimal(2)")], [(1, Decimal("12.50")), (2, None)], 0)
CHANGE = '{"changed":3,"complete":true}'


def spaced(text):
    """Every kind of space between everything."""
    out, inside, i = "", False, 0
    for found in re.finditer(r'"(?:[^"\\]|\\.)*"|[\[\]{},:]|[^\s"\[\]{},:]+', text):
        out += " \t\r\n"[i % 4] + " " + found[0]
        i += 1
    return out + "\n \t"


def escaped(text):
    """Every character of every text as an escape."""
    def swap(found):
        units = found[1].encode("utf-16-be")
        return '"' + "".join(f"\\u{units[i]:02x}{units[i + 1]:02X}" for i in range(0, len(units), 2)) + '"'
    return re.sub(r'"([^"\\]*)"', swap, text)


def cases():
    for kind, text, value in GOOD:
        yield Case(f"{kind} {text}", reply(one_value(kind, text)), one(kind, value))
        yield Case(f"{kind} {text}, spaced", reply(one_value(kind, text) if kind == "json" or "json" in kind else spaced(one_value(kind, text))), one(kind, value))
    for kind, text in BAD:
        yield Case(f"{kind} {text}", reply(one_value(kind, text)))
    for kind in ("money", "matrix(3)", "list(int, money)"):
        yield Case(f"a type from later, {kind}", reply(one_value(kind, "null")), says=kind, code="unknown_column_type")
    # A message can leave out the end of these, and asking again still can't help.
    for name, kind in (("a long name", "money" * 120), ("a longer name", "money" * 2_000), ("many parts", "list(" + "text, " * 34 + "money)")):
        yield Case(f"a type from later, with {name}", reply(one_value(kind, "null")), says=kind[:20], code="unknown_column_type")
    for i in range(1, len(SMALL) + 1):
        yield Case(f"chunks of {i}", chunked(SMALL, i), SMALL_READ, pieces=i % 7 + 1 if i < 20 else 0)
    whole = chunked(SMALL, 50)
    for at in range(1, len(whole)):
        # The last two bytes only end a list of trailers that isn't there, so a client may take it without them.
        yield Case(f"cut after {at} bytes of a chunked reply", whole[:at], None if at < len(whole) - 2 else ("either", SMALL_READ), cut=True)
    whole = reply(SMALL)
    for at in range(1, len(whole)):
        yield Case(f"cut after {at} bytes of a plain reply", whole[:at], cut=True)
    for at in range(len(SMALL)):
        yield Case(f"only the first {at} bytes, in whole HTTP", reply(SMALL[:at]))
    many = one("text", None)
    many.rows = [(f"é{i}😀",) for i in range(5_000)]
    text = '{"columns":[{"name":"a","type":"text"}],"rows":[' + ",".join(json.dumps([v], ensure_ascii=i % 2 == 0) for i, (v,) in enumerate(many.rows)) + '],"changed":0,"complete":true}'
    for size in (1, 7, 1_000, 65_536):
        yield Case(f"many rows in chunks of {size}", chunked(text, size), many)
    # Every type in one row, and far more rows than `read_each` reads at once. So the pieces it reads end anywhere in them.
    row, columns = ",".join(text for _, text, _ in GOOD), ",".join(f'{{"name":"c{i}","type":{json.dumps(kind)}}}' for i, (kind, _, _) in enumerate(GOOD))
    text = f'{{"columns":[{columns}],"rows":[' + ",".join([f"[{row}]"] * 700) + '],"changed":0,"complete":true}'
    every = typed.Whole([typed.Column(f"c{i}", kind) for i, (kind, _, _) in enumerate(GOOD)], [tuple(value for _, _, value in GOOD)] * 700, 0)
    for size in (4_999, 65_521):
        yield Case(f"every type in chunks of {size}", chunked(text, size), every)
    long = "é\\\"" * 400_000
    yield Case("a row of 2 MB", chunked(one_value("text", json.dumps(long, ensure_ascii=False)), 9_999), one("text", long))
    yield Case("one byte at a time", chunked(SMALL, 9), SMALL_READ, pieces=1)
    yield Case("escapes for everything", reply(escaped(SMALL)), SMALL_READ)
    yield Case("spaces between everything", reply(spaced(SMALL)), SMALL_READ)
    # These two can only be the answer to a write.
    yield Case("only a change", reply(CHANGE), typed.Whole(None, None, 3), code="bad_answer")
    yield Case("rows and a change", reply(SMALL.replace('"changed":0', '"changed":3')), typed.Whole(SMALL_READ.columns, SMALL_READ.rows, 3), code="bad_answer")
    yield Case("rows and a change, in chunks", chunked(SMALL.replace('"changed":0', '"changed":3'), 50), typed.Whole(SMALL_READ.columns, SMALL_READ.rows, 3), code="bad_answer")
    # The JSON is whole, and HTTP says that there's more to come.
    for name, body in (("rows", SMALL), ("a change", CHANGE)):
        yield Case(f"{name}, and 10 bytes missing", reply(body).replace(b"Content-Length: %d" % len(body), b"Content-Length: %d" % (len(body) + 10)), cut=True)
        yield Case(f"{name}, and no last chunk", chunked(body, 50, ending=b""), cut=True)
        yield Case(f"{name}, and half of the last chunk", chunked(body, 50, ending=b"0"), cut=True)
    none = SMALL.replace('[1,"12.50"],[2,null]', "")
    yield Case("no rows", reply(none), typed.Whole(SMALL_READ.columns, [], 0))
    unknown = '"new":{"complete":false,"rows":[[1]],"a":"\\"}"}'
    yield Case("an unknown field first", reply("{" + unknown + "," + SMALL[1:]), SMALL_READ)
    yield Case("an unknown field before changed", reply(SMALL.replace('"changed"', unknown + ',"changed"')), SMALL_READ)
    yield Case("an unknown field before complete", reply(SMALL.replace('"complete"', unknown + ',"complete"')), SMALL_READ)
    yield Case("an unknown field of a column", reply(SMALL.replace('"name":"cost"', '"new":[1,{"type":"int"}],"name":"cost"')), SMALL_READ)
    yield Case("unclear: no request name", reply(SMALL), ("either", SMALL_READ), named=False)
    other = b"Hemolith-Request: 0123456789abcdef"
    settled = '{"error":{"code":"old","message":"No.","settled":true,"maybe_done":false}}'
    yield Case("unclear: a settled refusal with no request name", reply(settled, 409), ("either", "old"), named=False, marks=("true", "false"))
    yield Case("an answer to another request", reply(SMALL, 200, other), named=False)
    yield Case("a settled refusal of another request", reply(settled, 409, other), named=False)
    yield Case("a settled refusal of two requests", reply(settled, 409, other))
    yield Case("other headers", reply(SMALL, 200, b"X-New:", b"x-other:   a b \t", b"Via: 1.1 proxy"), SMALL_READ)
    yield Case("a wait first", b"HTTP/1.1 100 Continue\r\n\r\n" + reply(SMALL), SMALL_READ)
    yield Case("chunks with extras", chunked(SMALL, 10, b";a=b"), SMALL_READ)
    yield Case("the end with a trailer", chunked(SMALL, 10, ending=b"0\r\nX-Sum: 5\r\n\r\n"), SMALL_READ)
    yield Case("big hex", chunked(SMALL, 60).replace(b"\r\n3c\r\n", b"\r\n03C\r\n"), SMALL_READ)
    # Not one of these is an answer.
    for name, old, new in (
            ("rows twice", '"changed"', '"rows":[],"changed"'), ("columns twice", '"rows"', '"columns":[],"rows"'), ("complete twice", "true}", 'true,"complete":true}'),
            ("changed twice", '"complete"', '"changed":0,"complete"'), ("a column's name twice", '"name":"cost"', '"name":"cost","name":"cost"'), 
            ("the same field with an escape", '"changed"', '"\\u0072ows":[],"changed"'), ("complete false", "true}", "false}"), ("complete as text", "true}", '"true"}'), ("no complete", ',"complete":true', ""),
            ("complete first", '{"columns"', '{"complete":true,"columns"'), ("something after complete", "true}", 'true,"new":1}'), ("no changed", '"changed":0,', ""), ("a short row", '[1,"12.50"]', "[1]"),
            ("a long row", '[2,null]', "[2,null,null]"), ("an empty row", "[2,null]", "[]"), ("a row that isn't one", "[2,null]", "2"), ("a missing row", "[2,null]", "null"), ("rows without columns", '"columns"', '"new"'),
            ("columns without rows", '"rows"', '"new"'), ("a comma too many", "[2,null]", "[2,null],"), ("a comma in a row", "[2,null]", "[2,null,]"), ("no comma", "],[2", "][2"), ("a column without a type", ',"type":"int"', ""),
            ("changed below 0", '"changed":0', '"changed":-1'), ("changed with a fraction", '"changed":0', '"changed":0.5'), ("two answers", "true}", "true}" + SMALL), ("rubbish after it", "true}", "true}x"),
            ("an error after it", "true}", 'true,"error":{"code":"a","message":"b"}}')):
        assert SMALL.count(old) >= 1, name
        yield Case(name, reply(SMALL.replace(old, new, 1)))
    yield Case("not UTF-8", reply(one_value("text", '"X"').encode().replace(b"X", b"\xff")))
    yield Case("half a character", reply(one_value("text", '"X"').encode().replace(b"X", b"\xc3")))
    yield Case("half a pair in UTF-8", reply(one_value("text", '"X"').encode().replace(b"X", b"\xed\xa0\xbd")))
    yield Case("UTF-16", reply(SMALL.encode("utf-16")))
    yield Case("nothing", reply(""))
    yield Case("a list", reply("[]"))
    yield Case("an empty object", reply("{}"))
    yield Case("a very deep one", reply(one_value("json", "[" * 200_000 + "]" * 200_000).replace('"complete":true', '"complete":false')))
    yield Case("no length", b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" + SMALL.encode(), ("either", SMALL_READ), cut=True)
    yield Case("two lengths", reply(SMALL, 200, b"Content-Length: 5"))
    yield Case("a length below 0", reply(SMALL).replace(b"Content-Length: ", b"Content-Length: -"))
    yield Case("a length that isn't one", reply(SMALL).replace(b"Content-Length: ", b"Content-Length: 0x"))
    yield Case("a length that's too short", reply(SMALL).replace(b"Content-Length: 1", b"Content-Length: "))
    yield Case("a chunk near 2^64", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nffffffffffffffff\r\n" + SMALL.encode(), cut=True)
    yield Case("a chunk past 2^64", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1" + b"0" * 16 + b"\r\n" + SMALL.encode() + b"\r\n0\r\n\r\n", cut=True)
    yield Case("a chunk longer than it says", chunked(SMALL, 50).replace(b"\r\n32\r\n", b"\r\n31\r\n", 1), cut=True)
    yield Case("no end to the waiting", b"HTTP/1.1 100 Continue\r\n\r\n" * 5_000 + reply(SMALL), ("either", SMALL_READ))
    yield Case("a header of 10 MB", reply(SMALL, 200, b"X-Big: " + b"x" * 10_000_000))
    yield Case("not HTTP", b"SSH-2.0-OpenSSH_10.0\r\n", cut=True)
    yield Case("an answer with status 500", reply(SMALL, 500))
    yield Case("an answer with status 302", reply(SMALL, 302, b"Location: /"))
    yield Case("only part of it", reply(SMALL, 206))
    yield Case("nothing to say", b"HTTP/1.1 204 No Content\r\n\r\n")
    # Refusals.
    error = '{"error":{"code":"unknown_field","message":"Shipment has no \'cosst\'. 😀\\n","position":{"start":7,"end":12,"line":1,"column":8},"details":{"correction":"cost"}}}'
    yield Case("a refusal", reply(error, 400), "unknown_field")
    yield Case("a refusal in chunks", chunked(error, 3).replace(b"200", b"400"), "unknown_field")
    yield Case("a refusal, spaced", reply(spaced(error), 409), "unknown_field")
    yield Case("a refusal with something new in it", reply(error.replace('"code"', '"settled":true,"new":[1],"code"'), 422), "unknown_field")
    yield Case("a refusal after some rows", chunked(SMALL.replace('"changed":0,"complete":true}', error[1:]), 50, ending=b""), ("either", "unknown_field"), cut=True)
    # Rows have gone out, so the status is 200 already. The error comes last, and then the closing bracket.
    late = SMALL.replace('"changed":0,"complete":true}', error[1:])
    for name, body in (("nothing after its error", late[:-1]), ("an answer's ending after its error", late[:-1] + ',"changed":0,"complete":true}'), ("a new field after its error", late[:-1] + ',"new":1}'),
                       ("rubbish after its error", late + "x"), ("two errors", late[:-1] + "," + error[1:])):
        yield Case(f"rows, then {name}", reply(body))
        yield Case(f"rows, then {name}, cut", chunked(body, 50, ending=b""), cut=True)
    yield Case("rows, then an error, in whole HTTP", reply(late), ("either", "unknown_field"))
    marks = '{"error":{"code":"no","message":"No.","settled":%s,"maybe_done":%s}}'
    for settled, maybe_done in (("true", "false"), ("false", "false"), ("false", "true"), ("true", "true")):
        yield Case(f"a refusal with the marks {settled} and {maybe_done}", reply(marks % (settled, maybe_done), 409), "no", marks=(settled, maybe_done))
    for settled, maybe_done in (('"true"', "false"), ("false", '"false"'), ("1", "false"), ("false", "0"), ("null", "false"), ("false", "null"), ("[]", "{}")):
        yield Case(f"a refusal with the marks {settled} and {maybe_done}", reply(marks % (settled, maybe_done), 409))
    yield Case("unclear: a refusal with an empty code", reply('{"error":{"code":"","message":"no"}}', 400), ("either", ""), strict=True)
    yield Case("unclear: an empty table name", reply(one_value("table_and_id", f'{{"table":"","id":"{ID}"}}')), ("either", one("table_and_id", RowId(ID, ""))), strict=True)
    half = "\\ud83d"
    yield Case("unclear: half a pair in an unknown field", reply("{" + f'"new":"{half}",' + SMALL[1:]), ("either", SMALL_READ), strict=True)
    yield Case("unclear: half a pair deep in an unknown field", reply(SMALL.replace('"changed"', '"new":{"a":["' + half + '"]},"changed"')), ("either", SMALL_READ), strict=True)
    yield Case("half a pair in a name nobody knows", reply("{" + f'"{half}":1,' + SMALL[1:]))
    yield Case("half a pair in a refusal", reply(error.replace('"cost"', f'"{half}"'), 400))
    yield Case("a refusal with no code", reply('{"error":{"message":"no"}}', 400))
    yield Case("a refusal that's only a word", reply('{"error":"no"}', 400))
    yield Case("a refusal and an answer", reply(SMALL[:-1] + "," + error[1:], 400))
    yield Case("a refusal that's cut", reply(error[:-1], 400))
    for kind, text, value in UNCLEAR:
        yield Case(f"unclear: {kind} {text}", reply(one_value(kind, text)), ("either", one(kind, value)))
    yield Case("unclear: changed first", reply('{"changed":0,' + SMALL[1:].replace('"changed":0,', "")), ("either", SMALL_READ))
    yield Case("unclear: an unknown field twice", reply(SMALL.replace('"changed"', '"new":1,"new":1,"changed"')), ("either", SMALL_READ))
    yield Case("unclear: a mark at the start", reply(b"\xef\xbb\xbf" + SMALL.encode()), ("either", SMALL_READ))
    yield Case("unclear: something beside the error", reply(error[:-1] + ',"new":1}', 400), ("either", "unknown_field"))
    yield Case("unclear: a length and chunks", chunked(SMALL, 50).replace(b"Transfer", b"Content-Length: 5\r\nTransfer"), ("either", SMALL_READ))
    yield Case("unclear: an error with status 200", reply(error), ("either", "unknown_field"))
    yield Case("unclear: more than one code", reply(error.replace('"message"', '"code":"other","message"'), 400), ("either", "unknown_field"))


class OddServer:
    """Sends the reply for `select case N`, whatever it is."""

    def __init__(self, cases, host="127.0.0.1"):
        self.cases, self.hosts = cases, set()
        self.listener = socket.create_server((host, 0), family=socket.AF_INET6 if ":" in host else socket.AF_INET, backlog=64)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self.serve, args=(sock,), daemon=True).start()

    def serve(self, sock):
        held = b""
        try:
            with sock:
                while True:
                    while (end := held.find(b"\r\n\r\n")) < 0 or len(held) < end + 4 + int(re.search(rb"(?i)content-length: *(\d+)", held[:end])[1]):
                        piece = sock.recv(65_536)
                        if not piece:
                            return
                        held += piece
                    case = self.cases[int(re.search(rb"select case (\d+)", held)[1])]
                    name = re.search(rb"(?i)hemolith-request: *([^\r\n]*)", held)
                    self.hosts |= set(re.findall(rb"(?i)\r\nhost: *([^\r\n]*)", held))
                    held, data = b"", case.reply
                    if case.named and name and data.startswith(b"HTTP/"):
                        # It belongs in the last head, after any that only say to wait.
                        first = data.find(b"\r\n", data.rfind(b"HTTP/1.1 ", 0, data.find(b"HTTP/1.1 2") + 9 if data.startswith(b"HTTP/1.1 100") else 9))
                        data = data[:first] + b"\r\nHemolith-Request: " + name[1] + data[first:]
                    if case.pieces:
                        for i in range(0, len(data), case.pieces):
                            sock.sendall(data[i:i + case.pieces])
                            if i % 50 == 0:
                                time.sleep(0.0001)
                    else:
                        sock.sendall(data)
                    if case.cut:
                        return
        except OSError:
            pass


def matches(found, want, writes=False, sure=True):
    """Whether that's the right way to take a reply. With nothing to go by, a write is unknown, and a read has no answer."""
    if isinstance(want, typed.Whole):
        return isinstance(found, typed.Whole) and found.columns == want.columns and found.changed == want.changed and (found.rows is None) == (want.rows is None) and same(found.rows or [], want.rows or [])
    if isinstance(want, str):
        return not isinstance(found, typed.Whole) and found.code == want and (isinstance(found, typed.Refused) or getattr(found, "outcome", "") == ("refused" if sure or not writes else "unknown"))
    lost = "unknown" if writes else "no_answer"
    return not isinstance(found, (typed.Whole, typed.Refused)) and getattr(found, "outcome", lost) == lost


def wanted(case, writes):
    """What this reply has to be taken for, whether nothing at all is right too, and whether a refusal is sure about a write."""
    either, want = isinstance(case.want, tuple), case.want[1] if isinstance(case.want, tuple) else case.want
    if writes and not case.named or not writes and isinstance(want, typed.Whole) and (want.changed or want.columns is None):
        either, want = False, None
    # A 500 means that something broke, so it isn't sure of anything. Without its marks, no refusal is.
    return want, either, bool(case.marks) and case.marks[1] == "false" and b" 500 " not in case.reply[:15]


def check_odd_answers(command, folder, only):
    """Each odd reply goes to both clients, as one read, as a read by the row, and as a write."""
    listed = list(cases())
    server = OddServer(listed)
    both = Both(server.port, "x", command, folder, total_ms=20_000, time_limit_ms=15_000, extra_wait_ms=2_000, threads=1)
    unclear = []
    for i, case in enumerate(listed):
        if only and only not in case.name:
            continue
        body = f'{{"database":"shop","query":"select case {i}"}}'
        found = []
        for do, names in (("read", ("Python", "Blood")), ("read_each", (None, "Blood by the row")), ("write", ("Python, to a write", "Blood, to a write"))):
            unreadable = [] if case.strict else ()
            for who, one_found in zip(names, both.ask(body, do, unreadable), strict=True):
                if who:
                    found.append((who, one_found, do == "write", bool(unreadable) and who.startswith("Blood")))
        took = []
        for who, one_found, writes, taken_anyway in found:
            both.count[f"odd replies ({who})"] += 1
            if taken_anyway:
                took.append(True)
                continue
            expected, either, sure = wanted(case, writes)
            right = matches(one_found, expected, writes, sure)
            took.append(right and expected is not None)
            if right and case.says not in str(getattr(one_found, "message", one_found)):
                both.fail(f"{who}: {case.name!r} should say {case.says!r}, and it says {str(one_found)[:400]}")
            if right and expected is None and case.code and who.startswith("Blood") and command[:2] != STUB and (one_found.code, one_found.tries) != (case.code, 1):
                both.fail(f"{who}: {case.name!r} should be {case.code} after one try, and it gave {str(one_found)[:400]}")
            if case.strict and who.startswith("Python") and not matches(one_found, None, writes):
                both.fail(f"Python: {case.name!r} should be refused, and it gave {str(one_found)[:400]}")
            if not right and not (either and matches(one_found, None, writes)):
                shown = expected if isinstance(expected, str) else "an answer" if expected else "no answer"
                both.fail(f"{who}: {case.name!r} should give {shown}, and it gave {str(one_found)[:400]}")
        if isinstance(case.want, tuple):
            unclear.append((case.name, took))
    both.close()
    return both, unclear


CHUNKED = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
WAIT = b"HTTP/1.1 100 Continue\r\n\r\n"


def endless(start, more):
    """A reply that starts well and never ends. `more` is sent over and over."""
    body = more * (4_000 // len(more) + 1)
    return chunked(start, 1_000, ending=b"%x\r\n%b\r\n" % (len(body), body)), b"%x\r\n%b\r\n" % (len(body), body)


ENDLESS = {
    "rows": endless(SMALL[:SMALL.index("[2,null]")], b'[1,"12.50"],'),
    "a text": endless(one_value("text", "").split("]]")[0] + '"', b"abc"),
    "spaces after the answer": endless(SMALL, b" "),
    "an unknown field": endless(SMALL[:-1].replace(',"complete":true', ',"new":['), b"[1],"),
    "an error message": (endless('{"error":{"code":"no","message":"', b"abc")[0].replace(b"200 OK", b"400 No"), endless("", b"abc")[1]),
    "headers": (CHUNKED[:-2], b"X-New: abc\r\n" * 300),
    "waits": (WAIT, WAIT * 150),
}
GIVES_UP = ("headers", "waits")     # Both clients say that there are too many of these, long before their time is up.
ENDLESS_LIMIT = 0.5     # How long each client gets, in seconds.
A_LITTLE = {"read": 1.0, "write": 1.0, "read_each": 3.5}     # How much longer it can take. The time that an app spends on its rows doesn't count.
SENDS_FOR = 6.0         # When the server gives up, so a client that never looks at the time takes this long.


class EndlessServer:
    """Sends one of ENDLESS, for `select endless NAME`, as fast as the client takes it, until SENDS_FOR is over."""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.port, self.sent = self.listener.getsockname()[1], Counter()
        self.serving, self.taken_for = set(), []    # Who it's sending to now, and for how long each client has taken what it sent.
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            sock, _ = self.listener.accept()
            threading.Thread(target=self.serve, args=(sock,), daemon=True).start()

    def serve(self, sock):
        began = last = time.monotonic()
        until = began + SENDS_FOR
        self.serving.add(sock)
        try:
            with sock:
                held = b""
                while b"select endless " not in held or not held.endswith(b"}"):
                    piece = sock.recv(65_536)
                    if not piece:
                        return
                    held += piece
                kind = re.search(rb"select endless ([^\"]*)", held)[1].decode()
                first, more = ENDLESS[kind]
                named = b"\r\nHemolith-Request: " + re.search(rb"(?i)hemolith-request: *([^\r\n]*)", held)[1]
                sock.sendall(first if kind == "waits" else first.replace(b"\r\n", named + b"\r\n", 1))
                while last < until:
                    sock.sendall(more)
                    last = time.monotonic()
                    self.sent[kind] += 1
        except OSError:
            pass
        finally:
            self.taken_for.append(last - began)
            self.serving.discard(sock)

    def longest(self, since):
        """The longest that any client has gone on taking what it sent, leaving out the first `since`."""
        until = time.monotonic() + 1
        while self.serving and time.monotonic() < until:
            time.sleep(0.01)
        return math.inf if self.serving else max(self.taken_for[since:], default=0.0)


def check_endless(command, folder):
    """A server that never stops sending can't keep a client past its time limit."""
    server, failures, count = EndlessServer(), [], Counter()
    both = Both(server.port, "x", command, folder, total_ms=int(ENDLESS_LIMIT * 1000), time_limit_ms=300, extra_wait_ms=200, threads=1)
    both.python.timeout = ENDLESS_LIMIT
    for kind in ENDLESS:
        body = json.dumps({"database": "shop", "query": f"select endless {kind}"})
        for do in ("read", "read_each", "write"):
            for who in ("Python", "Blood"):
                # Each failure takes three goes, so five are enough to say.
                if who == "Python" and do == "read_each" or sum(f.startswith(who) for f in failures) >= 5:
                    continue
                count[f"replies that never end ({who})"] += 1
                # The machine can freeze for longer than this, so only the quickest of three has to be in time. It gets up to
                # ten if the server says that it stopped reading in time. Then something else held it up, such as new memory
                # that came late. A client that's slow over what it has already read is late every time.
                quickest, limit = math.inf, ENDLESS_LIMIT + A_LITTLE[do]
                for tried in range(1, 11):
                    started, before = time.monotonic(), len(server.taken_for)
                    try:
                        found = both.python.whole(body.encode(), writes=do == "write") if who == "Python" else both.blood.ask(do, body)
                    except (typed.Unsure, typed.NotRun, typed.Refused) as e:
                        found = e
                    if not matches(found, None, do == "write"):
                        failures.append(f"{who}: a {do} should have no answer when it gets {kind} without an end, and it gave {str(found)[:300]}")
                    quickest = min(quickest, time.monotonic() - started)
                    # The Blood client can stop sooner, because it only holds so much of an answer or a row. This one holds anything.
                    if quickest < ENDLESS_LIMIT * 0.9 and kind not in GIVES_UP and who == "Python":
                        failures.append(f"{who}: a {do} stopped after {quickest:.1f} s when it got {kind} without an end, so this checks nothing: {str(found)[:300]}")
                    if quickest < limit:
                        break
                    read_for = server.longest(before)
                    if tried == 10 or tried >= 3 and read_for >= limit:
                        failures.append(f"{who}: a {do} went on for {quickest:.1f} s when it got {kind} without an end, and its limit is {ENDLESS_LIMIT} s. It went on reading for {read_for:.1f} s")
                        break
    both.close()
    return failures + both.failures, count


class EarlyServer:
    """Refuses a big request half a second after its first bytes. Then it neither reads nor closes."""

    def __init__(self, named):
        self.named, self.held = named, []
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            sock, _ = self.listener.accept()
            self.held.append(sock)
            threading.Thread(target=self.serve, args=(sock,), daemon=True).start()

    def serve(self, sock):
        try:
            name = re.search(rb"(?i)hemolith-request: *([^\r\n]*)", sock.recv(65_536))
            if name is None:
                return
            time.sleep(0.5)
            sock.sendall(reply('{"error":{"code":"body_too_big","message":"No.","settled":true,"maybe_done":false}}', 413, *[b"Hemolith-Request: " + name[1]] * self.named))
        except OSError:
            pass


def check_early(command, folder):
    """A refusal can come while the client is still sending, and the server may never read the rest."""
    failures, count, total = [], Counter(), 6.0
    for named in (True, False):
        server = EarlyServer(named)
        both = Both(server.port, "x", command, folder, total_ms=int(total * 1000), time_limit_ms=5_000, extra_wait_ms=900, threads=1)
        both.python.timeout = total
        for do in ("read", "write") if named else ("write",):
            body = json.dumps({"database": "shop", "query": "select echo", "parameters": {"p": "x" * 8_000_000}})
            for who in ("Python", "Blood"):
                count[f"refusals before the end of a request ({who})"] += 1
                quickest = math.inf
                for _ in range(3):
                    started = time.monotonic()
                    try:
                        found = both.python.whole(body.encode(), writes=do == "write") if who == "Python" else both.blood.ask(do, body)
                    except (typed.Unsure, typed.NotRun, typed.Refused) as e:
                        found = e
                    quickest = min(quickest, time.monotonic() - started)
                    # Without a name, it says nothing about this write. The server never had all of it, so it can't have happened either.
                    if named:
                        right = matches(found, "body_too_big", do == "write")
                    else:
                        right = isinstance(found, typed.NotRun) if who == "Python" else found.outcome == "no_answer"
                    if not right:
                        failures.append(f"{who}: a {do} got an early refusal {'with' if named else 'without'} its name, and made this of it: {str(found)[:300]}")
                    if quickest < 4:
                        break
                else:
                    failures.append(f"{who}: a {do} went on for {quickest:.1f} s after an early refusal")
        both.close()
        failures += both.failures
        for sock in server.held:
            sock.close()
    return failures, count


def check_short_total(both, command, folder):
    """A total time that one try doesn't fit in has to be refused when the driver starts, by name."""
    driver = Driver(command, "127.0.0.1:1", "ann", "x", folder, total_ms=700)
    try:
        code = driver.process.wait(60)
    except subprocess.TimeoutExpired:
        code = 0
    why = driver.why()
    driver.close()
    both.count["settings that can't work"] += 1
    if not code or "total_ms" not in why:
        both.fail(f"The driver should refuse total_ms=700, and it gave {why[:300]}")


def check_ipv6(command, folder):
    """An IPv6 address has colons of its own, so it goes in brackets, in the driver's address and in the Host header."""
    failures = []
    for who in ("Python", "Blood"):
        server = OddServer([Case("an answer", reply(SMALL), SMALL_READ)], "::1")
        if who == "Python":
            client = Typed(server.port, "ann", "x", host="::1")
            found = client.ask("select case 0")
            client.close()
        else:
            driver = Driver(command, f"[::1]:{server.port}", "ann", "x", folder, tries=1)
            said = driver.ask("read", '{"database":"shop","query":"select case 0"}')
            found = said.answer if said.outcome == "worked" else said
            driver.close()
        if not matches(found, SMALL_READ) or server.hosts != {b"[::1]:%d" % server.port}:
            failures.append(f"{who} over IPv6 gave {str(found)[:300]}, and said it was asking {server.hosts}")
    return failures, Counter({"clients over IPv6": 2})


def check(stand_in, command, folder, only=None, seed=1):
    """Everything, or what `only` says. Gives the failures, how much was compared, and the replies that the page leaves open."""
    failures, count, unclear = [], Counter(), []
    if only in (None, "values", "shapes"):
        with Server(stand_in) as server:
            both = Both(server.port, server.passwords["ann"], command, folder)
            if only != "shapes":
                check_values(both, random.Random(seed))
                check_lossy_json(both)
                check_short_total(both, command, folder)
            if only != "values":
                check_shapes(both, random.Random(seed))
            both.close()
            failures += both.failures
            count += both.count
    if only in (None, "endless"):
        for part in (check_endless, check_early):
            found, checked = part(command, folder)
            failures += found
            count += checked
    if only not in ("values", "shapes", "endless"):
        both, unclear = check_odd_answers(command, folder, None if only == "odd" else only)
        failures += both.failures
        count += both.count
        if only in (None, "odd"):
            found, checked = check_ipv6(command, folder)
            failures += found
            count += checked
    return failures, count, unclear


# Mistakes in stub_driver.py, and which part has to notice each.
CAUGHT_BY = {"rounds": "values", "loses_places": "values", "empty_is_missing": "values", "sorts_json": "values", "short_answer": "odd", "ignores_http_end": "odd",
             "reads_a_change": "odd", "trusts_nameless": "odd", "forgets_time": "endless", "early_is_refusal": "endless", "deaf_while_sending": "endless"}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    parser.add_argument("--only", metavar="WORDS", help="`values`, `shapes`, `odd`, `endless`, or part of the name of an odd reply")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--mistakes", action="store_true", help="check that planted mistakes are noticed")
    options, started = parser.parse_args(), time.monotonic()
    if options.only and options.mistakes:
        parser.error("--only doesn't go with --mistakes")
    if options.only not in (None, "values", "shapes", "odd", "endless") and not any(options.only in case.name for case in cases()):
        parser.error(f"no odd reply has {options.only!r} in its name, and it isn't `values`, `shapes`, `odd` or `endless`")
    if options.mistakes:
        options.driver = "stub"
    with ready(options) as (stand_in, command, folder):
        if options.mistakes:
            missed = 0
            for mistake, only in CAUGHT_BY.items():
                failures, _, _ = check(stand_in, [*STUB, "--mistake", mistake], folder, only)
                # Only the driver has the mistake, so the client in typed.py has to come out clean.
                wrong = [f for f in failures if f.startswith("Python")]
                good = failures and not wrong
                missed += not good
                print(f"{'✓' if good else '✗'} {mistake}: {len(failures)} failures, such as {failures[0][:160] if failures else 'none'}", flush=True)
                for f in wrong[:5]:
                    print(f"    The client without the mistake failed too: {f[:400]}", flush=True)
            return 1 if missed else 0
        failures, count, unclear = check(stand_in, command, folder, options.only, options.seed)
    print("Checked: " + ", ".join(f"{n:,} {what}" for what, n in count.items()))
    if unclear:
        print("\nThe page doesn't settle these. Either is fine, as long as the value is right:")
        for name, (python, blood, by_row, python_writes, blood_writes) in unclear:
            print(f"  {name.removeprefix('unclear: ')}: Python {'takes' if python else 'refuses'} it, Blood {'takes' if blood else 'refuses'} it"
                  + ("" if blood == by_row else f", and by the row it {'takes' if by_row else 'refuses'} it")
                  + ("" if (python, blood) == (python_writes, blood_writes) else f". For a write, Python {'takes' if python_writes else 'refuses'} it and Blood {'takes' if blood_writes else 'refuses'} it"))
    for text in failures[:40]:
        print(f"\n✗ {text}")
    print(f"\n{len(failures)} failures in {time.monotonic() - started:.0f} s")
    return 1 if failures or not count else 0


if __name__ == "__main__":
    sys.exit(main())
