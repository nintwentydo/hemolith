"""What a question says about its tables after a request that changed them. See "After a structure change" in format.md.

The new fields come from the question and never from the program or the reference, so a mistake in either still shows. What the rows
can't show comes from the reference, as it does for the tables a question starts with: the ends of a link, and which names are enum types.
"""
import re
from dataclasses import dataclass, replace
from types import SimpleNamespace

from .reference import text as t
from .reference.check import Checker
from .reference.errors import Refused
from .reference.schema import Declarer, Field, Schema, Table

LINE = re.compile(r"table (\w+)(?: to (\w+))?(?: (\(.*\)))?", re.ASCII)


class BadQuestion(Exception):
    """A question that's written wrongly, so running it would prove nothing."""


@dataclass(frozen=True)
class TableLine:
    """`+` is a new table, `-` is one that's gone, and `~` is one with another name or other fields."""
    sign: str
    name: str
    to: str | None
    fields: dict | None         # name to Field, and it's every field the table has now


class Unsaid:
    """Stands where a row has a new field, or one with a new type, until the question says what's in it."""


UNSAID = Unsaid()


def read_line(line):
    """A line about a table, or None if it's about a row."""
    sign, _, rest = line.partition(" ")
    found = LINE.fullmatch(rest)
    if sign not in ("+", "-", "~") or not found:
        return None
    name, to, fields = found.groups()
    if sign == "-" and (to or fields) or sign == "+" and to or sign == "~" and not (to or fields):
        raise BadQuestion(f"This line about a table makes no sense: {line[:80]}")
    return TableLine(sign, name, to, read_fields(name, fields) if fields else None)


def read_fields(name, text):
    try:
        (made,) = t.parse(f"create table {name} {text}")
        if made.uniques or made.checks or made.ends or any(f.unique or f.default or f.checks or f.inverse or f.on_delete for f in made.fields):
            raise BadQuestion(f"Give {name} only its fields and their types here. The rows can't show the rest.")
        declarer = Declarer(Schema(), None)
        found = {f.name: Field(f.name, declarer.type(f), f.optional) for f in made.fields}
    except Refused as error:
        raise BadQuestion(f"The fields of {name} don't make sense: {error.message}") from None
    if len(found) != len(made.fields):
        raise BadQuestion(f"{name} has two fields with one name.")
    return found


def form(type):
    """What decides how a value is written. An enum is only its text, whatever the choices are."""
    return type.name, type.places, len(type.tables) > 1


def first_fields(ask, name, before, after):
    """The fields a request makes a new table with, or None if it doesn't. If it makes two with that name, the last one is still there.
    An enum type can have gone in the same request, and then a table can have its name."""
    types = {type: choices for type, choices in before.types.items() if type not in after.tables}
    try:
        made = next((x for x in reversed(t.parse(ask)) if isinstance(x, t.Create) and x.table == name), None)
        schema = Schema(types=types)
        declarer = Declarer(schema, Checker(schema, {}, ask))
        return made and {f.name: Field(f.name, declarer.type(f), f.optional) for f in made.fields}
    except Refused as error:
        raise BadQuestion(f"--- after doesn't give the fields of {name}, and the request doesn't say: {error.message}") from None


def follow(lines, schema, tables, used, labels, ask, there):
    """Applies the lines about tables. Rows keep the fields that are still there with values written the same way. Any other field
    is UNSAID until a line about the row fills it in. If a new table's line doesn't give its fields, they come from `ask`.
    `there` is the structure that the reference has after the request."""
    changed = [x for x in lines if x.sign != "+"]
    for x in changed:
        if x.name not in schema.tables:
            raise BadQuestion(f"--- after changes the table {x.name}, which wasn't there.")
        if sum(x.name == other.name for other in changed) > 1:
            raise BadQuestion(f"--- after has two lines about the table {x.name}.")
    old = {x.name: (schema.tables.pop(x.name), tables.pop(x.name), used.pop(x.name)) for x in changed}
    moved = {}
    for x in changed:
        table, rows, ids = old[x.name]
        if x.sign == "-":
            continue
        name = moved[x.name] = x.to or x.name
        if name in schema.tables:
            raise BadQuestion(f"--- after gives two tables the name {name}.")
        fields = table.fields if x.fields is None else x.fields
        kept = {f for f in fields if f in table.fields and form(fields[f].type) == form(table.fields[f].type)}
        schema.tables[name] = replace(table, name=name, fields=dict(fields))
        tables[name] = {id: {"id": id, **{f: row[f] if f in kept else UNSAID for f in fields}} for id, row in rows.items()}
        used[name] = ids
    for label, (table, id) in labels.items():
        if table in old:
            labels[label] = moved.get(table, ""), id        # A row whose table is gone isn't in any.
    for x in lines:
        if x.sign != "+":
            continue
        if x.name in tables:
            raise BadQuestion(f"--- after says the request made {x.name}, and it was there before.")
        fields = x.fields or first_fields(ask, x.name, schema, there)
        if fields is None:
            raise BadQuestion(f"--- after says the request made {x.name}, and it didn't.")
        schema.tables[x.name], tables[x.name], used[x.name] = Table(x.name, fields=dict(fields)), {}, set()
    schema.types = there.types
    for name, table in schema.tables.items():       # If a table is missing on either side, the rows or the fields will show it.
        table.ends = there.tables[name].ends if name in there.tables else None


def check_said(tables, said):
    """Every new field of every row needs a value. Without this, a wrong one could pass."""
    for name, rows in tables.items():
        for id, row in rows.items():
            for field, value in row.items():
                if value is UNSAID:
                    raise BadQuestion(f"--- after doesn't say what {field} is now in the row {said(id)} of {name}.")


def read_misfits(table, count, rows, unlabel):
    """The rows a refusal lists, as labels or IDs. A unique rule's are pairs, written a+b."""
    rows = [[unlabel(x) for x in row.split("+")] for row in rows]
    if not rows or len(rows) != min(count, 10) or len({len(row) for row in rows}) > 1 or len(rows[0]) > 2:
        raise BadQuestion(f"misfits {table} {count} needs its first {min(count, 10)} rows after it, each one a label, or all of them pairs such as @a+@b.")
    return {"table": table, "count": count} | ({"pairs": rows} if len(rows[0]) == 2 else {"first": [id for id, in rows]})
