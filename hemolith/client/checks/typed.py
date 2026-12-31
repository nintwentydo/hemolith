"""A strict client that gives rows as Python values, for the checks in this folder.

It follows hemolith/wire/README.md and nothing else. It shares no code with Hemolith, so if both this and the
Blood library read an answer the same way, the page is right too.

    client = Typed(port, "ann", password)
    answer = client.ask("select echo", {"cost": Decimal("12.50")})
    answer.columns, answer.rows, answer.changed

    with client.open("select rows 100000") as answer:       # a piece at a time
        for row in answer:
            ...

One try ends in an answer, or in one of the four errors below. Nothing here sends a request twice.
"""

import base64
import codecs
import json
import math
import re
import secrets
import select
import socket
import struct
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock_time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "checks"))

import client as small  # noqa: E402

LONGEST_HEAD = 65_536
PIECE = 65_536


# --- How one try can end -----------------------------------------------------------------------------


class NotRun(Exception):
    """The server can't have had the whole request, so nothing happened."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Unsure(small.Incomplete):
    """All of the request was sent, and what came back wasn't a whole reply to it."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Refused(small.Refused):
    """The server said no. `settled` means that it's the answer for every copy of a write."""

    def __init__(self, status, error, retry_after=None):
        super().__init__(status, error)
        # A missing maybe_done counts as true. The two are never both true, and if they are, the careful one wins.
        self.message, self.retry_after = error["message"], retry_after
        self.settled = error.get("settled") is True and error.get("maybe_done") is False


class Bad(ValueError):
    """These bytes aren't what the format promises."""


class Short(Bad):
    """These bytes stop too soon."""


# --- Values ------------------------------------------------------------------------------------------


class Choice(str):
    """One of an enum's choices."""


class Loose(str):
    """Text that takes the type of whatever it meets in the query."""


class Json(str):
    """JSON, as the text it was sent as."""


class Vector(tuple):
    """32-bit floats. Python only has 64-bit ones, and each of these is the one with the same value."""


@dataclass(frozen=True)
class RowId:
    """A row. It has a table if it could be from several, and `hidden` says that this login can't see which one."""

    id: str
    table: str | None = None
    hidden: bool = False


@dataclass(frozen=True)
class Column:
    name: str
    type: str


@dataclass(frozen=True)
class Type:
    """A column's type: `list` has the types of its parts, `decimal` may have its places, and `vector` has its length."""

    name: str
    places: int | None = None
    parts: tuple = ()
    length: int = 0


PLAIN = ("int", "decimal", "float", "text", "enum", "boolean", "bytes", "json", "date", "time", "timestamp", "id", "table_and_id", "null")
WORD = re.compile(r"[a-z_]+")
PLACES = re.compile(r"\((0|[1-9][0-9]?)\)")
LENGTH = re.compile(r"\(([1-9][0-9]{0,4})\)")


def read_type(text):
    kind, at = type_at(text, 0, 0)
    if at != len(text):
        raise Bad(f"this client doesn't know the type {text!r}")
    return kind


def type_at(text, at, depth):
    word = WORD.match(text, at)
    if word is None or depth > 100:
        raise Bad(f"this client doesn't know the type {text!r}")
    name, at = word[0], word.end()
    if name == "decimal" and text.startswith("(", at):
        places = PLACES.match(text, at)
        if places is None:
            raise Bad(f"this client doesn't know the type {text!r}")
        return Type(name, int(places[1])), places.end()
    if name == "vector":
        length = LENGTH.match(text, at)
        if length is None or int(length[1]) > 16_000:
            raise Bad(f"this client doesn't know the type {text!r}")
        return Type(name, length=int(length[1])), length.end()
    if name == "list" and text.startswith("(", at):
        parts = []
        while not parts or text.startswith(", ", at):
            part, at = type_at(text, at + (2 if parts else 1), depth + 1)
            parts.append(part)
        if not text.startswith(")", at):
            raise Bad(f"this client doesn't know the type {text!r}")
        return Type(name, None, tuple(parts)), at + 1
    if name not in PLAIN:
        raise Bad(f"this client doesn't know the type {text!r}")
    return Type(name), at


