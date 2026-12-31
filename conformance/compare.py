"""Compares answers exactly. It knows JSON and type names, and nothing about how an answer was made."""
import json
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import partial


@dataclass(frozen=True)
class Loose:
    """Rows or list items whose order isn't fully fixed. Each group holds (members, how many to take)."""
    groups: tuple

    @staticmethod
    def any_order(members):
        return Loose(((tuple(members), len(members)),)) if members else Loose(())

    @staticmethod
    def in_order(members):
        return Loose(tuple(((m,), 1) for m in members))


class Unsettled(tuple):
    """The members of a group that only some orders are right for. `orders` holds each right one, as smaller groups of
    (which members, how many to take)."""

    def __new__(cls, members, orders):
        made = super().__new__(cls, members)
        made.orders = orders
        return made

    def fits(self, actual, same_item):
        return any(follows(Loose(tuple((tuple(self[i] for i in which), take) for which, take in order)), actual, same_item)
                   for order in self.orders)


CLOSE = 1e-12           # How far apart two scores can be. search.md says why.
MOST_LEVELS = 500       # JSON in a field nests 100 at most. Much more than that would stop Python.


def shortest(digits):
    """The float a number gives, or None if another number is the shortest one that gives it."""
    try:
        value = float(digits)
        if not value and not re.search("[1-9]", re.split("[eE]", digits)[0]):
            return value        # 0 with any power is 0, even one that Decimal can't take.
        return value if Decimal(digits) == Decimal(repr(value)) else None
    except (InvalidOperation, OverflowError):
        return None


