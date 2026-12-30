#!/usr/bin/env python3
"""Makes cases with expected answers for hemolith.value.

The answers come from Python's own whole numbers, fractions and dates. None of this calls Blood, and
the rules are written out again here from their description, so a mistake has to be made twice to be
missed.

    python3 make_cases.py                          rewrites ../generated_cases_tests.blood
    python3 make_cases.py --size 40 --out FILE     writes a bigger run to a plain file

To run the bigger file: HEMOLITH_VALUE_CASES=FILE blood test hemolith/value -k Python
"""

import argparse
import datetime
import functools
import json
import math
import os
import random
import re
import struct
import uuid
from fractions import Fraction

LIMIT = 2**96
I64_MIN, I64_MAX = -(2**63), 2**63 - 1
DAY = 86_400_000_000
EPOCH = datetime.date(1970, 1, 1).toordinal()
MIN_DATE, MAX_DATE = 1 - EPOCH, datetime.date.max.toordinal() - EPOCH
MIN_TS, MAX_TS = MIN_DATE * DAY, (MAX_DATE + 1) * DAY - 1


class Refused(Exception):
    pass


class Dec:
    """mantissa / 10**places"""

    def __init__(self, mantissa, places):
        self.m, self.p = mantissa, places

    def value(self):
        return Fraction(self.m, 10**self.p)


# ---- how a value is written in a case ----

def dec_text(d):
    digits = str(abs(d.m)).rjust(d.p + 1, "0")
    text = digits[: len(digits) - d.p] + ("." + digits[len(digits) - d.p :] if d.p else "")
    return ("-" if d.m < 0 else "") + text


def bits_of(x):
    return struct.unpack(">Q", struct.pack(">d", x))[0]


def date_text(days):
    return datetime.date.fromordinal(days + EPOCH).isoformat()


def time_text(us):
    s, f = divmod(us, 10**6)
    text = "%02d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60)
    return text + (("." + "%06d" % f).rstrip("0") if f else "")


def ts_text(us):
    days, rest = divmod(us, DAY)
    return date_text(days) + "T" + time_text(rest) + "Z"


def tok(v):
    """A value as one word. Values are (kind, python value)."""
    if v is None:
        return "-"
    kind, x = v
    if kind == "dec":
        return "dec:" + dec_text(x)
    if kind == "flt":
        return "flt:%016x" % bits_of(x)
    if kind == "txt":
        return "txt:" + x.encode().hex()
    if kind == "byt":
        return "byt:" + x.hex()
    if kind == "enum":
        return "enum:%d.%d" % x
    if kind == "ref":
        return "ref:%d.%s" % x
    if kind == "bool":
        return "bool:" + ("true" if x else "false")
    if kind == "date":
        return "date:" + date_text(x)
    if kind == "time":
        return "time:" + time_text(x)
    if kind == "ts":
        return "ts:" + ts_text(x)
    return "int:%d" % x


def answer(f):
    try:
        return tok(f())
    except Refused as e:
        return "!" + str(e)


# ---- the rules, written out again ----