WHOLE = re.compile(r"-?(?:0|[1-9][0-9]*)")
DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.([0-9]+))?")
HEX = re.compile(r"(?:[0-9a-f]{2})*")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# Python's own times keep six digits after the point and drop the rest without a word. Hemolith keeps six too, so more is an error.
TIME = re.compile(r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?")
ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
LARGEST_PLAIN = 2**53 - 1


def whole(text):
    n = int(text)
    if not -(2**63) <= n < 2**63:
        raise Bad(f"{text} doesn't fit in an int")
    return n


def read_int(scan):
    if scan.next() == '"':
        text = scan.string()
        if not WHOLE.fullmatch(text) or -LARGEST_PLAIN <= int(text) <= LARGEST_PLAIN:
            raise Bad(f"{text!r} isn't an int that has to be sent as text")
        return whole(text)
    text = scan.number()
    if not WHOLE.fullmatch(text) or text == "-0":
        raise Bad(f"{text} isn't an int")
    if not -LARGEST_PLAIN <= int(text) <= LARGEST_PLAIN:
        raise Bad(f"{text} is too big for a plain number")
    return whole(text)


def read_decimal(scan, places):
    text = scan.string()
    found = DECIMAL.fullmatch(text)
    if found is None or (places is not None and len(found[1] or "") != places):
        raise Bad(f"{text!r} isn't a decimal{f' with {places} places' if places is not None else ''}")
    value = Decimal(text)
    if value.is_zero() and value.is_signed():
        raise Bad(f"{text!r} has a sign, and Hemolith has only one zero")
    return value


def read_float(scan):
    text = scan.number()
    x = float(text)
    if math.isinf(x) or (x == 0 and (text.startswith("-") or re.match(r"0?[.0]*[1-9]", text))):
        raise Bad(f"{text} isn't a float that Hemolith sends")
    return x


def read_vector(scan, length):
    """Each number is read as a 64-bit float, and then rounded to a 32-bit one."""
    numbers = []
    for _ in scan.items():
        text = scan.number()
        try:
            numbers.append(struct.unpack("<f", struct.pack("<f", float(text)))[0])
        except OverflowError:
            raise Bad(f"{text} is too big for a 32-bit float") from None
        if math.isinf(numbers[-1]):     # It's too big for a 64-bit one too, and then nothing overflows.
            raise Bad(f"{text} is too big for a 32-bit float")
        if numbers[-1] == 0 and text.startswith("-"):
            raise Bad(f"{text} has a sign, and Hemolith has only one zero")
    if len(numbers) != length:
        raise Bad(f"a vector has {len(numbers)} numbers, and its type says {length}")
    return Vector(numbers)


def matching(scan, pattern, make, what):
    text = scan.string()
    if not pattern.fullmatch(text):
        raise Bad(f"{text!r} isn't {what}")
    try:
        return make(text)
    except ValueError:
        raise Bad(f"{text!r} isn't {what}") from None


def read_table_and_id(scan):
    found = {}
    for name in scan.members():
        if name == "table" and scan.next() == "n":
            found[name] = scan.word("null")
        else:
            found[name] = scan.string() if name in ("table", "id") else scan.skip()
    if found.get("table", "") == "" or not ID.fullmatch(found.get("id", "")):
        raise Bad("a table_and_id needs both of them")
    return RowId(found["id"], found["table"], hidden=found["table"] is None)


def read_list(scan, parts):
    items = []
    for _ in scan.items():
        if len(parts) == 1:
            items.append(read_value(scan, parts[0]))
        else:
            items.append(tuple(read_values(scan, parts)))
    return items


def read_values(scan, types):
    """One value for each type, inside `[` and `]`."""
    scan.take("[")
    values = []
    for i, kind in enumerate(types):
        if i:
            scan.take(",")
        values.append(read_value(scan, kind))
    scan.take("]")
    return values


def read_value(scan, kind):
    name = kind.name
    if name == "json":
        # A saved JSON `null` and a missing value look the same in an answer.
        text = scan.skip()
        return None if text == "null" else Json(text)
    if scan.next() == "n":
        scan.word("null")
        return None
    if name == "int":
        return read_int(scan)
    if name == "text":
        return scan.string()
    if name == "enum":
        return Choice(scan.string())
    if name == "decimal":
        return read_decimal(scan, kind.places)
    if name == "float":
        return read_float(scan)
    if name == "vector":
        return read_vector(scan, kind.length)
    if name == "boolean":
        if scan.next() == "t":
            scan.word("true")
            return True
        scan.word("false")
        return False
    if name == "bytes":
        return matching(scan, HEX, bytes.fromhex, "bytes in hex")
    if name == "date":
        return matching(scan, DATE, date.fromisoformat, "a date")
    if name == "time":
        return matching(scan, TIME, clock_time.fromisoformat, "a time")
    if name == "timestamp":
        return matching(scan, MOMENT, lambda text: datetime.fromisoformat(text), "a timestamp in UTC")
    if name == "id":
        return RowId(matching(scan, ID, str, "an ID"))
    if name == "table_and_id":
        return read_table_and_id(scan)
    if name == "list":
        return read_list(scan, kind.parts)
    raise Bad("a column of type null can only hold null")


MOMENT = re.compile(DATE.pattern + "T" + TIME.pattern + "Z")


def point(when):
    """A time with a fraction only if it needs one."""
    text = when.strftime("%H:%M:%S")
    return text + (f".{when.microsecond:06}".rstrip("0") if when.microsecond else "")


def write_value(value, kind):
    """A value in the form an answer has it in."""
    if value is None:
        return "null"
    name = kind.name
    if name == "json":
        return str(value)
    if name == "list":
        one = len(kind.parts) == 1
        return "[" + ",".join(write_value(v, kind.parts[0]) if one else write_row(v, kind.parts) for v in value) + "]"
    if name == "boolean":
        return "true" if value else "false"
    if name == "int":
        return str(value) if abs(value) <= LARGEST_PLAIN else f'"{value}"'
    if name == "float":
        return repr(value).removesuffix(".0")
    if name == "vector":
        return json.dumps(value)
    if name == "decimal":
        return f'"{value:f}"'
    if name == "bytes":
        return f'"{value.hex()}"'
    if name == "date":
        return f'"{value.isoformat()}"'
    if name == "time":
        return f'"{point(value)}"'
    if name == "timestamp":
        value = value.astimezone(timezone.utc)
        return f'"{value.date().isoformat()}T{point(value)}Z"'
    if name == "id":
        return json.dumps(value.id)
    if name == "table_and_id":
        return json.dumps({"table": value.table, "id": value.id})
    return json.dumps(value, ensure_ascii=False)


def write_row(values, types):
    return "[" + ",".join(write_value(v, t) for v, t in zip(values, types, strict=True)) + "]"


def write_answer(answer):
    """A whole answer, in the server's own format."""
    text = "{"
    if answer.columns is not None:
        types = [read_type(c.type) for c in answer.columns]
        text += '"columns":' + json.dumps([{"name": c.name, "type": c.type} for c in answer.columns], ensure_ascii=False)
        text += ',"rows":[' + ",".join(write_row(row, types) for row in answer.rows) + "],"
    return text + f'"changed":{answer.changed},"complete":true}}'


def parameter(value):
    """A Python value as JSON text for `parameters`. Everything but None, True, False and a vector says its type."""
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, int):
        return str(whole(str(value)))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise Bad(f"{value} isn't a number Hemolith can hold")
        return f'{{"decimal":"{value:f}"}}'
    if isinstance(value, float):
        if not math.isfinite(value):
            raise Bad(f"{value} isn't a number Hemolith can hold")
        return f'{{"float":{value!r}}}'
    if isinstance(value, Loose):
        return json.dumps(value)
    if isinstance(value, Json):
        return f'{{"json":{value}}}'
    if isinstance(value, Choice):
        return f'{{"enum":{json.dumps(value)}}}'
    if isinstance(value, str):
        return f'{{"text":{json.dumps(value)}}}'
    if isinstance(value, bytes):
        return f'{{"bytes":"{value.hex()}"}}'
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise Bad("a timestamp needs a time zone")
        return f'{{"timestamp":"{value.isoformat()}"}}'
    if isinstance(value, date):
        return f'{{"date":"{value.isoformat()}"}}'
    if isinstance(value, clock_time):
        return f'{{"time":"{value.isoformat()}"}}'
    if isinstance(value, Vector):
        return json.dumps(json.dumps(value))        # As text, which takes its type from the field it meets.
    if isinstance(value, RowId):
        if value.hidden:
            raise Bad("a reference to a hidden table can't be sent, because it has to name its table")
        return json.dumps({"id": value.id} if value.table is None else {"table": value.table, "id": value.id})
    raise TypeError(f"{type(value).__name__} isn't a kind of parameter")


