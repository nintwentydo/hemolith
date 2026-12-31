"""Types, exact arithmetic, and the form each value takes in JSON.

In here an int is an `int`, a decimal is a `Fraction`, and a float is a `float`. Fractions never
round, so nothing exact is ever turned into a float by accident. A vector is a tuple of floats that
each fit in 32 bits. A missing value is None.
"""
import datetime
import json
import math
import re
import struct
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import NamedTuple

from .errors import Refused

INT_LEAST, INT_MOST = -(2**63), 2**63 - 1
SAFE_INT = 2**53 - 1            # Past this, JavaScript changes a JSON number without saying so.
DECIMAL_SIZE = 2**96
MOST_PLACES = 28
MOST_DIGITS = 28        # in a decimal that's written in a request. A parameter can have 29, if it fits.
MOST_NESTING = 100
MOST_LENGTH = 16_000    # numbers in a vector
MEASURES = ("cosine", "euclidean", "dot")


@dataclass(frozen=True)
class Type:
    """`places` is for decimals, where None means as few as needed. `choices` is for enums.
    `tables` says which rows a row, rows or id type can be. `items` is what a list holds.
    `length` and `measure` are for vectors."""
    name: str
    places: int | None = None
    choices: tuple = ()
    tables: tuple = ()
    items: tuple = ()
    length: int = 0
    measure: str = ""

    def __str__(self):
        if self.name == "decimal" and self.places is not None:
            return f"decimal({self.places})"
        if self.name == "vector":
            return f"vector({self.length})"
        if self.name == "list":
            return f"list({', '.join(map(str, self.items))})"
        if self.name in ("row", "rows"):
            return " | ".join(self.tables) + (" rows" if self.name == "rows" else " row")
        return self.name


NULL, INT, FLOAT, TEXT, BOOLEAN = (Type(n) for n in ("null", "int", "float", "text", "boolean"))
SIMPLE = {n: Type(n) for n in ("text", "boolean", "bytes", "json", "int", "float", "date", "time", "timestamp")}
ID = Type("id")
ANY_DECIMAL = Type("decimal")
SORTABLE = {"int", "decimal", "float", "text", "boolean", "bytes", "enum", "date", "time", "timestamp", "id"}


def decimal(places):
    return Type("decimal", places)


class Ref(NamedTuple):
    """Which row a reference points at."""
    table: str
    id: str


class Choice(NamedTuple):
    """An enum value. Its place in the declared order comes first, so it sorts by that."""
    order: int
    text: str


@dataclass(frozen=True)
class Unkept:
    """Something in JSON that would come back different. `why` finishes the sentence "The JSON …".
    If it's a number, `near` is the nearest float, because a vector rounds its numbers anyway."""
    why: str
    near: float | None = None


# Exact numbers

def places_needed(value):
    """The fewest decimal places that hold a fraction exactly, or None if none do."""
    rest, twos, fives = value.denominator, 0, 0
    while rest % 2 == 0:
        rest, twos = rest // 2, twos + 1
    while rest % 5 == 0:
        rest, fives = rest // 5, fives + 1
    return max(twos, fives) if rest == 1 else None


def exact(value, type, at=None):
    """Checks the result of a sum fits its type, and refuses to round it."""
    if type.name == "int":
        if not INT_LEAST <= value <= INT_MOST:
            raise Refused("number_overflow", "The result is too big for an int.", at)
        return value
    value = Fraction(value)
    needed = places_needed(value)
    if needed is None or needed > MOST_PLACES:
        raise Refused("inexact", "The result has no exact decimal, and Hemolith doesn't round.", at)
    places = needed if type.places is None else type.places
    if abs(value) * 10**places >= DECIMAL_SIZE:
        if type.places is None and needed and abs(value) < DECIMAL_SIZE:
            raise Refused("inexact", "The result has more digits than a decimal can hold.", at)
        raise Refused("number_overflow", "The result is too big for a decimal.", at)
    return value


def fits_decimal(value, places):
    """Whether a value can be saved with this many places without rounding it."""
    scaled = Fraction(value) * 10**places
    return scaled.denominator == 1 and abs(scaled) < DECIMAL_SIZE