def settle(m, p):
    """Drops trailing zeros until it fits, or says why it can't."""
    sign, m = (-1 if m < 0 else 1), abs(m)
    while p > 28 or m >= LIMIT:
        if p == 0 or m % 10:
            raise Refused("inexact" if p and m // 10**p < LIMIT else "overflow")
        m, p = m // 10, p - 1
    return Dec(sign * m, p)


def exact(value):
    """A fraction as a decimal with as few places as it needs."""
    if abs(value) >= LIMIT:
        raise Refused("overflow")
    for p in range(29):
        scaled = value * 10**p
        if scaled.denominator == 1:
            if abs(scaled) >= LIMIT:
                raise Refused("inexact")
            return Dec(int(scaled), p)
    raise Refused("inexact")


def rounded(value, places):
    scaled = abs(value) * 10**places
    whole = math.floor(scaled + Fraction(1, 2))
    # Never fewer places than were asked for.
    if whole >= LIMIT:
        raise Refused("overflow")
    return Dec(-whole if value < 0 else whole, places)


def check_float(x):
    if math.isinf(x) or math.isnan(x):
        raise Refused("overflow")
    return ("flt", x + 0.0 if x else 0.0)


def int_as_float(i):
    if int(float(i)) != i:
        raise Refused("inexact")
    return float(i)


def arithmetic(op, a, b):
    for v in (a, b):
        if v and v[0] not in ("int", "dec", "flt"):
            raise Refused("wrong_type")
    if a is None or b is None:
        return None
    ka, kb = a[0], b[0]
    if {ka, kb} == {"dec", "flt"}:
        raise Refused("wrong_type")
    if "flt" in (ka, kb):
        x = a[1] if ka == "flt" else int_as_float(a[1])
        y = b[1] if kb == "flt" else int_as_float(b[1])
        if op == "div" and y == 0:
            raise Refused("divide_by_zero")
        r = {"add": lambda: x + y, "sub": lambda: x - y, "mul": lambda: x * y, "div": lambda: x / y}[op]()
        if r == 0 and (op == "mul" and x and y or op == "div" and x):
            raise Refused("underflow")
        return check_float(r)
    if ka == kb == "int" and op != "div":
        r = {"add": a[1] + b[1], "sub": a[1] - b[1], "mul": a[1] * b[1]}[op]
        if not I64_MIN <= r <= I64_MAX:
            raise Refused("overflow")
        return ("int", r)
    x = a[1] if ka == "dec" else Dec(a[1], 0)
    y = b[1] if kb == "dec" else Dec(b[1], 0)
    if op == "mul":
        return ("dec", settle(x.m * y.m, x.p + y.p))
    if op == "div":
        if y.m == 0:
            raise Refused("divide_by_zero")
        return ("dec", exact(x.value() / y.value()))
    p = max(x.p, y.p)
    m = x.m * 10 ** (p - x.p) + (1 if op == "add" else -1) * y.m * 10 ** (p - y.p)
    return ("dec", settle(m, p))


def number(v):
    return v[1].value() if v[0] == "dec" else Fraction(v[1])


def plain(v):
    """A value as something Python already sorts the right way."""
    kind, x = v
    if kind in ("int", "dec", "flt"):
        return number(v)
    if kind == "txt":
        return x.encode()
    if kind == "ref":
        return (x[0], x[1].bytes)
    return x


def compare(a, b):
    if a is None or b is None:
        return "unknown"
    mixed = {a[0], b[0]}
    if len(mixed) == 2 and mixed not in ({"int", "dec"}, {"int", "flt"}):
        return "!wrong_type"
    if a[0] == "enum" and a[1][0] != b[1][0]:
        return "!wrong_type"
    x, y = plain(a), plain(b)
    return "less" if x < y else "greater" if x > y else "equal"


def to_type(v, t):
    """Turns a value into a field's type, exactly."""
    if v is None:
        return None
    kind, x = v
    want = t.split(":")[0]
    if want == "dec" and kind in ("int", "dec"):
        places = int(t.split(":")[1])
        scaled = number(v) * 10**places
        if scaled.denominator != 1:
            raise Refused("inexact")
        if abs(scaled) >= LIMIT:
            raise Refused("overflow")
        return ("dec", Dec(int(scaled), places))
    if want == "int" and kind == "dec":
        if number(v).denominator != 1:
            raise Refused("inexact")
        if not I64_MIN <= number(v) <= I64_MAX:
            raise Refused("overflow")
        return ("int", int(number(v)))
    if want == "flt" and kind == "int":
        return ("flt", int_as_float(x))
    if want != kind:
        raise Refused("wrong_type")
    if want == "enum" and x[0] != int(t.split(":")[1]):
        raise Refused("wrong_type")
    if want == "ref" and str(x[0]) not in t.split(":")[1].split(","):
        raise Refused("wrong_table")
    return v


def key_part(v, t, down):
    if v is None:
        return b"\x02"
    kind, x = v
    if kind == "int" or kind == "ts":
        body = struct.pack(">Q", x + 2**63)
    elif kind == "date":
        body = struct.pack(">I", x + 2**31)
    elif kind == "time":
        body = x.to_bytes(5, "big")
    elif kind == "bool":
        body = bytes([x])
    elif kind == "enum":
        body = struct.pack(">H", x[1])
    elif kind == "flt":
        raw = struct.pack(">d", x)
        body = bytes(b ^ 255 for b in raw) if x < 0 else bytes([raw[0] ^ 128]) + raw[1:]
    elif kind in ("txt", "byt"):
        raw = x.encode() if kind == "txt" else x
        body = raw.replace(b"\0", b"\0\xff") + b"\0\x01"
    elif kind == "ref":
        body = (struct.pack(">I", x[0]) if "," in t else b"") + x[1].bytes
    else:
        value = abs(x.value())
        if value == 0:
            body = b"\x80"
        else:
            power = 0
            while value >= 100:
                value, power = value / 100, power + 1
            while value < 1:
                value, power = value * 100, power - 1
            pairs = []
            while value:
                pairs.append(int(value))
                value = (value - int(value)) * 100
            body = bytes([0xA0 + power] + [2 * d + 1 for d in pairs[:-1]] + [2 * pairs[-1]])
            if x.m < 0:
                body = bytes(b ^ 255 for b in body)
    if down:
        body = bytes(b ^ 255 for b in body)
    return b"\x01" + body


def signed_bytes(x):
    n = 0
    while x and not -(1 << (8 * n - 1)) <= x < 1 << (8 * n - 1) if n else x:
        n += 1
    return x.to_bytes(n, "little", signed=True)


def unsigned_bytes(x):
    return x.to_bytes((x.bit_length() + 7) // 8, "little")


def varint(x):
    out = b""
    while x >= 128:
        out, x = out + bytes([x & 127 | 128]), x >> 7
    return out + bytes([x])


def row_bytes(version, types, values):
    data, ends, missing = b"", [], 0
    for i, (t, v) in enumerate(zip(types, values)):
        if v is None:
            missing |= 1 << i
        else:
            kind, x = to_type(v, t)
            if kind in ("int", "date", "time", "ts"):
                data += signed_bytes(x)
            elif kind == "dec":
                data += signed_bytes(x.m)
            elif kind == "bool":
                data += b"\x01" if x else b""
            elif kind == "enum":
                data += unsigned_bytes(x[1])
            elif kind == "flt":
                data += struct.pack("<d", x)
            elif kind == "txt":
                data += x.encode()
            elif kind == "byt":
                data += x
            else:
                data += x[1].bytes + (unsigned_bytes(x[0]) if "," in t else b"")
        ends.append(len(data))
    width = 0 if len(data) < 2**8 else 1 if len(data) < 2**16 else 2
    out = varint(version) + bytes([width | (4 if missing else 0)]) + varint(len(types))
    if missing:
        out += missing.to_bytes((len(types) + 7) // 8, "little")
    return out + b"".join(e.to_bytes(1 << width, "little") for e in ends) + data


# ---- reading text ----

NUMBER = re.compile(r"-?([0-9]+)(?:\.([0-9]+))?(?:[eE]([+-]?[0-9]+))?\Z")


def read(t, s):
    want = t.split(":")[0]
    if want == "int":
        if not re.match(r"-?[0-9]+\Z", s):
            raise Refused("bad_text")
        if not I64_MIN <= int(s) <= I64_MAX:
            raise Refused("overflow")
        return ("int", int(s))
    if want in ("dec", "flt"):
        m = NUMBER.match(s)
        if not m:
            raise Refused("bad_text")
        if want == "flt":
            x = float(s)
            if x == 0 and re.search("[1-9]", re.split("[eE]", s)[0]):
                raise Refused("underflow")
            return check_float(x)
        digits, power = m[1] + (m[2] or ""), int(m[3] or 0) - len(m[2] or "")
        if int(digits) == 0:
            value = Fraction(0)
        elif abs(power) > 5000:
            raise Refused("overflow" if power > 0 else "inexact")
        else:
            value = Fraction(int(digits)) * Fraction(10) ** power
        found = exact(-value if s[0] == "-" else value)
        # Keeps the places it was written with, as far as there's room.
        if t == "dec":
            while found.p < min(-power, 28) and abs(found.m) * 10 < LIMIT:
                found = Dec(found.m * 10, found.p + 1)
            return ("dec", found)
        return to_type(("dec", found), t)
    if want == "bool":
        if s not in ("true", "false"):
            raise Refused("bad_text")
        return ("bool", s == "true")
    if want == "byt":
        if not re.match(r"([0-9a-fA-F]{2})*\Z", s):
            raise Refused("bad_text")
        return ("byt", bytes.fromhex(s))
    if want == "ref":
        if not re.match(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z", s):
            raise Refused("bad_text")
        return ("ref", (int(t.split(":")[1]), uuid.UUID(s)))
    if want == "date":
        return ("date", read_date(s))
    if want == "time":
        return ("time", read_time(s))
    # With several things wrong, the one nearest the start is reported.
    days, rest = read_date(s[:10]), s[10:]
    if not rest:
        raise Refused("no_time_zone")
    m = re.match(r"[T ]([0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?)(.*)\Z", rest, re.S)
    if not m:
        raise Refused("bad_text")
    clock, zone = read_time(m[1]), m[2]
    if not zone:
        raise Refused("no_time_zone")
    offset = 0
    if zone != "Z":
        z = re.match(r"([+-])([0-9]{2})(?::?([0-9]{2}))?(.*)\Z", zone, re.S)
        if not z or z[4] and z[3] is None:
            raise Refused("bad_text")
        if int(z[2]) > 15 or int(z[3] or 0) > 59:
            raise Refused("out_of_range")
        if z[4]:
            raise Refused("bad_text")
        offset = (int(z[2]) * 60 + int(z[3] or 0)) * 60_000_000 * (-1 if z[1] == "-" else 1)
    moment = days * DAY + clock - offset
    if not MIN_TS <= moment <= MAX_TS:
        raise Refused("out_of_range")
    return ("ts", moment)


def read_date(s):
    if not re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z", s):
        raise Refused("bad_text")
    try:
        return datetime.date(int(s[:4]), int(s[5:7]), int(s[8:])).toordinal() - EPOCH
    except ValueError:
        raise Refused("out_of_range")


def read_time(s):
    m = re.match(r"([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]+))?)?(.*)\Z", s, re.S)
    # A colon or a point has to have digits after it. Anything else left over is looked at last,
    # because the problem nearest the start is the one that's reported.
    if not m or m[5][:1] == ":" and m[3] is None or m[5][:1] == "." and m[3] and m[4] is None:
        raise Refused("bad_text")
    fraction = (m[4] or "").ljust(6, "0")
    if fraction[6:].strip("0"):
        raise Refused("inexact")
    if int(m[1]) > 23 or int(m[2]) > 59 or int(m[3] or 0) > 59:
        raise Refused("out_of_range")
    if m[5]:
        raise Refused("bad_text")
    return ((int(m[1]) * 60 + int(m[2])) * 60 + int(m[3] or 0)) * 10**6 + int(fraction[:6])


def float_text(x):
    """Python's shortest text, laid out the way Blood does it."""
    return re.sub(r"e([+-])0*([0-9]+)", lambda m: "e" + m[1].strip("+") + m[2], repr(x))


# ---- picking values that are likely to be trouble ----

class Picker:
    def __init__(self, seed):
        self.r = random.Random(seed)

    def int(self):
        r = self.r
        edges = [0, 1, -1, 2, 5, 10, -10, 127, 128, -128, -129, 255, 256, 32767, 32768, 2**31, 2**32, 2**53, 2**53 + 1,
                 -(2**53) - 1, 2**62, I64_MAX, I64_MIN, I64_MAX - 1, I64_MIN + 1, 10**18]
        return r.choice([lambda: r.choice(edges), lambda: r.randint(-20, 20), lambda: r.randint(-(10**6), 10**6),
                         lambda: r.choice((1, -1)) * r.getrandbits(r.randint(1, 63))])()

    def mantissa(self):
        r = self.r
        edges = [0, 1, 9, 10, 99, 100, 101, 2**32 - 1, 2**32, 2**64 - 1, 2**64, 2**64 + 1, LIMIT - 1, LIMIT - 2, LIMIT // 2,
                 LIMIT // 10, LIMIT // 10 + 1, 10**28, 10**28 - 1, 10**27, 5**41, 2**95]
        m = r.choice([lambda: r.choice(edges), lambda: r.randint(0, 2000), lambda: r.getrandbits(r.randint(1, 96)),
                      lambda: r.randint(1, 999) * 10 ** r.randint(0, 26) % LIMIT, lambda: 2 ** r.randint(0, 95),
                      lambda: 5 ** r.randint(0, 41)])()
        return m * r.choice((1, 1, -1))

    def places(self):
        return self.r.choice([0, 1, 2, 2, 2, 3, 4, 27, 28, self.r.randint(0, 28)])

    def dec(self):
        return Dec(self.mantissa(), self.places())

    def flt(self):
        r = self.r
        edges = [0.0, 1.0, -1.0, 0.1, 0.5, 1.5, 5e-324, -5e-324, 2.2250738585072014e-308, 2.225073858507201e-308,
                 1.7976931348623157e308, -1.7976931348623157e308, 2.0**53, 2.0**53 + 2, 2.0**63, -(2.0**63), 1e16, 1e15, 1e-5, 1e-4,
                 9007199254740993.0, 1e22, 1e23]
        x = r.choice([lambda: r.choice(edges), lambda: r.uniform(-10, 10), lambda: float(r.randint(-1000, 1000)),
                      lambda: struct.unpack(">d", struct.pack(">Q", r.getrandbits(64)))[0],
                      lambda: math.ldexp(r.random(), r.randint(-1074, 1000))])()
        return x + 0.0 if math.isfinite(x) and x else 0.0

    def txt(self):
        r = self.r
        return "".join(r.choice(["a", "a", "b", "ab", "\0", "\0\0", "\x01", "\x02", "\xff", "Z", "é", "\ud7ff", "\ue000", "\uffff", "\U0001f600",
                                 "\U0010ffff"]) for _ in range(r.choice([0, 1, 1, 2, 3, 5])))

    def byt(self):
        r = self.r
        return bytes(r.choice([0, 0, 1, 2, 254, 255, 255, 97, r.getrandbits(8)]) for _ in range(r.choice([0, 1, 1, 2, 3, 6])))

    def days(self):
        r = self.r
        return r.choice([lambda: r.choice([MIN_DATE, MAX_DATE, 0, -1, 1, MIN_DATE + 1, MAX_DATE - 1]), lambda: r.randint(-400, 400),
                         lambda: r.randint(MIN_DATE, MAX_DATE)])()

    def micros(self):
        r = self.r
        return r.choice([lambda: r.choice([0, 1, DAY - 1, 10**6, 999999, 100000, 2**32, 2**32 - 1]), lambda: r.randrange(DAY),
                         lambda: r.randrange(86400) * 10**6])()

    def uuid(self):
        r = self.r
        return uuid.UUID(int=r.choice([0, 1, 2**64, 2**64 - 1, 2**128 - 1, r.getrandbits(128), r.getrandbits(128)]))

    def value(self, t, missing=0.15):
        r = self.r
        if r.random() < missing:
            return None
        kind, _, rest = t.partition(":")
        if kind == "dec":
            p = int(rest)
            return ("dec", Dec(self.mantissa(), p))
        if kind == "ts":
            return ("ts", max(MIN_TS, min(MAX_TS, self.days() * DAY + self.micros())))
        if kind == "enum":
            return ("enum", (int(rest), r.choice([0, 1, 2, 3, 255, 256, 65535])))
        if kind == "ref":
            return ("ref", (int(r.choice(rest.split(","))), self.uuid()))
        make = {"int": self.int, "flt": self.flt, "txt": self.txt, "byt": self.byt, "bool": lambda: r.random() < 0.5,
                "date": self.days, "time": self.micros}[kind]
        return (kind, make())

    def type(self):
        r = self.r
        return r.choice(["int", "dec:%d" % self.places(), "flt", "txt", "byt", "bool", "date", "time", "ts", "enum:7", "ref:4", "ref:4,9,300"])


def long_number(r):
    """About as many digits as a decimal can hold, on either side of the point."""
    whole = r.choice([str(LIMIT - 1), str(LIMIT), "9" * 29, str(r.getrandbits(r.randint(80, 98))), str(r.getrandbits(8))])
    return whole + "." + "0" * r.choice([0, 0, 1, 20, 27, 28, 30, 60]) + r.choice(["5", "1", "0", str(r.getrandbits(r.randint(1, 100)))])


def text_near(p, t):
    """Text that's right, nearly right, or wrong."""
    r = p.r
    kind = t.split(":")[0]
    if kind == "int":
        s = r.choice([str(p.int()), str(p.int() * 10), "0" * r.randint(1, 30) + str(abs(p.int())), str(I64_MAX + 1), str(I64_MIN - 1)])
    elif kind in ("dec", "flt"):
        s = r.choice([dec_text(p.dec()), dec_text(p.dec()) + "0" * r.randint(1, 40), "%de%d" % (p.int(), r.randint(-40, 40)),
                      dec_text(p.dec()) + "e%d" % r.randint(-30, 30), float_text(p.flt()), dec_text(p.dec()) + str(r.getrandbits(80)),
                      long_number(r), long_number(r), "0" * r.randint(1, 40) + dec_text(p.dec()).strip("-"), "%d.%0*d" % (p.int(), r.randint(1, 40), 0),
                      r.choice(["1e-999999999", "1e999999999", "0e999999999", "0e-999999999", "1e-28", "1e-29", "1e28", "1e29", "1e999", "1e-999",
                                "-0", "-0.00", "0.0", "1e308", "1.8e308", "2e-324", "3e-324", "1e99999999999999999999999", "nan", "inf", "-inf",
                                "Infinity", "0x1p3", ".5", "5.", "+5", "1_000", "1,5", "--1", "-", "", "e5", "1e", "1e+", "1.e5", "1e1.5",
                                "79228162514264337593543950335", "79228162514264337593543950336", "7.9228162514264337593543950335",
                                "7.9228162514264337593543950336", "0.00000000000000000000000000001", "1.0000000000000000000000000000000000001"])])
        if kind == "flt" and r.random() < 0.4:
            # Exactly half way between two floats, and just either side of it.
            x = abs(p.flt()) or 1.0
            y = math.nextafter(x, math.inf)
            if math.isfinite(y):
                half = (Fraction(x) + Fraction(y)) / 2
                n, d = half.numerator, half.denominator.bit_length() - 1
                digits = str(n * 5**d)
                s = digits + "e-%d" % d if r.random() < 0.5 else digits + r.choice("01") + "e-%d" % (d + 1)
    elif kind == "bool":
        s = r.choice(["true", "false", "TRUE", "t", "1", "", "true "])
    elif kind == "byt":
        s = r.choice([p.byt().hex(), p.byt().hex().upper(), "0", "0g", "\\x00", "abc"])
    elif kind == "ref":
        s = str(p.uuid())
        s = r.choice([s, s.upper(), s[:-1], s + "0", s.replace("-", ""), "{" + s + "}", s.replace("-", "_", 1), "g" + s[1:]])
    elif kind == "date":
        s = date_text(p.days())
    elif kind == "time":
        s = time_text(p.micros())
        s = r.choice([s, s[:5], s[:8], s[:8] + ".1234560", s[:8] + ".1234567", s[:8] + ".", s[:5] + ".5", "24:00", "24:00:00", "23:59:60", "12:60",
                      "9:30", "09:30:5", "09:30 PM"])
    else:
        s = date_text(p.days()) + r.choice("TTTT t") + r.choice([time_text(p.micros()), time_text(p.micros())[:5]])
        s += r.choice(["Z", "Z", "Z", "", "+10:00", "+1000", "+10", "-03:30", "-00:00", "+15:59", "-15:59", "+16:00", "+10:60", "z", " Z", "UTC", "+1",
                       "+10:0", "+10:00:00", "Z "])
        if r.random() < 0.05:
            s = s[:10]
    if kind in ("date", "ts") and r.random() < 0.3:
        bad = r.choice(["2023-02-29", "2024-02-29", "1900-02-29", "2000-02-29", "2026-04-31", "2026-13-01", "2026-00-10", "2026-01-00", "0000-01-01",
                        "2026-1-1", "26-01-01", "2026/01/01", "10000-01-01", "-001-01-01", "infinity"])
        s = bad + s[10:]
    if r.random() < 0.05 and s:
        i = r.randrange(len(s))
        s = s[:i] + r.choice(" -.:e0Z٣") + s[i + 1 :]
    return s


# In this order, `and` is the lower of the two and `or` is the higher.
TRUTHS = ["false", "unknown", "true"]

JSONS = [
    '{}', '[]', '1', '-0', '-1.5e+10', '"x"', 'null', 'true', ' [1, 2] ', '{"a":1,"a":2}', '"\\u00e9"', '"\\ud83d\\ude00"', '"\\\\ud800"',
    '12345678901234567890123456789.000', '"\\ud800"', '"\\udc00"', '"\\ud800\\ud800"', '"\\ud800x"', '"\\ud800\\n"', '"\\uD83D\\uDE00\\udE00"',
    '01', '1.', '.5', '+1', "'x'", '{a:1}', '[1,]', '{"a":1,}', '[1 2]', '"\t"', '"\\x"', '"\\u12"', 'nul', 'NaN', 'Infinity', '', ' ', '[', ']',
    '{"a"}', '[1]]', '1 1', '"a', '\ufeff1', '//x\n1', '[' * 128 + ']' * 128, '[' * 129 + ']' * 129, '{"a":' * 128 + '1' + '}' * 128,
    '{"a":' * 129 + '1' + '}' * 129, '"' + '[' * 300 + '"', '[' * 1000, '"\\', '"\\u', '"\\ud83d\\u', '"\\ud83d\\ude0"', '"\\ud83d"', '\x0b1', '\xa01',
]


def json_answer(s):
    """What our rules say about some JSON. Python is stricter about nothing here, and looser about
    surrogates, control characters, and the words NaN and Infinity."""
    depth = most = 0
    for part in re.findall(r'"(?:[^"\\]|\\.)*"|[\[\]{}]', s):
        if part in "[{":
            depth += 1
            most = max(most, depth)
        elif part in "]}":
            depth -= 1

    def refuse(word):
        raise ValueError(word)

    try:
        value = json.loads(s, parse_constant=refuse, object_pairs_hook=list)
    except RecursionError:
        return "!json_too_deep"
    except ValueError:
        return "!json_too_deep" if most > 128 else "!bad_json"
    if most > 128:
        return "!json_too_deep"
    if s.strip(" \t\r\n")[:1] not in '{["-0123456789tfn':
        return "!bad_json"
    if re.search("[\ud800-\udfff]", repr_all(value)):
        return "!bad_json"
    return "ok"


def repr_all(v):
    if isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)):
        return "\n".join(repr_all(x) for x in v)
    return ""


# ---- the cases ----

def hexed(s):
    return s.encode().hex() or "."


def cases(seed, size):
    p = Picker(seed)
    r = p.r
    out = []
    say = out.append
    any_type = lambda: r.choice(["int", "int", "dec:%d" % p.places(), "dec:%d" % p.places(), "flt", "flt", "txt", "bool", "date"])

    for _ in range(220 * size):
        op = r.choice(["add", "sub", "mul", "div"])
        kinds = r.choice([("int", "int"), ("dec", "dec"), ("dec", "dec"), ("int", "dec"), ("dec", "int"), ("flt", "flt"), ("int", "flt"), None])
        ta, tb = (any_type(), any_type()) if kinds is None else [k + (":%d" % p.places() if k == "dec" else "") for k in kinds]
        a, b = p.value(ta, 0.03), p.value(tb, 0.03)
        say("math %s %s %s = %s" % (op, tok(a), tok(b), answer(lambda: arithmetic(op, a, b))))
    for _ in range(60 * size):
        a, b, places = ("dec", p.dec()), ("dec", p.dec()), p.places()
        if r.random() < 0.3:
            # Exactly half of the last place, to see which way it goes.
            b = ("dec", Dec(1, 0))
            a = ("dec", Dec(r.choice((1, -1)) * (r.randint(0, 10**6) * 10 + 5), min(places + 1, 28)))

        def divide():
            if b[1].m == 0:
                raise Refused("divide_by_zero")
            return ("dec", rounded(a[1].value() / b[1].value(), places))

        say("round %d %s %s = %s" % (places, tok(a), tok(b), answer(divide)))
    for _ in range(150 * size):
        t = p.type()
        u = t if r.random() < 0.6 else r.choice(["int", "flt", "dec:%d" % p.places(), "dec:%d" % p.places(), p.type()])
        a, b = p.value(t, 0.05), p.value(u, 0.05)
        if r.random() < 0.3 and a and b and {t.split(":")[0], u.split(":")[0]} <= {"int", "dec", "flt"}:
            # The same number written another way, or one step to the side of it.
            n = number(a)
            if b[0] == "int" and n.denominator == 1 and I64_MIN < n < I64_MAX:
                b = ("int", int(n) + r.choice((-1, 0, 0, 1)))
            elif b[0] == "flt" and abs(n) < 10**300:
                b = ("flt", r.choice([float(n), math.nextafter(float(n), math.inf)]) + 0.0)
            elif b[0] == "dec" and (n * 10 ** b[1].p).denominator == 1 and abs(n * 10 ** b[1].p) + 1 < LIMIT:
                b = ("dec", Dec(int(n * 10 ** b[1].p) + r.choice((-1, 0, 0, 1)), b[1].p))
        say("compare %s %s = %s" % (tok(a), tok(b), compare(a, b)))
    for _ in range(80 * size):
        v, t = p.value(p.type(), 0.03), p.type()
        if r.random() < 0.6:
            v, t = p.value(r.choice(["int", "dec:%d" % p.places()]), 0), r.choice(["int", "flt", "dec:%d" % p.places()])
        say("fit %s %s = %s" % (t, tok(v), answer(lambda: to_type(v, t))))
    for _ in range(60 * size):
        x = p.value(r.choice(["int", "dec:%d" % p.places()]), 0)
        say("float %s = %s" % (tok(x), tok(("flt", float(number(x))))))
    for _ in range(260 * size):
        t = r.choice(["int", "dec", "dec:2", "dec:28", "flt", "flt", "date", "time", "ts", "ts", "ts", "bool", "byt", "ref:4"])
        s = text_near(p, t)
        say("read %s %s = %s" % (t, hexed(s), answer(lambda: read(t, s))))
    for a in TRUTHS:
        say("logic not %s = %s" % (a, TRUTHS[2 - TRUTHS.index(a)]))
        for b in TRUTHS:
            say("logic and %s %s = %s" % (a, b, TRUTHS[min(TRUTHS.index(a), TRUTHS.index(b))]))
            say("logic or %s %s = %s" % (a, b, TRUTHS[max(TRUTHS.index(a), TRUTHS.index(b))]))
    for s in JSONS:
        say("json %s = %s" % (hexed(s), json_answer(s)))
    for _ in range(60 * size):
        x = p.flt()
        say("show %s = %s" % (tok(("flt", x)), hexed(float_text(x))))

    # One field's key at a time, byte for byte.
    for _ in range(90 * size):
        t = p.type()
        v, down = p.value(t), r.random() < 0.5
        say("key %s %s %s = %s" % (t, "down" if down else "up", tok(v), key_part(v, t, down).hex()))
    # Several fields together, in the order Python sorts them.
    for _ in range(5 * size):
        types = [p.type() for _ in range(r.choice([1, 2, 2, 3]))]
        downs = [r.random() < 0.5 for _ in types]
        pools = [[p.value(t) for _ in range(r.choice([2, 4, 12]))] for t in types]
        rows = [[r.choice(pool) for pool in pools] for _ in range(16)]

        def order(a, b):
            for x, y, down in zip(a, b, downs):
                if x is None or y is None:
                    c = (x is None) - (y is None)
                else:
                    c = (plain(x) > plain(y)) - (plain(x) < plain(y))
                    c = -c if down else c
                if c:
                    return c
            return 0

        rows.sort(key=functools.cmp_to_key(order))
        say("sorted %s" % " ".join(t + ("/down" if d else "/up") for t, d in zip(types, downs)))
        for i, row in enumerate(rows):
            say("%s %s" % ("same" if i and order(rows[i - 1], row) == 0 else "next", " ".join(map(tok, row))))
    for _ in range(40 * size):
        n = r.choice([0, 1, 3, 8, 9, 20])
        types = [p.type() for _ in range(n)]
        values = [p.value(t, r.choice([0, 0.3])) for t in types]
        if n and r.random() < 0.2:
            types[0], values[0] = "txt", ("txt", "x" * r.choice([255, 256, 300]))
        version = r.choice([0, 1, 127, 128, 16384, 2**32 - 1])
        say("row %d %s = %s" % (version, " ".join(t + "=" + tok(v) for t, v in zip(types, values)) or ".",
                                row_bytes(version, types, values).hex()))

    # Totals. Blood adds each list up in several orders, and in parts that it then puts together.
    for _ in range(60 * size):
        t = r.choice(["int", "dec:2", "dec:28", "dec:0", "flt", "flt"])
        n = r.choice([0, 1, 2, 3, 5, 12])
        if t.startswith("dec") and r.random() < 0.5:
            values = [p.value("dec:%d" % p.places(), 0.1) for _ in range(n)]
        else:
            values = [p.value(t, 0.1) for _ in range(n)]
        if r.random() < 0.4:
            # Big values that cancel, so only what's left of the small ones can be right.
            values += [None if v is None else (v[0], Dec(-v[1].m, v[1].p) if v[0] == "dec" else -v[1] + 0) for v in values[1:]
                       if v is None or v[1] != I64_MIN]
            r.shuffle(values)
        if t == "flt" and r.random() < 0.3:
            step = r.randint(-1070, 900)
            values = [("flt", math.ldexp(r.choice((1.0, -1.0)) * r.randint(1, 2**53), step + r.randint(0, 60))) for _ in range(n)]
            values = [v for v in values if math.isfinite(v[1])]
        if r.random() < 0.1:
            values = [None] * n
        known = [v for v in values if v is not None]
        places = max([int((t + ":0").split(":")[1])] + [v[1].p for v in known if v[0] == "dec"])
        total = sum((number(v) for v in known), Fraction(0))

        def as_float(x):
            try:
                return ("flt", float(x) + 0.0)
            except OverflowError:
                raise Refused("overflow")

        def add_up():
            if values and not known:
                return None
            if t == "int":
                if not I64_MIN <= total <= I64_MAX:
                    raise Refused("overflow")
                return ("int", int(total))
            if t == "flt":
                try:
                    assert math.fsum(v[1] for v in known) == float(total)
                except OverflowError:
                    pass
                return as_float(total)
            return ("dec", settle(int(total * 10**places), places))

        def average():
            if not known:
                return None
            if t == "flt":
                whole = as_float(total)[1]
                if whole and not whole / len(known):
                    raise Refused("underflow")
                return ("flt", whole / len(known) + 0.0)
            return ("dec", exact(total / len(known)))

        listed = " ".join(map(tok, values)) or "."
        say("sum %s %s = %s" % (t, listed, answer(add_up)))
        say("average %s %s = %s" % (t, listed, answer(average)))
        if t != "flt":
            round_to = p.places()
            say("average/%d %s %s = %s" % (round_to, t, listed, answer(lambda: ("dec", rounded(total / len(known), round_to)) if known else None)))
        say("count %s %s = int:%d" % (t, listed, len(known)))
        if known:
            # Equal decimals can print differently. The one with the most places wins.
            most = lambda best: max((v for v in known if number(v) == best), key=lambda v: v[1].p if v[0] == "dec" else 0)
            say("min %s %s = %s" % (t, listed, tok(most(min(map(number, known))))))
            say("max %s %s = %s" % (t, listed, tok(most(max(map(number, known))))))
    return out


def every_date():
    """A checksum (FNV-1a) of every date there is, so all 3.6 million are checked without listing them."""
    h = 0xCBF29CE484222325
    step = datetime.timedelta(days=1)
    d = datetime.date.min
    while True:
        for b in d.isoformat().encode():
            h = (h ^ b) * 0x100000001B3 & 0xFFFFFFFFFFFFFFFF
        if d == datetime.date.max:
            return h
        d += step


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--seed", type=int, default=20261230)
    args.add_argument("--size", type=int, default=1)
    args.add_argument("--out")
    args = args.parse_args()
    lines = cases(args.seed, args.size)
    if args.out:
        with open(args.out, "w") as f:
            f.write("\n".join(lines) + "\n")
    else:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "generated_cases_tests.blood")
        with open(path, "w") as f:
            f.write("// Made by checks/make_cases.py. Don't edit it: change the script and run it again.\n")
            f.write("namespace hemolith.value\n\n")
            f.write("/// A checksum of every date from 0001-01-01 to 9999-12-31, as Python prints them.\n")
            f.write("priv const EVERY_DATE: u64 = 0x%016x\n\n" % every_date())
            f.write('priv const GENERATED: str = r#"' + "\n".join(lines) + '\n"#\n')
    print(len(lines), "lines")


if __name__ == "__main__":
    main()