def request(database, query, parameters=None, **more):
    """The bytes of a request. `parameters` holds Python values."""
    text = f'{{"database":{json.dumps(database)},"query":{json.dumps(query)}'
    if parameters:
        text += ',"parameters":{' + ",".join(f"{json.dumps(k)}:{parameter(v)}" for k, v in parameters.items()) + "}"
    return (text + "".join(f",{json.dumps(k)}:{json.dumps(v)}" for k, v in more.items()) + "}").encode()


# --- Reading JSON a piece at a time ------------------------------------------------------------------

SPACE = re.compile(r"[ \t\n\r]*+")
HALF = re.compile(r"\\u[dD][89a-fA-F]")          # It may be half of a pair, or a good pair.
STRING = re.compile(r'"(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+"')
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?(?:[eE][+-]?[0-9]++)?")
DEEPEST = 1_000


class Scanner:
    """Reads JSON in order. `pieces` gives more text, so a big answer is never all here at once."""

    def __init__(self, pieces, halves=False):
        self.pieces, self.text, self.at, self.ended = iter(pieces), "", 0, False
        self.halves = halves        # Whether text can have half of a character pair in it.

    def more(self):
        """Gets at least as much again as there is now, so a long value isn't looked through too often."""
        wanted = max(1, len(self.text) - self.at)
        found = []
        while wanted > 0 and not self.ended:
            piece = next(self.pieces, None)
            if piece is None:
                self.ended = True
            else:
                found.append(piece)
                wanted -= len(piece)
        self.text += "".join(found)
        return bool(found)

    def forget(self):
        """Lets go of what's been read. Only call it where nobody is still holding a place in the text."""
        if self.at > PIECE:
            self.text, self.at = self.text[self.at:], 0

    def next(self):
        """The next character that isn't a space, still unread."""
        while True:
            self.at = SPACE.match(self.text, self.at).end()
            if self.at < len(self.text):
                return self.text[self.at]
            if not self.more():
                raise Short("it stops too soon")

    def take(self, character):
        if self.next() != character:
            raise Bad(f"expected {character!r}")
        self.at += 1

    def word(self, word):
        self.next()
        while len(self.text) - self.at < len(word) and self.more():
            pass
        if not self.text.startswith(word, self.at):
            raise (Short if word.startswith(self.text[self.at:]) else Bad)(f"expected {word}")
        self.at += len(word)

    def raw_string(self):
        if self.next() != '"':
            raise Bad(f"expected text")
        while True:
            found = STRING.match(self.text, self.at)
            if found:
                self.at = found.end()
                if not self.halves and HALF.search(found[0]) and any("\ud800" <= c <= "\udfff" for c in json.loads(found[0])):
                    raise Bad("half of a character")
                return found[0]
            if not self.more():
                raise Short("this text never ends, or has something in it that JSON doesn't allow")

    def string(self):
        raw = self.raw_string()
        return json.loads(raw) if "\\" in raw else raw[1:-1]

    def number(self):
        self.next()
        while True:
            found = NUMBER.match(self.text, self.at)
            if (found is None or found.end() >= len(self.text) - 2) and self.more():
                continue
            if found is None:
                raise Bad(f"expected a number")
            self.at = found.end()
            return found[0]

    def items(self):
        """Stops at each item of a list, for the caller to read."""
        self.take("[")
        if self.next() == "]":
            self.at += 1
            return
        while True:
            yield
            if self.next() == "]":
                self.at += 1
                return
            self.take(",")

    def members(self):
        """Gives each name in an object, for the caller to read its value. A name can only be there once."""
        self.take("{")
        if self.next() == "}":
            self.at += 1
            return
        seen = set()
        while True:
            name = self.string()
            if name in seen:
                raise Bad(f"{name!r} is there twice")
            seen.add(name)
            self.take(":")
            yield name
            if self.next() == "}":
                self.at += 1
                return
            self.take(",")

    def skip(self):
        """Reads any value and gives back its text, untouched. It has to be good JSON."""
        self.next()
        start, closes = self.at, []
        while True:
            c = self.next()
            if c in "[{" and len(closes) < DEEPEST:
                self.at += 1
                closes.append("]" if c == "[" else "}")
                if self.next() != closes[-1]:
                    if c == "{":
                        self.raw_string()
                        self.take(":")
                    continue
            elif c == '"':
                self.raw_string()
            elif c in "tfn":
                self.word({"t": "true", "f": "false", "n": "null"}[c])
            else:
                self.number()
            while closes and self.next() == closes[-1]:
                self.at += 1
                closes.pop()
            if not closes:
                return self.text[start:self.at]
            self.take(",")
            if closes[-1] == "}":
                self.raw_string()
                self.take(":")

    def end(self):
        """Nothing but spaces can be left. Reading to here also reaches HTTP's own ending."""
        while True:
            self.at = SPACE.match(self.text, self.at).end()
            if self.at < len(self.text):
                raise Bad("there's more after the end")
            self.text, self.at = "", 0
            if not self.more():
                return


