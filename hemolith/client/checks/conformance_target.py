#!/usr/bin/env python3
"""Answers the questions in conformance/ by asking a server over HTTP.

    python3 conformance/run.py --target "python3 hemolith/client/checks/conformance_target.py HOST:PORT USER PASSWORD_FILE"

It reads `open`, `ask` and `dump` lines, as conformance/format.md describes, and sends what they need with the client
in typed.py. The user has to be an admin, because each `open` gets a database of its own, and the one before it is
removed. It uses conformance's reference to follow which tables and fields there are, and nothing else from there.
Set CONFORMANCE to the folder that holds conformance/ if it isn't the top of this repo.

Values go on to the runner in the server's own digits, because writing one again could tidy up a mistake.

Three things can't be seen from outside:

- Which end of a two-way link was saved as `a`. It gives the order the link was loaded with while both ends are the
  same, and otherwise the row with the smaller ID first. conformance_check.py compares those two as a pair.
- A row that a reference names, if it can be in several tables. It asks each table about each of its rows instead.
- Which tables and fields there are. It asks about each one that a request tried to make, even if the request was refused,
  and about each one that should be gone.
"""

import contextlib
import dataclasses
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

import typed

sys.path.insert(0, os.environ.get("CONFORMANCE") or str(Path(__file__).resolve().parents[3]))

from conformance.reader import BadQuestion, add_tables  # noqa: E402
from conformance.reference import text as language  # noqa: E402
from conformance.reference.errors import Refused as CantParse  # noqa: E402
from conformance.reference.schema import Schema  # noqa: E402
from conformance.reference.structure_text import Alter  # noqa: E402


class NotOverHttp(Exception):
    """Something that can't be sent this way."""


class WrongAnswer(Exception):
    """The server answered, and the answer can't be right whatever the question was."""


def make_empty_database(client, made):
    """Makes a new, empty database for the client to use, and removes the ones that are left in `made`.

    The user has to be an admin. Each name is new, because nobody can be sure that an old one is free again.
    """
    remove_databases(client, made)
    name = f"conformance_{os.getpid()}_{secrets.token_hex(6)}"
    made.append(name)       # First, because it may be there even if no answer comes.
    try:
        manage(client, "create_database", database=name)
    except (typed.Refused, typed.NotRun):
        made.pop()          # This surely made nothing. If there's one of that name, it's somebody else's.
        raise
    client.database = name


def remove_databases(client, made):
    while made:
        try:
            manage(client, "remove_database", database=made[-1])
        except typed.Refused as e:
            if e.code != "unknown_database":
                raise
        made.pop()


def manage(client, action, **fields):
    """Sends a change again only if the server was busy, and surely did nothing."""
    for left in reversed(range(5)):
        try:
            return client.manage(action, **fields)
        except typed.Refused as e:
            if e.status != 503 or not left:
                raise
            time.sleep(e.retry_after or 1)


def sent(raw, meets):
    """A parameter in conformance's form, as the server wants it. Both are JSON text, so no digit is lost.

    `meets` says which kinds of field it's for, as in `params_in`. It's None if the request can't be read, because then the server refuses it
    before it looks at a parameter."""
    # If a row goes somewhere else than JSON too, a row that's there works in both. And so does a list as text, if one of them is a vector.
    only_json = meets is None or meets == {"json"}
    if raw[0] == "[" and meets and "vector" in meets:
        return json.dumps(raw)
    if could_be_a_row(raw) and not only_json:
        return raw
    is_float = raw[0] in "-0123456789" and re.search("[.eE]", raw)
    if raw[0] in "{[" or is_float and only_json:
        return f'{{"json":{raw}}}'
    if is_float:
        return f'{{"float":{raw}}}'      # Without this it would be an exact decimal.
    return raw


def could_be_a_row(raw):
    if raw[0] != "{":
        return False
    parts = typed.members_of(raw, halves=True)
    return set(parts) == {"table", "id"} and all(p[0] == '"' for p in parts.values())


