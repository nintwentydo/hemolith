#!/usr/bin/env python3
"""Lets the conformance questions ask the real server. It starts one, reads the lines that conformance/format.md describes, and sends
each on as an ordinary request over HTTP. Nothing here is special to the questions.

    python3 conformance/run.py --codes hemolith/conform/codes.json --target "python3 hemolith/program/checks/over_http.py --program HEMOLITH"

`questions.py` runs all of them, a few files at once.

Two things the server can't say:

  - Which end of a two-way link was saved first. `dump` gives either, so whoever compares has to take both. `questions.py` does.
  - Which tables and fields there are. So this follows every change to the structure that it passes on, with conformance/reference.
"""

import argparse
import collections
import copy
import dataclasses
import json
import queue
import re
import sys
import threading
from pathlib import Path

from real import WORKSPACE, Real, Refused, build

sys.path.insert(0, str(WORKSPACE))
from conformance import generate  # noqa: E402
from conformance.reader import BadQuestion, add_tables  # noqa: E402
from conformance.reference import text as t  # noqa: E402
from conformance.reference.check import Checker  # noqa: E402
from conformance.reference.errors import Refused as NotAllowed  # noqa: E402
from conformance.reference.schema import Schema  # noqa: E402
from conformance.reference.structure import is_change  # noqa: E402

# What the server says to a request that would leave a text index, because it can't keep one yet. To any other request that's a wrong answer,
# like any other code. `questions.py` says which questions they're in.
NOT_YET = "no_text_indexes"
MAKES_ONE = re.compile(r"\bcreate\s+text\s+index\b", re.I)


class WithoutTextIndexes(generate.Maker):
    """Random requests for this server. They still have vectors."""

    def text_indexes(self, create):
        return []


READY = 3  # databases made ahead, because making one is slow on a busy disk


class Databases:
    """A new database for each question. A thread makes them ahead, and removes the old ones."""

    def __init__(self, server):
        self.server, self.ready, self.old = server, queue.Queue(READY), queue.Queue()
        threading.Thread(target=self.make, daemon=True).start()
        threading.Thread(target=self.remove, daemon=True).start()

    def make(self):
        client, n = self.server.client(timeout=120), 0
        while True:
            n += 1
            try:
                client.manage("create_database", database=f"q{n}")
                self.ready.put(f"q{n}")
            except Refused as e:
                if e.code != "management_busy":
                    self.ready.put(e)
            except OSError as e:
                self.ready.put(e)
                return

    def remove(self):
        client = self.server.client(timeout=120)
        while True:
            name = self.old.get()
            while True:
                try:
                    client.manage("remove_database", database=name)
                    break
                except Refused as e:
                    if e.code != "management_busy":
                        break
                except OSError:
                    return

    def new(self, old):
        if old:
            self.old.put(old)
        name = self.ready.get(timeout=120)
        if isinstance(name, Exception):
            raise name
        return name


def typed(kind, value):
    """A value of a known type, as the server wants a parameter."""
    if value is None:
        return None
    if kind == "row":
        return value if isinstance(value, dict) else {"id": value}
    if kind == "json":
        return {"json": value}
    if kind == "float":
        return {"float": value}
    if kind == "vector":
        return json.dumps(value)
    if kind == "boolean":
        return value
    return {kind: value if isinstance(value, str) else str(value)}


def is_row(value):
    """Whether it's a table's name and an ID, and nothing else."""
    return isinstance(value, dict) and set(value) == {"table", "id"} and all(isinstance(v, str) for v in value.values())


def untyped(value):
    """A parameter from a question. It has no type, so text stays text, and takes the type of whatever it meets."""
    if isinstance(value, float):
        return {"float": value}
    if is_row(value):
        return value
    if isinstance(value, (dict, list)):
        return {"json": value}
    return value


