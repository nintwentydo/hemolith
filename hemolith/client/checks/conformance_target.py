#!/usr/bin/env python3
"""Answers the questions in conformance/ by asking a server over HTTP.

    python3 conformance/run.py --target "python3 hemolith/client/checks/conformance_target.py HOST:PORT USER PASSWORD_FILE"

It reads `open`, `ask` and `dump` lines, as conformance/format.md describes, and sends what they need with the client
in typed.py. It uses conformance's parser to learn which tables and fields there are, and nothing else from there.
Set CONFORMANCE to the folder that holds conformance/ if it isn't the top of this repo.

Two things can't be seen from outside:

- Which end of a two-way link was saved as `a`. It gives the order the link was loaded with while both ends are the
  same, and otherwise the row with the smaller ID first. conformance_check.py compares those two as a pair.
- A row that a reference names, if it can be in several tables. It asks each table about each of its rows instead.
"""

import dataclasses
import json
import os
import re
import sys
from pathlib import Path

import typed

sys.path.insert(0, os.environ.get("CONFORMANCE") or str(Path(__file__).resolve().parents[3]))

from conformance.reference import text as language  # noqa: E402
from conformance.reference.errors import Refused as CantParse  # noqa: E402


class NotOverHttp(Exception):
    """Something that can't be sent this way."""


def make_empty_database(client, number):
    """STILL NEEDED FROM THE SERVER: a way to make a new, empty database, and to delete it again.

    conformance_server.py makes one when it first hears its name, so for now a new name is all this takes. Hemolith
    has nothing for it yet. When it does, this is the only place to change: ask for the database here, and delete
    the one before it, or a run leaves about a thousand behind. The user needs the right to do both.
    """
    client.database = f"conformance_{os.getpid()}_{number}"


def sent(raw, is_row=False):
    """A parameter in conformance's form, as the server wants it. Both are JSON text, so no digit is lost."""
    if is_row:
        return raw
    if raw[0] in "{[":
        return f'{{"json":{raw}}}'
    if raw[0] in "-0123456789" and re.search("[.eE]", raw):
        return f'{{"float":{raw}}}'      # Without this it would be an exact decimal.
    return raw


def could_be_a_row(raw):
    if raw[0] != "{":
        return False
    parts = typed.members_of(raw, halves=True)
    return set(parts) == {"table", "id"} and all(p[0] == '"' for p in parts.values())


def params_in(tree, tables):
    """Each parameter in a request, with whether a row fits where it stands.

    conformance has one form for a row and for JSON with the same two names, and says which it is by where it stands.
    A row fits on either side of a comparison, because JSON can't be compared, and in a field that references a table."""
    if isinstance(tree, language.Param):
        yield tree.name, False
    elif isinstance(tree, (list, tuple)):
        for part in tree:
            yield from params_in(part, tables)
    elif dataclasses.is_dataclass(tree):
        for part in dataclasses.fields(tree):
            value = getattr(tree, part.name)
            if isinstance(tree, language.Compare) and isinstance(value, language.Param):
                yield value.name, True
            elif part.name == "sets":
                types = {f.name: f.type for f in tables[tree.table].fields} if tree.table in tables else {}
                for name, _, given in value:
                    if isinstance(given, language.Param):
                        yield given.name, name == "id" or types.get(name) == "references"
                    else:
                        yield from params_in(given, tables)
            else:
                yield from params_in(value, tables)