def members_of(text, halves=False):
    """The text of each member of a JSON object, by name."""
    scanner = Scanner([text], halves)
    found = {name: scanner.skip() for name in scanner.members()}
    scanner.end()
    return found


# --- Answers -----------------------------------------------------------------------------------------


class RowsThenError(Exception):
    """The server gave up part way, and said why."""

    def __init__(self, error):
        self.error = error


class Answer:
    """An answer, a row at a time. `changed` and `complete` are only right once the rows have run out."""

    def __init__(self, pieces, checks_http_end=True):
        self.json, self.columns, self.changed, self.complete, self.given = Scanner(pieces), None, None, False, 0
        self.checks_http_end = checks_http_end
        self.rows, self.fields = None, self.json.members()
        self.waiting = self.next_field()

    def next_field(self):
        """Reads up to the rows, or up to the end. True if there are rows to read."""
        for name in self.fields:
            if self.complete:
                raise Bad(f"{name!r} comes after complete")
            if name == "error":
                error = read_error(self.json)
                self.json.take("}")
                self.nothing_follows()
                raise RowsThenError(error)
            if self.columns is not None and self.rows is None and name != "rows" and name in KNOWN:
                raise Bad("there are columns and no rows")
            if name == "columns":
                self.in_order(self.rows is None and self.changed is None, name)
                self.columns = read_columns(self.json)
                self.types = [read_type(c.type) for c in self.columns]
            elif name == "rows":
                self.in_order(self.columns is not None and self.changed is None, name)
                self.rows = self.json.items()
                return True
            elif name == "changed":
                self.changed = read_int(self.json)
                if self.changed < 0:
                    raise Bad("changed is less than 0")
            elif name == "complete":
                self.in_order(self.changed is not None, name)
                self.json.word("true")
                self.complete = True
            else:
                self.json.skip()
        if not self.complete:
            raise Bad("it never says that it's complete")
        if self.checks_http_end:
            self.json.end()
        else:
            self.nothing_follows()
        return False

    def nothing_follows(self):
        """After an error the connection closes without HTTP's own ending, so that's the one place where it isn't missed."""
        try:
            self.json.end()
        except Unsure:
            pass

    def in_order(self, is_right, name):
        if not is_right:
            raise Bad(f"{name!r} is in the wrong place")

    def __iter__(self):
        while self.waiting:
            for _ in self.rows:
                self.json.next()
                start = self.json.at
                row = tuple(read_values(self.json, self.types))
                self.text = self.json.text[start:self.json.at]      # The row as the server wrote it.
                self.given += 1
                yield row
                self.json.forget()
            self.waiting = self.next_field()