class Target:
    def __init__(self, server):
        self.server, self.client, self.databases, self.name = server, server.client(timeout=60), Databases(server), None

    def ask_server(self, text, parameters=None, params=None):
        """`params` are the parameters as the question has them, for the reference."""
        body = {"database": self.name, "query": text}
        if parameters:
            body["parameters"] = parameters
        made = self.made_with_a_text_index(text, params or {})
        before = self.dump() if made else None
        status, got = self.client.send(json.dumps(body, ensure_ascii=False).encode("utf-8", "surrogatepass"))
        answer = json.loads(got)
        if "error" in answer:
            e = Refused(status, answer["error"])
            e.is_not_yet = bool(made) and status == 400 and e.code == NOT_YET and answer.keys() == {"error"}
            if e.is_not_yet:
                self.check_unchanged(before, made, text)
            raise e
        if answer.pop("complete", None) is not True:
            raise ValueError(f"an answer without its end: {got[:300]}")
        return answer

    # --- what the server can't do yet ---------------------------------------------------------------

    def made_with_a_text_index(self, text, params):
        """The fields that this request makes or puts a text index on, as (table, field, whether it has one), if one of its lists of changes
        leaves a text index. It's empty if there was one already, if the lists drop theirs again, or if the reference refuses any part of it."""
        def fields(schema):
            return {(table.name, f, any(f == on for _, on in table.searched)) for table in schema.tables.values() for f in table.fields}

        def has_one(schema):
            return any(table.searched for table in schema.tables.values())
        if not MAKES_ONE.search(text) or has_one(self.schema):
            return set()
        made, is_left = set(), False
        try:
            checker = Checker(self.schema.copy(), params, text)
            for s in t.parse(text):
                if not is_change(s):
                    checker.changer.end_list()
                    is_left = is_left or has_one(checker.schema)
                checker.statement(s)
                made |= fields(checker.schema)      # Each one, because a later statement can take it away again.
            checker.request(())
        except NotAllowed:
            return set()
        return made - fields(self.schema) if is_left or has_one(checker.schema) else set()

    def check_unchanged(self, before, made, text):
        """The runner asks nothing more of a question that the server can't do yet, so this looks at what the refusal left behind: the rows, and
        each table, field and text index that the request would have made."""
        asks = {}
        for table, field, is_searched in sorted(made):
            if table not in self.schema.tables:
                asks[f"select id from {table}"] = "unknown_table"
            elif field not in self.schema.tables[table].fields:
                asks[f"select id from {table} where {field} is null"] = "unknown_field"
            elif is_searched:
                asks[f"select id from {table} where matches({field}, 'x')"] = "no_text_index"
        for ask, code in asks.items():
            try:
                self.ask_server(ask)
            except Refused as e:
                if e.code == code:
                    continue
            raise ValueError(f"a request was refused, and what it made is there. This isn't refused with {code}: {ask}")

        def in_order(dump):
            return {name: sorted(rows, key=lambda row: row["id"]) for name, rows in dump["tables"].items()}
        if in_order(self.dump()) != in_order(before):
            raise ValueError(f"a request was refused, and the rows changed: {text[:300]}")

    # --- open -------------------------------------------------------------------------------------

    def open(self, schema, rows):
        self.name, self.schema = self.databases.new(self.name), Schema()
        if schema.strip():
            self.ask_server(schema)
            self.schema = add_tables(self.schema, schema, changes=True)
        self.insert({table: [dict(row) for row in given] for table, given in rows.items() if given})

    def insert(self, rows):
        """Every row in one request, so that rows can point at each other."""
        texts, parameters = [], {}

        def value(field, given):
            name = f"p{len(parameters)}"
            parameters[name] = typed(field.type.name, given)
            return f"${name}"

        for table in self.in_order(rows):
            fields = self.schema.tables[table].fields
            for row in rows[table]:
                parts = []
                for name, given in row.items():
                    if name == "id":
                        parameters[f"p{len(parameters)}"] = {"id": given}
                        parts.append(f"id = $p{len(parameters) - 1}")
                    elif given is None:
                        parts.append(f"{name} = null")
                    else:
                        parts.append(f"{name} = {value(fields[name], given)}")
                parts += [f"{name} = null" for name, f in fields.items() if name not in row and f.optional]
                texts.append(f"insert into {table} set {', '.join(parts)}")
        if texts:
            self.ask_server(";\n".join(texts), parameters)

    def in_order(self, rows):
        """Tables that others point at come first, as far as that's possible."""
        left, order = [t for t in self.schema.tables if t in rows], []
        while left:
            free = [t for t in left if not any(points_at(f) & set(left) - {t} for f in self.schema.tables[t].fields.values())] or left[:1]
            order += free
            left = [t for t in left if t not in free]
        return order

    # --- ask --------------------------------------------------------------------------------------

    def ask(self, text, params):
        params = params or {}
        rows = {name for name, value in params.items() if is_row(value)}
        json_ones = rows & self.set_into_json(text, params) if rows else ()
        vectors = self.meet_a_vector(text) if any(isinstance(value, list) for value in params.values()) else ()
        answer = self.ask_server(text, {name: {"json": value} if name in json_ones else json.dumps(value) if name in vectors and isinstance(value, list) else untyped(value)
                                        for name, value in params.items()}, params)
        try:
            self.schema = add_tables(self.schema.copy(), text, changes=True)
        except BadQuestion:
            pass  # The reference doesn't take this text, and the runner says so if it matters.
        if "columns" in answer:
            answer["columns"] = [[c["name"], c["type"]] for c in answer["columns"]]
        return answer

    def set_into_json(self, text, params):
        """The parameters that are only there to set JSON fields. An object with only a table and an ID is JSON there, and a row anywhere
        else. Over HTTP an app has to say which of the two it means, so this says it too."""
        try:
            found = collections.Counter(self.set_into("json", text, t.parse(text)))
        except NotAllowed:
            return set(params)  # It's refused before anyone asks what a parameter means.
        return {name for name, n in found.items() if n == len(re.findall(rf"\${re.escape(name)}\b", text))}

    def meet_a_vector(self, text):
        """The parameters that are set into a vector, or measured from. A list goes there as text. Text is read as JSON if it meets a JSON
        field, so one parameter can still do both."""
        try:
            statements = t.parse(text)
        except NotAllowed:
            return set()
        return set(self.set_into("vector", text, statements)) | set(measured_from(statements))

    def set_into(self, kind, text, statements):
        """The parameter in each `set` that's for a field of this type."""
        schema = copy.deepcopy(self.schema)
        try:
            schema = add_tables(schema, text, changes=True)
        except BadQuestion:
            pass
        changes = [s for s in statements if isinstance(s, (t.Insert, t.Update)) and s.table in schema.tables]
        fields = [(schema.tables[s.table].fields.get(field), value) for s in changes for field, _, value in s.sets]
        return [value.name for field, value in fields if field and field.type.name == kind and isinstance(value, t.Param)]

    # --- dump -------------------------------------------------------------------------------------

    def dump(self):
        return {"tables": {name: self.rows(name, table) for name, table in self.schema.tables.items()}}

    def rows(self, name, table):
        several = [f for f, field in table.fields.items() if len(points_at(field)) > 1]
        ends = (table.ends.a, table.ends.b) if table.ends and table.ends.both_ways else ()
        plain = [f for f in table.fields if f not in several and f not in ends]
        # Every column needs a name of its own, and two references would both be called id.
        asked = [f"{f}.id as c{i}" if points_at(table.fields[f]) else f"{f} as c{i}" for i, f in enumerate(plain)]
        given = self.ask_server(f"select {', '.join(['id', *asked])} from {name}")["rows"]
        found = {id: {"id": id, **dict(zip(plain, values))} for id, *values in given}
        if len(found) != len(given):
            raise ValueError(f"{name} has two rows with one ID")
        for f in several:
            # A dot can't go through these, so this asks each table which of its rows are meant.
            for id, is_missing in self.ask_server(f"select id, {f} is null as m from {name}")["rows"]:
                found[id][f] = None if is_missing else self.target(name, f, table.fields[f], id)
        if ends:
            ways = {id: [] for id in found}
            for id, start, end in self.ask_server(f"select first.id as link, start.id as a, end.id as b from paths({name}, 1)")["rows"]:
                ways[id].append((start, end))
            for id, seen in ways.items():
                # Each link can be followed from both ends, and the two ways have to agree.
                there = seen[0] if seen else (None, None)
                if sorted(seen) != sorted({there, there[::-1]}):
                    raise ValueError(f"the link {id} in {name} can be followed these ways: {seen}")
                found[id] |= dict(zip(ends, there))
        return list(found.values())

    def target(self, name, f, field, id):
        for table in points_at(field):
            # The server refuses a name after `as` that the table has a field for, so these are names no question uses.
            wanted = f"select its_target.id from {table} as its_target where exists({name} as its_row where its_row.id = $id and its_row.{f} = its_target)"
            hit = self.ask_server(wanted, {"id": {"id": id}})["rows"]
            if hit:
                return {"table": table, "id": hit[0][0]}
        raise ValueError(f"{name}.{f} of {id} isn't missing, and no table has its row")