class Target:
    def __init__(self, client):
        self.client, self.opened, self.tables, self.pairs = client, 0, {}, {}

    def answer(self, line):
        parts = typed.members_of(line, halves=True)     # Half of a character is for the server to refuse.
        try:
            if "open" in parts:
                return self.open(typed.members_of(parts["open"]))
            if "ask" in parts:
                params = typed.members_of(parts["params"], halves=True) if parts.get("params", "null") != "null" else {}
                text = json.loads(parts["ask"])
                rows = self.rows_among(text, params)
                return self.ask(text, {name: sent(raw, name in rows) for name, raw in params.items()})
            return self.dump()
        except typed.Refused as e:
            return self.refusal(e)
        except NotOverHttp as e:
            return json.dumps({"error": {"code": "not_over_http", "message": str(e)}})

    def refusal(self, e):
        found = {"code": e.code, "message": e.message}
        found |= {k: v for k, v in e.error.get("position", {}).items() if k in ("line", "column")}
        blockers = e.error.get("details", {}).get("blockers")
        if blockers:        # The server says more about each than a question asks.
            found["blockers"] = [{k: b[k] for k in ("table", "field", "count")} for b in blockers]
        return json.dumps({"error": found})

    def send(self, query, parameters=None, path="/query"):
        """`parameters` holds JSON text already."""
        body = f'{{"database":{json.dumps(self.client.database)},"query":{json.dumps(query)}'
        if parameters:
            body += ',"parameters":{' + ",".join(f"{json.dumps(k)}:{v}" for k, v in parameters.items()) + "}"
        return self.client.whole((body + "}").encode(), path)

    def learn(self, text):
        """Remembers the tables that a request made."""
        if re.search(r"\bcreate\b", text, re.I):
            self.tables |= {s.table: s for s in language.parse(text) if isinstance(s, language.Create)}

    def rows_among(self, text, params):
        """The parameters that say which row they mean."""
        maybe = {name for name, raw in params.items() if could_be_a_row(raw)}
        if not maybe:
            return maybe
        try:
            statements = language.parse(text)
        except CantParse:
            return set()        # The server refuses it before it looks at them.
        tables = self.tables | {s.table: s for s in statements if isinstance(s, language.Create)}
        uses = {use for use in params_in(statements, tables) if use[0] in maybe}
        both = {name for name, _ in uses if {(name, True), (name, False)} <= uses}
        if both:
            raise NotOverHttp(f"{sorted(both)} would have to be a row and JSON at once, and a request says which one it is.")
        return {name for name, is_row in uses if is_row}

    def open(self, given):
        self.opened += 1
        make_empty_database(self.client, self.opened)
        self.tables, self.pairs = {}, {}
        schema, rows = json.loads(given.get("schema", '""')), typed.members_of(given.get("rows", "{}"))
        if schema.strip():
            self.send(schema, path="/structure")
            self.learn(schema)
        self.load({table: list_of(raw) for table, raw in rows.items()})
        return '{"ok":true}'

    def load(self, rows):
        """Puts every row in with one request, so rows that point at each other can go in together."""
        waiting = [(table, typed.members_of(raw)) for table, found in rows.items() for raw in found]
        going, there, parameters = [], set(), {}

        def named(raw):
            parameters[name := f"p{len(parameters)}"] = raw
            return "$" + name

        while waiting:
            # A reference to several tables is set by looking the row up, so that row has to go in first.
            ready = [(t, row) for t, row in waiting if all(there >= needs for needs in [self.needs(t, row)])]
            if not ready:
                raise NotOverHttp("Rows that point at each other through a reference to several tables can't be loaded.")
            waiting = [w for w in waiting if w not in ready]
            for table, row in ready:
                there.add(json.loads(row["id"]))
                sets = [f"id = {named(row['id'])}"]
                # Every field is set, because one that's left out would get its starting value.
                for f in self.tables[table].fields if table in self.tables else ():
                    sets.append(f"{f.name} = " + self.value(f, row.get(f.name, "null"), named))
                if table not in self.tables or set(row) - {"id"} - {f.name for f in self.tables[table].fields}:
                    raise NotOverHttp(f"{table} has a row that doesn't fit it.")
                going.append(f"insert into {table} set " + ", ".join(sets))
                ends = self.two_ways(table)
                if ends:
                    self.pairs[json.loads(row["id"])] = tuple(json.loads(row[e]) for e in ends)
        if going:
            self.send("; ".join(going), parameters)

    def needs(self, table, row):
        fields = self.tables[table].fields if table in self.tables else ()
        return {json.loads(row[f.name])["id"] for f in fields if several(f) and row.get(f.name, "null") != "null"}

    def value(self, f, raw, named):
        if raw == "null":
            return "null"
        if several(f):
            row = json.loads(raw)
            return f"one({row['table']} where id = {named(json.dumps(row['id']))})"
        return named(f'{{"json":{raw}}}' if f.type == "json" else f'{{"float":{raw}}}' if f.type == "float" else raw)

    def two_ways(self, table):
        ends = self.tables[table].ends
        return (ends[0].a, ends[0].b) if ends and ends[0].both_ways else None

    def ask(self, text, parameters):
        answer = self.send(text, parameters)
        self.learn(text)
        if answer.columns is None:
            return f'{{"changed":{answer.changed}}}'
        types = [typed.read_type(c.type) for c in answer.columns]
        columns = json.dumps([[c.name, c.type] for c in answer.columns])
        return f'{{"columns":{columns},"rows":[{",".join(typed.write_row(r, types) for r in answer.rows)}],"changed":{answer.changed}}}'

    def dump(self):
        """Every field of every row. The columns get names of their own, so none can clash with `id`."""
        return '{"tables":{' + ",".join(f"{json.dumps(name)}:[{','.join(self.rows_of(name))}]" for name in self.tables) + "}}"

    def rows_of(self, name):
        fields, ends = self.tables[name].fields, self.two_ways(name) or ()
        plain = [f for f in fields if not several(f) and f.name not in ends]
        columns = ["id as c"] + [f"{f.name}{'.id' if f.type == 'references' else ''} as c{i}" for i, f in enumerate(plain)]
        answer = self.send(f"select {', '.join(columns)} from {name}")
        types = [typed.read_type(c.type) for c in answer.columns or ()]
        found = {}
        for row in answer.rows or ():
            found[row[0].id] = {f.name: typed.write_value(v, t) for f, v, t in zip(plain, row[1:], types[1:])}
        for f in filter(several, fields):
            for id, target in self.targets(name, f, len(found)).items():
                found[id][f.name] = json.dumps(target)
        if ends:
            for id, pair in self.links(name).items():
                found[id] |= {end: json.dumps(row) for end, row in zip(ends, pair)}
        for id, row in found.items():
            yield f'{{"id":"{id}"' + "".join(f",{json.dumps(f.name)}:{row.get(f.name, 'null')}" for f in fields) + "}"

    def targets(self, name, f, rows):
        """The row that each row names, by asking each table about each of its rows."""
        left = {r[0].id for r in self.send(f"select id from {name} where {f.name} is not null").rows or ()} if rows else set()
        found = {}
        for table, _ in f.details:
            for (row,) in (self.send(f"select id from {table}").rows or ()) if left else ():
                query = f"select id from {name} where {f.name} = one({table} where id = $row)"
                for (id,) in self.send(query, {"row": json.dumps(row.id)}).rows or ():
                    found[id.id] = {"table": table, "id": row.id}
                    left.discard(id.id)
        if left:
            raise NotOverHttp(f"{name}.{f.name} names a row that isn't in any table: {sorted(left)}")
        return found

    def links(self, name):
        """Both ends of each two-way link. The answer has every link once from each end."""
        seen = {}
        for link, start, end in self.send(f"select first.id as c, start.id as c1, end.id as c2 from paths({name}, 1)").rows or ():
            seen.setdefault(link.id, set()).add((start.id, end.id))
        found = {}
        for id, orders in seen.items():
            order = self.pairs.get(id)
            found[id] = order if order in orders else min(orders)
        return found


def several(f):
    return f.type == "references" and len(f.details) > 1


def list_of(raw):
    scanner = typed.Scanner([raw])
    found = [scanner.skip() for _ in scanner.items()]
    scanner.end()
    return found


def main():
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    host, _, port = sys.argv[1].rpartition(":")
    password = Path(sys.argv[3]).read_text().removesuffix("\n")
    target = Target(typed.Typed(int(port), sys.argv[2], password, timeout=60, host=host))
    sys.setrecursionlimit(20_000)       # Requests can nest 128 levels, and conformance's parser calls itself a lot.
    for line in sys.stdin:
        print(target.answer(line), flush=True)


if __name__ == "__main__":
    main()
