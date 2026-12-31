#!/usr/bin/env python3
"""Turns an export into SQL that makes the same tables and rows in Postgres.

    python3 to_postgres.py EXPORT | psql -v ON_ERROR_STOP=1 --single-transaction DATABASE

It only needs Python, and only reads the files. It keeps every row, value and ID, and checks that every reference finds its row. The
rest of the rules are in structure.txt. A reference to one of several tables becomes two columns: `about` has the ID, and
`about_table` says which table it's in, or `about_table2` if there's a field called that.

Postgres can't hold a zero byte in text, and stops with an error if there is one. Check the export for damage first, with
`hemolith quick-check EXPORT`, because this doesn't. It does make sure that nothing in the files can turn into commands for Postgres.
"""

import json
import re
import sys
from pathlib import Path

TYPES = {"text": "text", "enum": "text", "boolean": "boolean", "int": "bigint", "float": "double precision", "bytes": "bytea",
         "json": "json", "date": "date", "time": "time", "timestamp": "timestamptz", "reference": "uuid"}
# `decimal(2)` always has 2 places, and Hemolith keeps up to 28 digits.
DECIMAL = re.compile(r"decimal\((\d|1\d|2[0-8])\)")
# Postgres has no type for vectors of its own, so one is a list of 32-bit floats there. Nothing in it says how they're compared.
VECTOR = re.compile(r"vector\([1-9]\d{0,4}(, (euclidean|dot))?\)")
# What a table or a field can be called. Anything else could end the quotes around it.
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


class Refused(Exception):
    pass


def name_in(given):
    if not isinstance(given, str) or not NAME.fullmatch(given):
        raise Refused(f"export.json has a name that no table or field can have: {json.dumps(given)[:100]}")
    return given


def type_in(kind):
    if found := DECIMAL.fullmatch(str(kind)):
        return f"numeric(38, {found[1]})"
    if VECTOR.fullmatch(str(kind)):
        return "real[]"
    if kind not in TYPES:
        raise Refused(f"export.json has a type that there isn't: {json.dumps(kind)[:100]}")
    return TYPES[kind]


def table_column(field, taken):
    """The name of the column that says which table a reference is to. Another field can have that name already, and Postgres cuts off
    any name after 63 letters."""
    name, n = f"{field[:50]}_table", 2
    while name in taken:
        name, n = f"{field[:50]}_table{n}", n + 1
    return name


def columns(field, taken):
    """The columns for a field, each as (name, type, how to get it from a row of JSON)."""
    name, kind = name_in(field["name"]), type_in(field["type"])
    found = f"row->>'{name}'"
    if kind == "bytea":
        return [(name, kind, f"decode({found}, 'hex')")]
    if kind == "real[]":
        # Hemolith reads each number as a 64-bit float first, and then rounds it. For a few numbers it isn't the same without that.
        return [(name, kind, f"translate({found}, '[]', '{{}}')::float8[]::real[]")]
    if field["type"] == "reference" and len(field["to"]) > 1:
        return [(name, kind, f"(row->'{name}'->>'id')::uuid"), (table_column(name, taken), "text", f"row->'{name}'->>'table'")]
    return [(name, kind, f"({found})::{kind}")]


def rows_of(path):
    """Every line, as long as it's JSON. A line of anything else could end the rows, and Postgres would run what comes after it."""
    with open(path, "rb") as lines:
        for number, line in enumerate(lines, 1):
            try:
                is_row = isinstance(json.loads(line), dict) and line.startswith(b"{") and line.endswith(b"}\n") and b"\r" not in line
            except ValueError:
                is_row = False
            if not is_row:
                raise Refused(f"{path}, line {number} isn't a row")
            yield line


def main(folder):
    tables = json.loads((folder / "export.json").read_text("utf-8"))["tables"]
    say = sys.stdout.buffer.write
    say(b"set client_encoding = 'UTF8';\nset standard_conforming_strings = on;\n")
    # Every line of a file goes in here first. No table can have this name, because it isn't one word.
    say(b'create temporary table "one line" (row json);\n')
    several = []
    for i, t in enumerate(tables):
        table = name_in(t["table"])
        taken = {"id"} | {name_in(field["name"]) for field in t["fields"]}
        given = [("id", "uuid primary key", "(row->>'id')::uuid")]
        for field in t["fields"]:
            made = columns(field, taken)
            taken |= {name for name, _, _ in made}
            given += [(name, kind + ("" if field["optional"] else " not null"), how) for name, kind, how in made]
            if len(made) > 1:
                several += [(table, made[0][0], made[1][0], name_in(to)) for to in field["to"]]
        say(f"create table \"{table}\" ({', '.join(f'\"{name}\" {kind}' for name, kind, _ in given)});\n".encode())
        # JSON never has these two characters in it as they are, so this takes each line whole.
        say(b"truncate \"one line\";\ncopy \"one line\" from stdin with (format csv, quote e'\\x01', delimiter e'\\x02');\n")
        if t["file"] != f"rows/{int(t['number'])}-{table}.jsonl":
            raise Refused(f"export.json has the wrong file for {table}")
        for line in rows_of(folder / t["file"]):
            say(line)
        say(f"\\.\ninsert into \"{table}\" select {', '.join(how for _, _, how in given)} from \"one line\";\n".encode())
    for t in tables:
        for field in t["fields"]:
            if field["type"] == "reference" and len(field["to"]) == 1:
                say(f"alter table \"{t['table']}\" add foreign key (\"{field['name']}\") references \"{name_in(field['to'][0])}\";\n".encode())
    # Postgres has no rule for a reference to one of several tables, so this only looks once.
    for table, field, which, to in several:
        say(f"do $$ begin if exists (select 1 from \"{table}\" f where f.\"{which}\" = '{to}' and not exists (select 1 from \"{to}\" t where t.id = f.\"{field}\")) "
            f"then raise exception '{table}.{field} points at a row of {to} that is not there'; end if; end $$;\n".encode())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        main(Path(sys.argv[1]))
    except Refused as why:
        # Without this line, everything before it would still be run and kept.
        sys.stdout.buffer.write(b"\n\\.\ndo $$ begin raise exception 'The export was refused, so nothing is kept.'; end $$;\n")
        sys.exit(f"{why}.")
