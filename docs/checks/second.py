"""The second opinion: the reference in conformance/reference, given the same requests as the server.

It's plain Python that shares nothing with Hemolith's own code, so a mistake in Blood doesn't hide here too. It has no server, no
users and no `alter table`, so some blocks are beyond it. Each of those is named, with a reason.
"""

import json
import re
import sys
from pathlib import Path

import pages

# What it doesn't know. If it refuses a request that has none of these, that counts as another answer, and not as a gap.
BEYOND = [
    (r"^(alter|drop)\b", "it can't change a structure that's there already"),
    (r"^create (?!table\b|index\b)", "it only knows create table and create index"),
    (r"\bconstraint\b", "it has no names for rules"),
    (r"\bnamed by\b", "it doesn't know named by"),
]


class Unable(Exception):
    """The reference can't do this one."""


def load(folder):
    """The reference in a folder that has a `conformance` in it."""
    where = Path(folder).resolve()
    sys.path.insert(0, str(where))
    try:
        from conformance.reference import database, errors, evaluate, values
    finally:
        sys.path.remove(str(where))
    if (where / "conformance").resolve() not in Path(database.__file__).resolve().parents:
        raise SystemExit(f"PROBLEM  another reference was loaded than the one in {where}")
    return database, errors, evaluate, values


# Types that a parameter can say over HTTP and not here, with the word that goes before such a value in a query.
SAID = {"date": "date", "time": "time", "timestamp": "timestamp", "bytes": "bytes", "id": "uuid"}


def write_out(query, parameters):
    """Puts each parameter that says one of those types into the query itself. Gives the query, and the parameters that are left."""
    said, left = {}, {}
    for name, given in parameters.items():
        value = json.loads(given)
        if isinstance(value, dict) and len(value) == 1 and (word := SAID.get(next(iter(value)))):
            text = str(next(iter(value.values()))).replace("'", "''")
            said[name] = f"{word} '{text}'"
        else:
            left[name] = given
    return re.sub(r"'(?:[^']|'')*'|--[^\n]*|\$(\w+)", lambda m: said.get(m[1], m[0]), query), left


def as_untyped(given):
    """Any other parameter, as the reference takes it. Its type comes from what it meets."""
    value = json.loads(given)
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        return given.strip()  # An exact number, and those travel as text.
    if isinstance(value, dict) and len(value) == 1:
        ((kind, inside),) = value.items()
        if kind == "float":
            return float(inside)
        if kind == "int":
            return int(inside)
        if kind in ("text", "enum", "boolean", "json"):
            return inside
        if kind == "decimal":
            return str(inside)
    return value


def why_beyond(query):
    """Why the reference can't do a request, or None."""
    text = pages.without_text(query).lower()
    for pattern, why in BEYOND:
        if any(re.search(pattern, s.strip()) for s in text.split(";")):
            return why
    return None


def can_change(query):
    return any(not s.startswith("select") for s in pages.statements(query))


class Second:
    """The reference's copy of one page's database."""

    def __init__(self, parts, codes):
        self.parts, self.codes = parts, codes
        self.database = parts[0].Database()
        self.stopped = None  # why nothing is compared any more, and from which line

    def ask(self, query, parameters):
        """(code, message) of a refusal, or (columns, rows, changed).

        The rows come in groups that tie, as (members, how many of them there are in the answer, whether their order is up to luck, whether
        the order inside one of their lists is)."""
        _, errors, evaluate, _ = self.parts
        why = why_beyond(query)
        if why:
            raise Unable(why)
        query, parameters = write_out(query, parameters)
        try:
            answer, changed = self.database.ask(query, {name: as_untyped(value) for name, value in parameters.items()})
        except errors.Refused as e:
            return e.code, e.message
        except RecursionError:
            raise Unable("it's nested too deeply for Python") from None
        if answer is None:
            return None, None, changed
        columns = [(name, str(kind)) for name, kind in zip(answer.headings, answer.types)]
        groups = []
        for members, take in answer.rows.groups:
            rows = [[evaluate.show(v, kind) for v, kind in zip(row, answer.types)] for row in members]
            has_loose_list = any(self.is_loose(v, kind) for row in members for v, kind in zip(row, answer.types))
            groups.append((rows, take, any(row != rows[0] for row in rows), has_loose_list))
        return columns, groups, changed

    def is_loose(self, value, kind):
        """Whether a list has items that could come in another order."""
        if kind.name != "list" or value is None:
            return False
        show = self.parts[2].show
        for members, _ in value.groups:
            items = [(item,) if len(kind.items) == 1 else item for item in members]
            shown = [[show(v, k) for v, k in zip(item, kind.items)] for item in items]
            if any(x != shown[0] for x in shown) or any(self.is_loose(v, k) for item in items for v, k in zip(item, kind.items)):
                return True
        return False

    def same_code(self, theirs, ours):
        """The reference has fewer codes, so one of its codes stands for several of the server's."""
        other = self.codes.get(ours, ours)
        return theirs in ([other] if isinstance(other, str) else other)