KNOWN = ("columns", "rows", "changed", "complete", "error")


def read_columns(scanner):
    columns = []
    for _ in scanner.items():
        found = {}
        for name in scanner.members():
            found[name] = scanner.string() if name in ("name", "type") else scanner.skip()
        if "name" not in found or "type" not in found:
            raise Bad("a column needs a name and a type")
        columns.append(Column(found["name"], found["type"]))
    return columns


def read_error(scanner):
    """The inside of `error`: its code, its message, and whatever else it says."""
    found = {}
    for name in scanner.members():
        found[name] = scanner.string() if name in ("code", "message") else json.loads(scanner.skip())
    if "code" not in found or "message" not in found:
        raise Bad("an error needs a code and a message")
    if not found["code"]:
        raise Bad("an error's code can't be empty")
    if any(not isinstance(found.get(mark, False), bool) for mark in ("settled", "maybe_done")):
        raise Bad("an error's marks have to be true or false")
    return found


@dataclass
class Whole:
    """A whole answer. `columns` and `rows` are None if it ended in a change."""

    columns: list | None
    rows: list | None
    changed: int


def read_answer(text):
    """A whole answer from text, all at once."""
    answer = Answer([text])
    rows = list(answer)
    return Whole(answer.columns, rows if answer.columns is not None else None, answer.changed)


# --- Users, roles and databases ------------------------------------------------------------------------


# What comes back from each action, apart from `complete`. A password only does if none was sent.
GIVES = {
    "create_user": "password", "replace_password": "password", "remove_user": "removed", "give_role": None, "take_role": None,
    "allow_handing_out": None, "stop_handing_out": "taken_from", "create_role": None, "remove_role": None, "grant": None,
    "revoke": "still_allowed_by", "create_database": None, "remove_database": None,
    "list_users": "users", "list_roles": "roles", "list_databases": "databases",
}
WIRE = Path(__file__).resolve().parents[2] / "wire" / "README.md"
# The page has a table of every code. Any other one could be anything, even a password that was sent back.
CODES = set(re.findall(r"^\| [45]\d\d \| `([a-z0-9_]+)` \|", WIRE.read_text(), re.M))
# These go away by themselves.
SOON = set(re.findall(r"^\| [45]\d\d \| `([a-z0-9_]+)` \|.*\| soon \|$", WIRE.read_text(), re.M))
# With these, sending it again tells nothing, so nobody knows. The page marks them "look first".
LOOK_FIRST = set(re.findall(r"^\| [45]\d\d \| `([a-z0-9_]+)` \|.*\| look first \|$", WIRE.read_text(), re.M))


def is_name(value):
    return isinstance(value, str) and 1 <= len(value.encode()) <= 128


def are_names(value):
    return isinstance(value, list) and all(map(is_name, value)) and len(set(value)) == len(value)


def is_permission(value):
    if not isinstance(value, dict) or not isinstance(value.get("allow"), str):
        return False
    parts, allows = set(value) - {"allow"}, value["allow"]
    good = {"structure": [{"database"}], "export": [{"database"}, {"all_databases"}]}.get(allows, [{"database", "table"}, {"database", "all_tables"}])
    return (allows in ("read", "add", "change", "delete", "structure", "export") and parts in good
            and all(value[p] is True if p.startswith("all_") else is_name(value[p]) for p in parts))


def is_user(value):
    if not isinstance(value, dict) or not set(value) <= {"name", "kind", "roles", "hands_out", "made_by"}:
        return False
    return (is_name(value.get("name")) and value.get("kind") in ("ordinary", "manager", "admin") and are_names(value.get("roles"))
            and ("hands_out" in value) == (value["kind"] == "manager") and are_names(value.get("hands_out", [])) and is_name(value.get("made_by", "x")))