def params_in(tree, tables):
    """Each parameter in a request, with what it meets there: "json" or "vector" if it's set into such a field, and "" for anything else.
    `distance` only takes a vector.

    conformance has one form for a row and for JSON with the same two names. It's only JSON where it's set into a JSON
    field, and a row everywhere else. A list is a vector where it meets one, and JSON everywhere else."""
    if isinstance(tree, language.Param):
        yield tree.name, ""
    elif isinstance(tree, language.Call) and tree.name == "distance":
        for part in tree.args:
            yield from [(part.name, "vector")] if isinstance(part, language.Param) else params_in(part, tables)
    elif isinstance(tree, (list, tuple)):
        for part in tree:
            yield from params_in(part, tables)
    elif dataclasses.is_dataclass(tree):
        for part in dataclasses.fields(tree):
            value = getattr(tree, part.name)
            if part.name == "sets":
                types = {f.name: f.type.name for f in tables[tree.table].fields.values()} if tree.table in tables else {}
                for name, _, given in value:
                    if isinstance(given, language.Param):
                        yield given.name, types.get(name) if types.get(name) in ("json", "vector") else ""
                    else:
                        yield from params_in(given, tables)
            else:
                yield from params_in(value, tables)


class Target:
    def __init__(self, client):
        self.client, self.made = client, []
        self.forget()

    def forget(self):
        """`tried` and `tried_fields` hold every name that a table or a field had, or that a request tried to give one."""
        self.schema, self.pairs, self.tried, self.tried_fields = Schema(), {}, set(), set()

    @property
    def tables(self):
        return self.schema.tables

    def answer(self, line):
        parts = typed.members_of(line, halves=True)     # Half of a character is for the server to refuse.
        try:
            if "open" in parts:
                return self.open(typed.members_of(parts["open"]))
            if "ask" in parts:
                params = typed.members_of(parts["params"], halves=True) if parts.get("params", "null") != "null" else {}
                text = json.loads(parts["ask"])
                meets = self.what_params_meet(text) if params else {}
                return self.ask(text, {name: sent(raw, None if meets is None else meets.get(name, set())) for name, raw in params.items()})
            try:
                return self.dump()
            except Exception:
                # run.py kills this program if it can't give a dump, so the database has to go now.
                with contextlib.suppress(typed.Refused, typed.NotRun, typed.Unsure):
                    remove_databases(self.client, self.made)
                raise
        except typed.Refused as e:
            return self.refusal(e)
        except NotOverHttp as e:
            return error("not_over_http", str(e))
        except WrongAnswer as e:
            return error("wrong_answer", str(e))
        except (typed.NotRun, typed.Unsure) as e:
            return error(f"no_answer_{e.code}", str(e))

    def refusal(self, e):
        # A question that expects a refusal expects that nothing happened, and that the server has no fault of its own.
        # An error after some rows has the status 200, so that one's fine.
        if e.error.get("maybe_done") is not False or e.status >= 500:
            return error("not_a_plain_refusal", f"It came with the status {e.status} and maybe_done is "
                         f"{json.dumps(e.error.get('maybe_done'))}, so it may have happened. It was {e.code}: {e.message}")
        found = {"code": e.code, "message": e.message}
        found |= {k: v for k, v in e.error.get("position", {}).items() if k in ("line", "column")}
        details = e.error.get("details", {})
        if details.get("blockers"):      # The server says more about each than a question asks.
            found["blockers"] = [{k: b.get(k) for k in ("table", "field", "count")} for b in details["blockers"]]
        if "misfits" in details:
            found["misfits"] = details["misfits"]
        return json.dumps({"error": found})

    def send(self, query, parameters=None, path="/query", writes=None):
        """The answer, and each row as the server wrote it. `parameters` holds JSON text already."""
        body = f'{{"database":{json.dumps(self.client.database)},"query":{json.dumps(query)}'
        if parameters:
            body += ',"parameters":{' + ",".join(f"{json.dumps(k)}:{v}" for k, v in parameters.items()) + "}"
        rows, texts = [], []
        with self.client.start((body + "}").encode(), path, writes=writes) as answer:
            for row in answer:
                rows.append(row)
                texts.append(re.sub("[\\r\\n]", " ", answer.answer.text))      # A reply to the runner is one line.
        return answer, rows, texts

    def saved(self, columns, table, more="", parameters=None):
        """Asks what's in the database. The columns get names of their own, so none can clash with `id`."""
        names = ["c", *(f"c{i}" for i in range(len(columns) - 1))]
        query = f"select {', '.join(f'{c} as {n}' for c, n in zip(columns, names))} from {table}{more}"
        answer, rows, texts = self.send(query, parameters, writes=False)
        if [c.name for c in answer.columns] != names:
            raise WrongAnswer(f"{query!r} came back with the columns {[c.name for c in answer.columns]}")
        return rows, texts

    def ids(self, table, more="", parameters=None):
        """The rows that this is true of, by ID. Each can only be there once."""
        found = [row.id for (row,) in self.saved(["id"], table, more, parameters)[0]]
        if len(set(found)) < len(found):
            raise WrongAnswer(f"{table} gave a row twice{' for' + more if more else ''}")
        return found

    def learn(self, text):
        """Follows what a request did to the structure. A name that's gone after it mustn't be there any more."""
        old, self.schema = self.tables, self.after(text)
        self.tried |= set(old) - set(self.tables)
        for name, table in old.items():
            self.tried_fields |= set(table.fields) - set(self.tables[name].fields if name in self.tables else ())

    def after(self, text):
        """The structure as this request leaves it, or as it is if conformance's reference doesn't take the request."""
        try:
            return add_tables(self.schema.copy(), text, changes=True)
        except BadQuestion:
            return self.schema

    def remember(self, text):
        """The names a request tried to give tables and fields. It may not have done it, or not even be a good request."""
        if not re.search(r"\b(create|alter)\b", text, re.I):
            return
        try:
            for s in language.parse(text):
                if isinstance(s, language.Create):
                    self.tried.add(s.table)
                for e in s.edits if isinstance(s, Alter) else ():
                    match e.what:
                        case "rename to":
                            self.tried.add(e.to)
                        case "rename column":
                            self.tried_fields.add(e.to)
                        case "add column":
                            self.tried_fields.add(e.value.name)
        except CantParse:
            for name in re.findall(r"\bcreate\s+table\s+(\w+)", text, re.I):
                try:
                    language.parse(f"select id from {name}")
                    self.tried.add(name)
                except CantParse:
                    pass        # No table can have this name.

    def what_params_meet(self, text):
        """What each parameter meets, or None if the request can't be read."""
        try:
            statements = language.parse(text)
        except CantParse:
            return None
        found = {}
        for name, kind in params_in(statements, self.after(text).tables):
            found.setdefault(name, set()).add(kind)
        return found

    def open(self, given):
        make_empty_database(self.client, self.made)
        self.forget()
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
                for f in self.fields(table):
                    sets.append(f"{f.name} = " + self.value(f, row.get(f.name, "null"), named))
                if table not in self.tables or set(row) - {"id"} - set(self.tables[table].fields):
                    raise NotOverHttp(f"{table} has a row that doesn't fit it.")
                going.append(f"insert into {table} set " + ", ".join(sets))
                ends = self.two_ways(table)
                if ends:
                    self.pairs[json.loads(row["id"])] = tuple(json.loads(row[e]) for e in ends)
        if going:
            changed = self.send("; ".join(going), parameters)[0].changed
            if changed != len(going):
                raise WrongAnswer(f"{len(going)} rows went in, and the answer says {changed}")

    def fields(self, table):
        return tuple(self.tables[table].fields.values()) if table in self.tables else ()

    def needs(self, table, row):
        return {json.loads(row[f.name])["id"] for f in self.fields(table) if several(f) and row.get(f.name, "null") != "null"}

    def value(self, f, raw, named):
        if raw == "null":
            return "null"
        if several(f):
            row = json.loads(raw)
            return f"one({row['table']} where id = {named(json.dumps(row['id']))})"
        if f.type.name == "vector":
            return named(json.dumps(raw))
        return named(f'{{"json":{raw}}}' if f.type.name == "json" else f'{{"float":{raw}}}' if f.type.name == "float" else raw)

    def two_ways(self, table):
        ends = self.tables[table].ends
        return (ends.a, ends.b) if ends and ends.both_ways else None

    def ask(self, text, parameters):
        self.remember(text)
        answer, _, texts = self.send(text, parameters)
        self.learn(text)
        if answer.columns is None:
            return f'{{"changed":{answer.changed}}}'
        columns = json.dumps([[c.name, c.type] for c in answer.columns])
        return f'{{"columns":{columns},"rows":[{",".join(texts)}],"changed":{answer.changed}}}'

    def dump(self):
        """Every field of every row."""
        tables = {name: self.rows_of(name) for name in self.tables}
        for name, table in self.tables.items():
            for field in sorted(self.tried_fields - set(table.fields) - {"id"}):       # Every table has an `id`.
                self.no_field(name, field)
        for name in sorted(self.tried - set(tables)):
            try:
                tables[name] = [f'{{"id":"{id}"}}' for id in self.ids(name)]
            except typed.Refused as e:
                if e.code != "unknown_table":
                    raise
        return '{"tables":{' + ",".join(f"{json.dumps(name)}:[{','.join(rows)}]" for name, rows in tables.items()) + "}}"

    def no_field(self, table, field):
        try:
            self.saved([field], table)
        except typed.Refused as e:
            if e.code not in ("unknown_field", "many_rows"):    # A way back can have the name, and it can be many rows.
                raise
        else:
            raise WrongAnswer(f"{table} has a field called {field} that shouldn't be there.")

    def rows_of(self, name):
        """Each row that the server gave, even if two have the same ID. The runner has to see that."""
        fields, ends = self.fields(name), self.two_ways(name) or ()
        plain = [f for f in fields if not several(f) and f.name not in ends]
        rows, texts = self.saved(["id", *(f.name + (".id" if f.type.name == "row" else "") for f in plain)], name)
        known, more = {row[0].id for row in rows}, {}
        for f in filter(several, fields):
            for id, target in self.targets(name, f, known).items():
                more.setdefault(id, {})[f.name] = json.dumps(target)
        if ends:
            for id, pair in self.links(name).items():
                more.setdefault(id, {}).update({end: json.dumps(row) for end, row in zip(ends, pair)})
        if set(more) - known:
            raise WrongAnswer(f"{name} has no row {sorted(set(more) - known)}, and other answers say that it does")
        found = []
        for row, text in zip(rows, texts):
            said = dict(zip([f.name for f in plain], list_of(text)[1:])) | more.get(row[0].id, {})
            found.append(f'{{"id":"{row[0].id}"' + "".join(f",{json.dumps(f.name)}:{said.get(f.name, 'null')}" for f in fields) + "}")
        return found

    def targets(self, name, f, known):
        """The row that each row names, by asking each table about each of its rows."""
        left = set(self.ids(name, f" where {f.name} is not null")) if known else set()
        found = {}
        for table in f.type.tables:
            for row in self.ids(table) if left - set(found) else ():
                for id in self.ids(name, f" where {f.name} = one({table} where id = $row)", {"row": json.dumps(row)}):
                    if id in found or id not in left:
                        raise WrongAnswer(f"{name}.{f.name} names two rows, or none and one, in {id}")
                    found[id] = {"table": table, "id": row}
        if left - set(found):
            raise WrongAnswer(f"{name}.{f.name} names a row that isn't in any table: {sorted(left - set(found))}")
        return found

    def links(self, name):
        """Both ends of each two-way link. The answer has every link once from each end."""
        seen = {}
        for link, start, end in self.saved(["first.id", "start.id", "end.id"], f"paths({name}, 1)")[0]:
            seen.setdefault(link.id, []).append((start.id, end.id))
        found = {}
        for id, orders in seen.items():
            # A link from a row to itself has one end, so it's there once.
            if sorted(orders) != sorted({orders[0], orders[0][::-1]}):
                raise WrongAnswer(f"A link of {name} should be there once from each end, and it's there as {orders}")
            order = self.pairs.get(id)
            found[id] = order if order in orders else min(orders)
        return found


def error(code, message):
    return json.dumps({"error": {"code": code, "message": message}})


def several(f):
    return f.type.name == "row" and len(f.type.tables) > 1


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
    remove_databases(target.client, target.made)


if __name__ == "__main__":
    main()