def clean_float(value, at=None):
    """Refuses infinity and turns -0.0 into 0.0, so equal floats look the same."""
    if not math.isfinite(value):
        raise Refused("number_overflow", "The result is too big for a float.", at)
    return value + 0.0


def to_float(value, at=None):
    """The nearest float to an exact number. Zero is only ever exact."""
    try:
        nearest = value.numerator / value.denominator
    except OverflowError:
        raise Refused("number_overflow", "The result is too big for a float.", at) from None
    if value and not nearest:
        raise Refused("underflow", "The result is too small for a float, and would have become 0.", at)
    return clean_float(nearest, at)


def decimal_text(value, places):
    value = Fraction(value)
    if places is None:
        places = places_needed(value)
    whole = abs(value.numerator) * 10**places // value.denominator
    digits = str(whole).rjust(places + 1, "0")
    sign = "-" if value < 0 else ""
    return sign + (f"{digits[:-places]}.{digits[-places:]}" if places else digits)


# Reading text. Each of these gives a value, or None if the text doesn't fit.

def read_int(text):
    found = re.fullmatch(r"(-?)0*([0-9]+)", text, re.ASCII)
    # Python refuses to read more than 4,300 digits, and leading zeros count.
    if not found or len(found[2]) > 19:
        return None
    value = int(found[1] + found[2])
    return value if INT_LEAST <= value <= INT_MOST else None


def read_decimal(text):
    """Gives the value and its number of places."""
    found = re.fullmatch(r"(-?)([0-9]+)(?:\.([0-9]+))?", text, re.ASCII)
    if not found:
        return None
    sign, whole, part = found[1], found[2].lstrip("0"), found[3] or ""
    if len(part) > MOST_PLACES or len(whole) > 29:
        return None
    value = Fraction(int(whole + part or "0"), 10**len(part))
    return (-value if sign else value, len(part)) if fits_decimal(value, len(part)) else None


def read_number(text):
    """Reads a number the way a request writes one, as (type, value). Gives None if it can't be kept."""
    if "e" in text.lower():
        value = float(text)
        lost = not value and re.search("[1-9]", re.split("[eE]", text)[0])      # 1e-400 isn't nothing.
        return None if math.isinf(value) or lost else (FLOAT, value + 0.0)
    if "." not in text:
        value = read_int(text)
        return None if value is None else (INT, value)
    found = read_decimal(text)
    if found is None or len(re.sub("[-.]", "", text).lstrip("0")) > MOST_DIGITS:
        return None
    return decimal(found[1]), found[0]


def read_date(text):
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", text, re.ASCII):
        return None
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def read_time(text):
    found = re.fullmatch(r"(\d\d):(\d\d):(\d\d)(?:\.(\d{1,6}))?", text, re.ASCII)
    if not found:
        return None
    try:
        return datetime.time(int(found[1]), int(found[2]), int(found[3]), int((found[4] or "").ljust(6, "0")))
    except ValueError:
        return None


def read_timestamp(text):
    """An exact moment, kept in UTC. Text with no time zone doesn't fit, and neither does a zone 16 hours or more from UTC."""
    found = re.fullmatch(r"(\d{4}-\d\d-\d\d)T([\d:.]+)(?:Z|([+-])(\d\d):(\d\d))", text, re.ASCII)
    if not found:
        return None
    day, clock = read_date(found[1]), read_time(found[2])
    if day is None or clock is None:
        return None
    moment = datetime.datetime.combine(day, clock)
    if found[3]:
        hours, minutes = int(found[4]), int(found[5])
        if hours > 15 or minutes > 59:
            return None
        ahead = datetime.timedelta(hours=hours, minutes=minutes)
        try:
            moment = moment - ahead if found[3] == "+" else moment + ahead
        except OverflowError:
            return None
    return moment


def read_bytes(text):
    return bytes.fromhex(text) if re.fullmatch(r"(?:[0-9a-fA-F]{2})*", text, re.ASCII) else None


def read_id(text):
    form = r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
    return text.lower() if re.fullmatch(form, text, re.ASCII | re.IGNORECASE) else None