def is_role(value):
    return isinstance(value, dict) and set(value) <= {"name", "permissions"} and is_name(value.get("name")) and is_permissions(value.get("permissions", []))


def is_permissions(value):
    return isinstance(value, list) and all(map(is_permission, value))


def fits(field, value, asked):
    """Whether this can be what came back from that request."""
    if field == "password":
        return isinstance(value, str) and re.fullmatch("[!-~]{20,1024}", value) is not None
    if field == "removed":
        return are_names(value) and asked["user"] in value
    if field == "still_allowed_by":
        return is_permissions(value)
    if field in ("users", "roles"):
        return isinstance(value, list) and all(map(is_user if field == "users" else is_role, value)) and are_names([v["name"] for v in value])
    return are_names(value)     # taken_from and databases


class Managed:
    """What came back from /manage. Nothing in it is repeated in an error, because it could be a password."""

    columns, changed = [], 0        # It's never the answer to a query.

    def __init__(self, pieces, asked, any_password=False):
        scanner, self.found, whole = Scanner(pieces), {}, False
        wanted = None if "password" in asked and GIVES[asked["action"]] == "password" else GIVES[asked["action"]]
        for name in scanner.members():
            if whole:
                raise Bad("something comes after complete")
            if name == "complete":
                scanner.word("true")
                whole = True
            elif name in GIVES.values() or name == "error":
                self.found[name] = json.loads(scanner.skip())
            else:
                scanner.skip()      # A later version may say more.
        scanner.end()
        if not whole:
            raise Bad("it never says that it's complete")
        if list(self.found) != ([wanted] if wanted else []) or wanted and not fits(wanted, self.found[wanted], asked) and not (wanted == "password" and any_password):
            raise Bad("it's the answer to something else")


# --- HTTP --------------------------------------------------------------------------------------------


STATUS = re.compile(rb"HTTP/1\.([01]) ([1-5][0-9]{2})(?: [^\r\n]*)?")
HEADER = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*([^\r\n\x00]*?)[ \t]*")
SIZE = re.compile(rb"([0-9a-fA-F]{1,15})[ \t]*(?:;[^\r\n]*)?")


class Connection:
    """One TCP connection, with a deadline on every wait."""

    def __init__(self, host, port, until):
        self.until, self.held, self.usable, self.last_piece = until, b"", False, b""
        self.listens = self.watches_time = True
        try:
            self.socket = socket.create_connection((host, port), timeout=self.left(NotRun))
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            raise NotRun("no_connection", f"Couldn't connect to the server: {e.strerror or e}") from None

    def left(self, kind=Unsure):
        seconds = self.until - time.monotonic()
        if seconds <= 0:
            raise kind("no_reply_in_time", "There was no reply in time")
        return seconds

    def is_quiet(self):
        """Whether it's still open with nothing to read. Anything waiting before a request is sent isn't a reply to it."""
        return self.usable and not self.held and not select.select([self.socket], [], [], 0)[0]

    def send(self, data):
        """How many bytes went, and what stopped it."""
        sent = 0
        try:
            self.socket.setblocking(False)
            while sent < len(data):
                # The server can answer and stop reading, so it has to notice a reply while it waits for room to send.
                answered, has_room, _ = select.select([self.socket] if sent and self.listens else [], [self.socket], [], self.left(NotRun))
                if answered:
                    return sent, "the server answered, or left, before it had all of it"
                if has_room:
                    try:
                        sent += self.socket.send(memoryview(data)[sent:sent + PIECE])
                    except BlockingIOError:
                        pass
        except (OSError, NotRun) as e:
            return sent, e
        return sent, None

    def receive(self):
        """The next bytes, or nothing at the end."""
        try:
            self.socket.settimeout(self.left() if self.watches_time else max(0.01, self.until - time.monotonic()))
            self.last_piece = self.socket.recv(PIECE)
            return self.last_piece
        except TimeoutError:
            raise Unsure("no_reply_in_time", "There was no reply in time") from None
        except OSError as e:
            raise Unsure("lost_connection", f"The connection was lost: {e.strerror or e}") from None

    def fill(self, why):
        more = self.receive()
        if not more:
            raise Unsure("lost_connection", f"The connection closed {why}")
        self.held += more

    def line(self, why):
        while b"\r\n" not in self.held:
            if len(self.held) > LONGEST_HEAD:
                raise Bad("a line that never ends")
            self.fill(why)
        line, _, self.held = self.held.partition(b"\r\n")
        return line

    def exactly(self, length, why):
        """Gives `length` bytes in pieces."""
        while length:
            if not self.held:
                self.fill(why)
            piece, self.held = self.held[:length], self.held[length:]
            length -= len(piece)
            yield piece

    def head(self):
        """The status and headers of the next reply, past any that only say to wait."""
        for _ in range(10):
            found = STATUS.fullmatch(self.line("before a reply"))
            if found is None:
                raise Bad("this isn't an HTTP reply")
            status, headers, length = int(found[2]), {}, 0
            while line := self.line("part way through the headers"):
                header, length = HEADER.fullmatch(line), length + len(line)
                if header is None or length > LONGEST_HEAD:
                    raise Bad("a header that isn't one")
                headers.setdefault(header[1].decode().lower(), []).append(header[2].decode("latin-1"))
            if found[1] == b"0":
                headers.setdefault("connection", []).append("close")
            if status >= 200:
                return status, headers
            if status == 101:
                break
        raise Bad("a reply that isn't one")

    def body(self, headers):
        """The body in pieces, up to HTTP's own ending. Running out of pieces means it was whole."""
        lengths, codings = headers.get("content-length", []), headers.get("transfer-encoding", [])
        if codings:
            if [c.lower() for c in codings] != ["chunked"] or lengths:
                raise Bad("the reply says its length in a way that can't be trusted")
            why = "part way through the body"
            while True:
                size = SIZE.fullmatch(self.line(why))
                if size is None:
                    raise Bad("a chunk without a length")
                if not int(size[1], 16):
                    break
                yield from self.exactly(int(size[1], 16), why)
                if self.line(why):
                    raise Bad("a chunk that's longer than it says")
            while self.line(why):
                pass
        elif len(set(lengths)) == 1 and re.fullmatch("[0-9]{1,18}", lengths[0]):
            yield from self.exactly(int(lengths[0]), "part way through the body")
        else:
            raise Bad("the reply doesn't say how long it is")

    def close(self):
        self.usable = False
        self.socket.close()