def measured_from(tree):
    """The parameters inside the brackets of every `distance`."""
    if isinstance(tree, (list, tuple)):
        parts = tree
    elif dataclasses.is_dataclass(tree):
        parts = [getattr(tree, field.name) for field in dataclasses.fields(tree)]
        if isinstance(tree, t.Call) and tree.name == "distance":
            yield from (arg.name for arg in tree.args if isinstance(arg, t.Param))
    else:
        return
    for part in parts:
        yield from measured_from(part)


def points_at(field):
    return set(field.type.tables) if field.type.name == "row" else set()


def refusal(e):
    # `not_built` is the runner's own word, so a server that says it is wrong.
    code = "not_built" if getattr(e, "is_not_yet", False) else "not_built, says the server" if e.code == "not_built" else e.code
    error = {"code": code, "message": e.error.get("message", "")}
    if "position" in e.error:
        error |= {"line": e.error["position"]["line"], "column": e.error["position"]["column"]}
    if "blockers" in e.error.get("details", {}):
        error["blockers"] = [{k: b[k] for k in ("table", "field", "count")} for b in e.error["details"]["blockers"]]
    if "misfits" in e.error.get("details", {}):
        error["misfits"] = e.error["details"]["misfits"]
    return {"error": error}


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    given = options.parse_args()
    program = Path(given.program or build()).resolve()
    # The usual limit on work is so high that a busy machine gets to the time limit first, and one question is about work.
    with Real(program, (), work=50_000_000) as server:
        server.start()
        target = Target(server)
        for line in sys.stdin.buffer:
            asked = json.loads(line)
            try:
                if "open" in asked:
                    target.open(asked["open"].get("schema", ""), asked["open"].get("rows", {}))
                    reply = {"ok": True}
                elif "ask" in asked:
                    reply = target.ask(asked["ask"], asked.get("params"))
                else:
                    reply = target.dump()
            except Refused as e:
                reply = refusal(e)
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