def read_json(text, halves=False):
    """Reads JSON, or raises ValueError if a value would change on the way in, or can't be compared and printed.
    `halves` allows half of a character pair."""
    def whole(digits):
        if digits == "-0":
            raise ValueError("-0 isn't how 0 is written")
        return int(digits)

    def fraction(digits):
        value = shortest(digits)
        if value is None:
            raise ValueError(f"{digits[:60]} isn't the shortest form of a float")
        return value

    def once(pairs):
        found = dict(pairs)
        if len(found) < len(pairs):
            twice = next(name for name, n in Counter(name for name, _ in pairs).items() if n > 1)
            raise ValueError(f"{twice!r} is there twice in one object")
        return found

    def refuse(word):
        raise ValueError(f"{word} isn't JSON")
    value = json.loads(text, parse_int=whole, parse_float=fraction, parse_constant=refuse, object_pairs_hook=once)
    level = [value] if isinstance(value, (list, dict)) else []      # Only these add a level, not what's in them.
    for _ in range(MOST_LEVELS):
        level = [y for x in level for y in (x.values() if isinstance(x, dict) else x) if isinstance(y, (list, dict))]
    if level:
        raise ValueError(f"it's nested more than {MOST_LEVELS} levels deep")
    try:
        json.dumps(value, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        if not halves:
            raise ValueError("it holds half of a character pair") from None
    return value


def split_type(text):
    """`list(int, list(text))` becomes ("list", ["int", "list(text)"])."""
    if not (text.startswith("list(") and text.endswith(")")):
        return text, []
    items, depth, start = [], 0, 5
    for at in range(5, len(text) - 1):
        depth += {"(": 1, ")": -1}.get(text[at], 0)
        if text[at] == "," and depth == 0:
            items.append(text[start:at].strip())
            start = at + 1
    return "list", [*items, text[start:-1].strip()]


def is_vector(type):
    return re.fullmatch(r"vector\([1-9]\d*\)", type, re.ASCII) is not None


def key(type, value):
    """Something equal only for values that are exactly the same. 1, 1.0, "1" and true all differ,
    except that a float column can say 5 or 5.0, and so can a number in a vector."""
    name, items = split_type(type) if type else ("", [])
    if isinstance(value, list) and is_vector(name):
        return "list", tuple(key("float", v) for v in value)
    if name == "float" and isinstance(value, (int, float)) and not isinstance(value, bool):
        found = shortest(repr(value))
        return ("number", repr(found)) if found is not None else ("rounded", value)
    if name == "list" and isinstance(value, list):
        if len(items) == 1:
            return "list", tuple(key(items[0], v) for v in value)
        return "list", tuple(row_key(items, v) for v in value)
    if isinstance(value, list):
        return "list", tuple(key("", v) for v in value)
    if isinstance(value, dict):
        return "object", tuple(sorted((k, key("", v)) for k, v in value.items()))
    if isinstance(value, float):
        return "float", repr(value)
    return value.__class__.__name__, value


def row_key(types, row):
    if not isinstance(row, list) or len(row) != len(types):
        return "wrong shape", json.dumps(row)
    return "row", tuple(key(t, v) for t, v in zip(types, row))


def close(expected, actual):
    """Whether two floats are near enough for a `float~` column. Both still have to be floats, written properly."""
    if expected is None or actual is None:
        return expected is actual
    if key("float", expected)[0] != "number" or key("float", actual)[0] != "number" or repr(actual) == "-0.0":
        return False
    return abs(expected - actual) <= CLOSE * max(1, abs(expected), abs(actual))


def exact_type(type):
    """The type a column really has. `~` is only a note to the runner."""
    return type.replace("float~", "float")


def is_loose(value):
    return isinstance(value, Loose) or isinstance(value, (list, tuple)) and any(map(is_loose, value))


def same(type, expected, actual):
    if type == "float~":
        return close(expected, actual)
    if not is_loose(expected) and "~" not in type or expected is None:
        return key(type, expected) == key(type, actual)
    _, items = split_type(type)
    if not isinstance(actual, list):
        return False
    if len(items) == 1:
        def one(e, a):
            return same(items[0], e, a)
    else:
        def one(e, a):
            return same_row(items, e, a)
    loose = expected if isinstance(expected, Loose) else Loose.in_order(expected)
    return follows(loose, actual, one)


def same_row(types, expected, actual):
    return (isinstance(actual, list) and len(actual) == len(types) == len(expected)
            and all(same(t, e, a) for t, e, a in zip(types, expected, actual)))


def follows(loose, actual, same_item):
    """Whether `actual` is one of the orders that `loose` allows."""
    if len(actual) != sum(take for _, take in loose.groups):
        return False
    at = 0
    for members, take in loose.groups:
        if not pairs_up(members, actual[at:at + take], same_item):
            return False
        at += take
    return True


def pairs_up(members, actual, same_item):
    """Whether each actual item can be paired with a member of its own."""
    if isinstance(members, Unsettled):
        return members.fits(actual, same_item)
    if len(members) == len(actual) and all(map(same_item, members, actual)):
        return True
    fits = [[i for i, m in enumerate(members) if same_item(m, a)] for a in actual]
    owner = {}

    def pair(j, tried):
        for i in fits[j]:
            if i not in tried:
                tried.add(i)
                if i not in owner or pair(owner[i], tried):
                    owner[i] = j
                    return True
        return False
    return all(pair(j, set()) for j in range(len(actual)))


def rows_fit(types, loose, actual):
    if any("~" in t for t in types) or any(isinstance(members, Unsettled) or any(map(is_loose, members)) for members, _ in loose.groups) \
            or not all(isinstance(r, list) for r in actual):
        return follows(loose, actual, lambda e, a: same_row(types, e, a))
    # Without loose lists inside, counting each different row is enough, and much quicker.
    at = 0
    for members, take in loose.groups:
        found = Counter(row_key(types, r) for r in actual[at:at + take])
        if found - Counter(row_key(types, r) for r in members):
            return False
        at += take
    return at == len(actual)


def show(value):
    """Loose values, printed the way a question writes them."""
    if isinstance(value, Loose):
        if all(len(m) == 1 for m, _ in value.groups):
            return "[" + ", ".join(show(m[0]) for m, _ in value.groups) + "]"
        if len(value.groups) == 1 and value.groups[0][1] == len(value.groups[0][0]):
            return '{"any order": [' + ", ".join(map(show, value.groups[0][0])) + "]}"
        return " then ".join(f"{t} of [{', '.join(map(show, m))}]" for m, t in value.groups)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(map(show, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


class Difference(str):
    """How an answer differs, in words. `kind` is the same for two answers that are wrong in the same way. It's only worked
    out when it's asked for, because pairing up a long answer is slow."""
    def __new__(cls, text, kind):
        made = super().__new__(cls, text)
        made.work_out = kind
        return made

    @property
    def kind(self):
        return self.work_out()


def difference(columns, loose, actual):
    """Says how an answer differs, as briefly as it can, or gives None if it's right."""
    if not isinstance(actual.get("columns"), list) or not isinstance(actual.get("rows"), list):
        return Difference("The reply has no columns or no rows.", lambda: "no rows")
    wanted = [[heading, exact_type(kind)] for heading, kind in columns]
    if actual["columns"] != wanted:
        return Difference(f"The columns should be {show(wanted)}, and they are {show(actual['columns'])}.", lambda: "other columns")
    types, rows = [t for _, t in columns], actual["rows"]
    if rows_fit(types, loose, rows):
        return None
    return Difference(in_words(columns, loose, rows), lambda: kind_of_rows(types, loose, rows))


def kind_of_rows(types, loose, rows):
    wanted = sum(take for _, take in loose.groups)
    if len(rows) != wanted:
        return "too few rows" if len(rows) < wanted else "too many rows"
    if right_in_another_order(types, loose, rows):
        return "another order"
    return next(wrong_values(types, loose, rows), "other rows")


def one_way(value):
    """A loose value with its lists in one of the orders they can have."""
    if isinstance(value, Loose):
        return [one_way(m) for members, take in value.groups for m in members[:take]]
    return [one_way(v) for v in value] if isinstance(value, (list, tuple)) else value


def right_in_another_order(types, loose, rows):
    """Whether these rows only need sorting. There are enough of them, but each tie has to give its share. It counts each different
    row, because pairing them up would take too much memory. A limit and an offset can cut through two ties at most."""
    if any(isinstance(members, Unsettled) for members, _ in loose.groups):
        return rows_fit(types, Loose(tuple((tuple(members), take) for members, take in loose.groups)), rows)
    everyone = [m for members, _ in loose.groups for m in members]
    if len(loose.groups) < 2 or not all(isinstance(r, list) for r in rows):
        return False        # One tie can come in any order.
    which = partial(row_key, types)
    if any(map(is_loose, everyone)):
        forms = {show(m): m for m in everyone}
        if len(forms) * len(everyone) > 100_000:
            return False    # It would take too long, only to find a better name.

        def which(row):     # The first member it could be, so two that say the same thing count as one.
            return next((form for form, m in forms.items() if same_row(types, m, row)), None)
    left, cut = Counter(map(which, rows)), []
    for members, take in loose.groups:
        tie = Counter(which(one_way(m)) for m in members)
        if take < len(members):
            cut.append((tie, take))
        elif tie - left:
            return False
        else:
            left -= tie
    if len(cut) != 2:
        return len(cut) < 2 and not left - (cut[0][0] if cut else Counter())
    (first, take), (last, _) = cut
    return not left - (first + last) and (left - last).total() <= take <= (left & first).total()


def wrong_values(types, loose, rows):
    """What sort of value is wrong, for each row that can't be where it is."""
    at = 0
    for members, take in loose.groups:
        spare = list(members)
        for row in rows[at:at + take]:
            hit = next((m for m in spare if same_row(types, m, row)), None)
            if hit is not None:
                spare.remove(hit)
            elif not isinstance(row, list) or len(row) != len(types):
                yield "another shape"
            else:
                for type, value, wanted in zip(types, row, zip(*spare)):
                    if not any(same(type, w, value) for w in wanted):
                        missing = [w is None for w in wanted]
                        yield ("a value is missing" if value is None else "a value that should be missing" if all(missing) else "another value")
                yield "other values together"
        at += take


def in_words(columns, loose, rows):
    types, wanted, at = [t for _, t in columns], sum(take for _, take in loose.groups), 0
    count = "" if len(rows) == wanted else f" It should have {wanted} row{'s' * (wanted != 1)}, and it has {len(rows)}."
    for members, take in loose.groups:
        part = rows[at:at + take]
        spare = list(members)
        for i, row in enumerate(part):
            hit = next((m for m in spare if same_row(types, m, row)), None)
            if hit is None:
                place = f"row {at + i + 1}"
                if len(members) == 1:
                    return f"In {place}, {cell(columns, members[0], row)}.{count}"
                return f"{place[0].upper()}{place[1:]} is {show(row)}, which isn't one of the rows that can go there.{count}"
            spare.remove(hit)
        if len(part) < take:
            return f"The row {show(spare[0])} is missing.{count}"
        if isinstance(members, Unsettled) and not members.fits(part, lambda e, a: same_row(types, e, a)):
            return f"Rows {at + 1} to {at + take} can't come in this order, whatever the last digits of their scores are.{count}"
        at += take
    if len(rows) > at:
        return f"The row {show(rows[at])} shouldn't be there.{count}"
    return f"The rows can't be paired up with the ones expected.{count}"


def cell(columns, expected, row):
    if not isinstance(row, list) or len(row) != len(columns):
        return f"there should be {len(columns)} values, and it is {show(row)}"
    for (heading, type), e, a in zip(columns, expected, row):
        if not same(type, e, a):
            return f"{heading!r} should be {show(e)}, and it is {show(a)}"
    return f"the row should be {show(expected)}, and it is {show(row)}"


FORMS = {
    "text": r"(?s).*", "enum": r"(?s).*", "bytes": r"([0-9a-f]{2})*", "date": r"\d{4}-\d\d-\d\d",
    "time": r"\d\d:\d\d:\d\d(\.\d{0,5}[1-9])?", "timestamp": r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{0,5}[1-9])?Z",
    "id": r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
    "decimal": r"(?!-0\Z)-?(0|[1-9]\d*)(\.\d*[1-9])?",       # -0 is written 0.
}


def problem(type, value):
    """What's wrong with the form of a value, or None. It catches an expected answer that no program could give."""
    if value is None:
        return None
    name, items = split_type(type)
    said = f"{show(value)} isn't how {type} is written"
    if name == "list":
        if isinstance(value, Loose):
            value = [m for members, _ in value.groups for m in members]
        if not isinstance(value, list):
            return said
        if len(items) == 1:
            return next(filter(None, (problem(items[0], v) for v in value)), None)
        return next(filter(None, (row_problem(items, v) for v in value)), None)
    if name == "json":
        return None
    if name == "table_and_id":
        fits = isinstance(value, dict) and set(value) == {"table", "id"} and isinstance(value["table"], str) and value["table"]
        return None if fits and value["id"] is not None and problem("id", value["id"]) is None else said
    if name == "boolean":
        return None if isinstance(value, bool) else said
    if name in ("float", "float~"):
        fits = isinstance(value, (int, float)) and not isinstance(value, bool) and shortest(repr(value)) is not None
        return None if fits and repr(value) != "-0.0" else said
    if is_vector(name):
        fits = isinstance(value, list) and len(value) == int(name[7:-1]) and all(map(fits_vector, value))
        return None if fits else said
    if name == "int":
        if isinstance(value, str) and re.fullmatch(r"-?[1-9]\d{15,18}", value, re.ASCII):
            return None if abs(int(value)) > 2**53 - 1 else said
        return None if type_is_int(value) and abs(value) <= 2**53 - 1 else said
    places = re.fullmatch(r"decimal\((\d+)\)", name)
    form = FORMS.get(name)
    if places:
        form = r"(?!-[0.]+\Z)-?(0|[1-9]\d*)" + (r"\.\d{%s}" % places[1] if int(places[1]) else "")
    if form is None:
        return f"There's no type called {type}" if name != "null" else said
    return None if isinstance(value, str) and re.fullmatch(form, value, re.ASCII) else said


def fits_vector(value):
    """Whether a vector can give this number. No 32-bit float needs more than nine digits."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or abs(value) > 3.4028235e38:
        return False
    return len(Decimal(repr(value)).normalize().as_tuple().digits) <= 9


def type_is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def row_problem(types, row):
    if not isinstance(row, list) or len(row) != len(types):
        return f"{show(row)} should have {len(types)} values"
    return next(filter(None, (problem(t, v) for t, v in zip(types, row))), None)