def text_of(pieces):
    """Pieces of UTF-8 as text. A character can be split between two pieces."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        for piece in pieces:
            yield decoder.decode(piece)
        yield decoder.decode(b"", True)
    except UnicodeDecodeError:
        raise Bad("it isn't UTF-8") from None


class Typed(small.Client):
    """One connection at a time, and one try for each request. It opens again after anything that wasn't clean."""

    checks_reply = True         # stub_driver.py turns these off to be wrong on purpose.
    checks_leftovers = True
    closes_half_sent = True
    needs_name = True
    checks_http_end = True
    checks_change = True
    listens_as_it_sends = True
    watches_time = True
    trusts_500 = any_password = keeps_for_changes = False

    def __init__(self, port, name, password, timeout=15, host="127.0.0.1", database="shop"):
        super().__init__(port, name, password, timeout)
        host = host.removeprefix("[").removesuffix("]")
        self.last = None            # The last connection, for whoever has to find out what went wrong.
        self.host, self.port, self.timeout, self.database, self.open_now = host, port, timeout, database, None

    def ask(self, query, parameters=None, **more):
        """A whole answer, with Python values in and out."""
        return self.whole(request(self.database, query, parameters, **more))

    def whole(self, body, path="/query", until=None, writes=None):
        with self.start(body, path, until, writes) as answer:
            rows = list(answer)
        return Whole(answer.columns, rows if answer.columns is not None else None, answer.changed)

    def manage(self, action, **fields):
        """What came back from /manage, without its `complete`. A change is only ever sent once.

        After Unsure, nobody knows whether a change happened, and there's nothing to ask about it with. Look at the lists."""
        return Managing(self, {"action": action, **fields}, time.monotonic() + self.timeout).answer.found

    def open(self, query, parameters=None, **more):
        """An answer to go through a row at a time. The rows count for nothing unless the loop ends by itself."""
        return self.start(request(self.database, query, parameters, **more))

    def start(self, body, path="/query", until=None, writes=None):
        """`writes` says whether this may change something. Without it, a request with a write ID is a write, and nothing is surely a read."""
        return Reading(self, body, path, until or time.monotonic() + self.timeout, writes)

    def connection(self, until):
        held, self.open_now = self.open_now, None
        if held is not None:
            if held.is_quiet() or not self.checks_leftovers:
                held.until = until
                return held
            held.close()
        made = Connection(self.host, self.port, until)
        made.listens, made.watches_time = self.listens_as_it_sends, self.watches_time
        return made

    def close(self):
        super().close()
        if self.open_now is not None:
            self.open_now.close()
            self.open_now = None