def parse_json(text):
    """Reads JSON without losing anything. Whatever would change becomes an Unkept."""
    def whole(digits):
        value = int(digits) if len(digits) <= 20 else INT_MOST + 1
        if INT_LEAST <= value <= INT_MOST:
            return value
        return Unkept("holds a whole number that's too big for an int", float(digits))

    def fraction(digits):
        value = float(digits)
        try:
            same = math.isfinite(value) and Decimal(digits) == Decimal(repr(value))
        except InvalidOperation:        # The power has more digits than Decimal takes. Only 0 can come through that.
            same = not re.search("[1-9]", re.split("[eE]", digits)[0])
        return value if same else Unkept("holds a number with more digits than a float can keep", value)

    def once(pairs):
        found = dict(pairs)
        return found if len(found) == len(pairs) else Unkept("uses one name twice in the same object")

    def refuse(word):
        raise ValueError(f"{word} isn't JSON")
    return json.loads(text, parse_int=whole, parse_float=fraction, parse_constant=refuse, object_pairs_hook=once)


def check_json(value, at=None):
    """Refuses JSON that couldn't be sent back exactly."""
    level = [value]
    for _ in range(MOST_NESTING + 1):
        below = []
        for item in level:
            if isinstance(item, Unkept):
                raise Refused("bad_value", f"The JSON {item.why}.", at)
            if isinstance(item, str):
                check_text(item, at)
            elif isinstance(item, dict):
                below += [*item, *item.values()]
            elif isinstance(item, list):
                below += item
        if not below:
            return value
        level = below
    raise Refused("too_deep", f"JSON can't be nested more than {MOST_NESTING} levels deep.", at)


# Vectors

def to_32_bits(value):
    """The nearest 32-bit float, halves to even, or None if it's too big for one. Minus zero becomes zero."""
    try:
        return struct.unpack("<f", struct.pack("<f", value))[0] + 0.0
    except OverflowError:
        return None


def shortest_32(value):
    """The shortest decimal that gives this 32-bit float when it's read, and the nearest one if several are as short.
    At a power of two the floats below are closer together than the ones above. The nearest decimal can then give
    another float while the next one along is right, so this tries both sides."""
    if not value:
        return 0.0
    exact_value = Fraction(abs(value))
    for digits in range(1, 10):
        step = Fraction(10) ** (Decimal(value).adjusted() + 1 - digits)
        below = exact_value // step
        fits = [n for n in (below, below + 1) if to_32_bits(float(n * step)) == abs(value)]
        if fits:
            best = min(fits, key=lambda n: (abs(n * step - exact_value), n % 2))        # A dead heat goes to the even one.
            return math.copysign(float(best * step), value)
    raise AssertionError(value)


def read_vector(found, type, at=None):
    """Turns a list from JSON into a vector. Each number is read as a float first, then rounded to 32 bits."""
    if not isinstance(found, list) or len(found) != type.length:
        size = f"This one has {len(found)}." if isinstance(found, list) else "This isn't a list."
        raise Refused("bad_value", f"A {type} is a list of {type.length} numbers. {size}", at)
    numbers = []
    for item in found:
        near = item.near if isinstance(item, Unkept) else item
        if isinstance(near, bool) or not isinstance(near, (int, float)):
            raise Refused("bad_value", f"A {type} can only hold numbers, and this one has something else in it.", at)
        rounded = to_32_bits(float(near))
        if rounded is None or not math.isfinite(rounded):
            raise Refused("bad_value", f"A {type} keeps its numbers as 32-bit floats, and one of these is too big.", at)
        numbers.append(rounded)
    return check_vector(tuple(numbers), type, at)


def check_vector(numbers, type, at=None):
    """All zeros have no direction, so the cosine to them means nothing. This looks after rounding."""
    if type.measure == "cosine" and not any(numbers):
        raise Refused("bad_value", "A vector of zeros has no direction, so cosine can't measure from it.", at)
    return numbers


def check_text(value, at=None):
    if any("\ud800" <= c <= "\udfff" for c in value):
        raise Refused("bad_value", "The text holds half of a character pair, so it isn't valid Unicode.", at)
    return value