class Reading:
    """One try: sends a request and gives its rows. Leaving it early closes the connection."""

    def __init__(self, client, body, path, until, writes=None):
        self.client, self.name = client, secrets.token_hex(16)
        self.only_reads, self.writes = writes is False, b'"write_id"' in body if writes is None else writes
        host = f"[{client.host}]" if ":" in client.host else client.host
        head = (f"POST {path} HTTP/1.1\r\nHost: {host}:{client.port}\r\nAuthorization: {client.login}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nHemolith-Request: {self.name}\r\n\r\n")
        self.connection = client.last = client.connection(until)
        self.given, self.clean = 0, False
        try:
            self.begin(head.encode() + body)
        except BaseException:
            if not self.clean:
                self.connection.close()
            raise

    def begin(self, data):
        sent, problem = self.connection.send(data)
        if problem is not None:
            # The server can refuse a request without reading all of it.
            try:
                self.answer = self.reply()
            except Refused:
                # Whatever comes next on this connection would be taken for the rest of this request.
                if self.client.closes_half_sent:
                    self.connection.close()
                    self.client.open_now = None
                raise
            except (Unsure, Bad):
                pass
            raise NotRun("lost_connection", f"Only {sent} of {len(data)} bytes were sent: {problem}")
        try:
            self.answer = self.reply()
        except Bad as e:
            raise unsure(e) from None

    def reply(self):
        self.connection.usable = False
        status, headers = self.connection.head()
        self.keep = "close" not in ",".join(headers.get("connection", [])).lower()
        names = headers.get("hemolith-request", [])
        if self.client.checks_reply and names and names != [self.name]:
            raise Unsure("wrong_reply", "This is the reply to another request")
        if self.client.checks_reply and self.client.needs_name and self.writes and not names:
            # It could be an old reply to anything, so it can't say what became of a write.
            raise Unsure("wrong_reply", "The reply doesn't say which request it's for")
        text = text_of(self.connection.body(headers))
        if status != 200:
            raise self.refusal(status, headers, text)
        try:
            answer = self.read(text)
        except RowsThenError as e:
            raise Refused(status, e.error) from None
        self.columns = answer.columns
        return answer

    def read(self, text):
        return Answer(text, self.client.checks_http_end)

    def refusal(self, status, headers, text):
        scanner = Scanner(text)
        found = None
        for name in scanner.members():
            if name != "error":
                raise Bad("a refusal has nothing but an error in it")
            found = read_error(scanner)
        scanner.end()
        if found is None or status < 400:
            raise Bad("this isn't an answer or a refusal")
        after = headers.get("retry-after", [""])[0]
        self.finish()
        return Refused(status, found, int(after) if re.fullmatch("[0-9]{1,6}", after) else None)

    def finish(self):
        """The reply was whole. The connection can only be used again if nothing is left on it."""
        answer = getattr(self, "answer", None)
        if answer is not None and self.only_reads and self.client.checks_change and (answer.changed or answer.columns is None):
            raise Bad("this was a read, and the answer says that something changed")
        self.clean = True
        self.changed = getattr(getattr(self, "answer", None), "changed", None)
        if self.keep and (not self.connection.held or not self.client.checks_leftovers):
            self.connection.usable, self.client.open_now = True, self.connection
        else:
            self.connection.close()

    def __iter__(self):
        try:
            for row in self.answer:
                self.given += 1
                yield row
            self.finish()
        except RowsThenError as e:
            raise Refused(200, e.error) from None
        except Bad as e:
            raise unsure(e) from None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if not self.clean:
            self.connection.close()


MAYBE = "The change may or may not have happened, and only the lists can tell"


class Managing(Reading):
    """One try at a request to manage something. A change can't be asked about afterwards, so it's stricter than a write."""

    def __init__(self, client, asked, until):
        self.asked, self.is_list = asked, asked["action"].startswith("list_")
        if not self.is_list and client.open_now is not None and not client.keeps_for_changes:
            # The server may be closing it just now, and then nobody would know whether it had the change.
            client.open_now.close()
            client.open_now = None
        try:
            super().__init__(client, json.dumps(asked).encode(), "/manage", until, writes=not self.is_list)
            self.finish()
        except (Unsure, Bad) as e:
            # The words could have part of the reply in them.
            raise Unsure(e.code if isinstance(e, Unsure) else unsure(e).code, "The reply can't be used, or didn't come" if self.is_list else MAYBE) from None

    def read(self, text):
        return Managed(text, self.asked, self.client.any_password)

    def refusal(self, status, headers, text):
        """None of the server's own words. They could have the password in them that was sent, or part of it."""
        said = super().refusal(status, headers, text)
        code = said.code if said.code in CODES else "unknown_refusal"
        marks = {mark: said.error.get(mark) for mark in ("settled", "maybe_done")}
        if not self.is_list and (marks["maybe_done"] is not False or status == 500 or code in LOOK_FIRST) and not self.client.trusts_500:
            return Unsure(code, MAYBE)
        return Refused(status, {"code": code, "message": f"The server refused this: {code}", **marks}, said.retry_after)


def unsure(bad):
    return Unsure("incomplete_answer" if isinstance(bad, Short) else "bad_answer", f"The reply can't be used: {bad}")