def read_text_as(text, type, at=None):
    """Reads a quoted literal or a text parameter as the type it meets."""
    kind = type.name
    if kind == "enum":
        if text in type.choices:
            return Choice(type.choices.index(text), text)
        raise Refused("bad_value", f"{text!r} isn't one of the choices, which are {', '.join(type.choices)}.", at)
    if kind == "json":
        try:
            value = check_json(parse_json(text), at)
        except RecursionError:
            raise Refused("too_deep", f"JSON can't be nested more than {MOST_NESTING} levels deep.", at) from None
        except ValueError:
            raise Refused("bad_value", f"{shorten(text)} isn't JSON.", at) from None
        if value is None:
            raise Refused("bad_value", "A JSON field can't hold a bare null. Leave the field out if it's missing.", at)
        return value
    if kind == "vector":
        try:
            found = parse_json(text)
        except (ValueError, RecursionError):
            raise Refused("bad_value", f"{shorten(text)} isn't a list of numbers, such as [0.1, -2, 3e-5].", at) from None
        return read_vector(found, type, at)
    if kind in ("row", "id"):
        value = read_id(text)
        if value is None:
            raise Refused("bad_value", f"{shorten(text)} isn't a row's ID. An ID is a UUIDv7.", at)
        return Ref(type.tables[0], value) if kind == "row" else value
    reader, example = {
        "date": (read_date, "2026-12-31"), "time": (read_time, "09:30:00"),
        "timestamp": (read_timestamp, "2026-12-31T09:30:00Z, with its time zone"),
        "bytes": (read_bytes, "00ff, in hex")}[kind]
    value = reader(text)
    if value is None:
        raise Refused("bad_value", f"{shorten(text)} isn't a {kind}. Write one like {example}.", at)
    return value


def shorten(text):
    return repr(text if len(text) <= 40 else text[:40] + "…")


# Values in JSON

def to_json(value, type):
    kind = type.name
    if value is None:
        return None
    if kind == "int":
        return value if abs(value) <= SAFE_INT else str(value)
    if kind == "decimal":
        return decimal_text(value, type.places)
    if kind == "enum":
        return value.text
    if kind == "bytes":
        return value.hex()
    if kind == "date":
        return value.isoformat()
    if kind == "time":
        return clock_text(value)
    if kind == "timestamp":
        return f"{value.date().isoformat()}T{clock_text(value.time())}Z"
    if kind in ("row", "table_and_id"):
        return value.id if kind == "row" and len(type.tables) == 1 else {"table": value.table, "id": value.id}
    if kind == "vector":
        return [shortest_32(n) for n in value]
    return value


def clock_text(value):
    text = value.strftime("%H:%M:%S")
    return text + (f".{value.microsecond:06d}".rstrip("0") if value.microsecond else "")


def from_json(value, type):
    """Reads a saved value in the form `open` uses. Unlike a parameter, it can only be this type."""
    def wrong():
        if isinstance(value, Unkept):
            return Refused("bad_value", f"A value for {type} {value.why}.")
        return Refused("bad_value", f"{shorten(str(value))} doesn't fit {type}.")
    kind = type.name
    if value is None:
        return None
    if kind == "json":
        return check_json(value)
    if kind == "vector":
        return read_vector(value, type)
    if kind == "boolean":
        if not isinstance(value, bool):
            raise wrong()
        return value
    if kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise wrong()
        return to_float(Fraction(value))
    if kind in ("int", "decimal") and isinstance(value, int) and not isinstance(value, bool):
        found = Fraction(value) if kind == "decimal" else value
        if fits_decimal(found, type.places) if kind == "decimal" else INT_LEAST <= found <= INT_MOST:
            return found
        raise wrong()
    if kind == "row" and len(type.tables) > 1:
        if not isinstance(value, dict) or set(value) != {"table", "id"} or value["table"] not in type.tables:
            raise wrong()
        table, value = value["table"], value["id"]
        if not isinstance(value, str) or read_id(value) is None:
            raise wrong()
        return Ref(table, read_id(value))
    if not isinstance(value, str):
        raise wrong()
    check_text(value)
    if kind == "text":
        return value
    if kind == "int":
        found = read_int(value)
    elif kind == "decimal":
        found = read_decimal(value)
        found = found[0] if found and fits_decimal(found[0], type.places) else None
    else:
        found = read_text_as(value, type)
    if found is None:
        raise wrong()
    return found
