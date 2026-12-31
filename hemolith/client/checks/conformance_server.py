#!/usr/bin/env python3
"""A small server that follows hemolith/wire/README.md, with conformance's reference evaluator behind it.

    conformance_server.py PASSWORD_FILE [MISTAKE]

It prints its port, and stops when its standard input ends. Then it prints how many times it made its mistake, and how
many databases are left.
MISTAKES has them all, and conformance_check.py uses them to see that a wrong server fails.

It's here to try conformance_target.py without building Hemolith, and with a server that's wrong. It has one user, `ann`,
and the only things it can manage are databases. It keeps everything in memory and does one request at a time.
"""

import base64
import copy
import json
import re
import sys
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import typed
import conformance_target  # noqa: F401  (it puts conformance/ on the path)

from conformance.reference import text as language
from conformance.reference.check import Checker
from conformance.reference.errors import Refused as CantParse
from conformance.reference.serve import Server as Reference
from conformance.reference.structure_text import Alter

STATUS = {"unknown_table": 404, "work_limit": 422, "check_failed": 409, "unique_clash": 409, "missing_row": 409, "delete_blocked": 409, "id_taken": 409, "not_one": 409,
          "needs_value": 409}
MISTAKES = {
    "rows": "leaves out a row",
    "places": "drops the places of a decimal",
    "changed": "counts one change too many",
    "code": "refuses with the wrong code",
    "same_row_twice": "gives a saved row twice, the second time with other values",
    "another_column": "gives one more column than it was asked for, when it's asked what's saved",
    "read_changes": "says that reading what's saved changed something",
    "table_left": "leaves a table behind after a refusal",
    "not_shortest": "sends more digits of a float than it has",
    "maybe_done": "refuses, and says that the request may have happened",
    "failed": "refuses with the status for a fault of its own",
    "one_way": "gives a two-way link from one of its ends only",
    "not_empty": "gives a new database what was in the one before it",
    "old_values": "says that a field is empty in every row of a table that has been changed, when it's asked what's saved",
    "field_left": "does nothing when it's told to drop a field, and says that it did",
}
FIELDS = ("database", "query", "parameters", "write_id", "time_limit_ms", "row_limit", "read_only")


class Rows:
    """The parameters of one request that were sent as `{"table": …, "id": …}`.

    The reference is told both rows and JSON in one form, and takes such an object for a row unless it's set into a JSON
    field. Hemolith is told which of the two it is. So here, JSON is never a row. And a row has to have a table that's
    there and a good ID, even where it's only kept as JSON."""

    sent = set()


class AsJson:
    """The parameters of one request that said they're JSON. The reference takes a list for a vector wherever it meets one. Hemolith
    doesn't, if the list says it's JSON."""

    sent = set()


could_be_a_row, as_it_was, could_be_a_vector = Checker.names_a_row, Checker.new_value, Checker.vector


def names_a_row(self, tree):
    return could_be_a_row(self, tree) and tree.name in Rows.sent


def new_value(self, tree, wanted, scope):
    if wanted.name == "json" and names_a_row(self, tree):
        self.reference(tree)
    return as_it_was(self, tree, wanted, scope)


def vector(self, tree, type):
    if isinstance(tree, language.Param) and tree.name in AsJson.sent:
        raise CantParse("type_mismatch", "JSON isn't a vector. Send a vector as text.", tree.at)
    return could_be_a_vector(self, tree, type)


Checker.names_a_row, Checker.new_value, Checker.vector = names_a_row, new_value, vector


def altered_in(query):
    """The tables that a request changes, under the names they have after it."""
    if not re.search(r"\balter\s+table\b", query, re.I):
        return set()
    changes = [s for s in language.parse(query) if isinstance(s, Alter)]
    return {name for s in changes for name in (s.table, *(e.to for e in s.edits if e.what == "rename to"))}


class Refusal(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.error = status, {"code": code, "message": message, "settled": False, "maybe_done": False}


def for_the_reference(name, raw):
    """A parameter from a request, in the form the reference takes, as JSON text."""
    if raw[0] == "[":
        raise Refusal(400, "bad_parameter", f"The parameter {name!r} is a list, and doesn't say what it is.")
    if raw[0] != "{":
        if raw[0] in "-0123456789" and re.search("[.eE]", raw):
            return json.dumps(raw)      # An exact decimal. The reference takes those as text.
        return raw
    parts = typed.members_of(raw, halves=True)
    if set(parts) == {"table", "id"}:
        Rows.sent.add(name)
        return raw
    kind, value = next(iter(parts.items()), ("", ""))
    if len(parts) != 1 or kind not in ("json", "float"):
        # The reference can't be told these types. Only conformance_target.py asks here, and it doesn't send them.
        raise Refusal(400, "not_built", f"The parameter {name!r} has a type that this small server doesn't know.")
    if kind == "json":
        AsJson.sent.add(name)
        return value if value[0] in "{[" else json.dumps(value)
    return value if re.search("[.eE]", value) else value + ".0"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True      # Otherwise each reply waits 40 ms between its headers and its body.

    def do_POST(self):
        try:
            length = self.headers.get("Content-Length", "")
            body = self.rfile.read(int(length)) if length.isdigit() else b""
            self.reply(200, self.answer(body, length))
        except Refusal as e:
            self.reply(e.status, json.dumps({"error": e.error}))

    def answer(self, body, length):
        server = self.server
        if self.path not in ("/query", "/structure", "/manage") or not length.isdigit():
            raise Refusal(400, "bad_request", "This isn't a request.")
        if self.headers.get("Authorization") != "Basic " + base64.b64encode(f"ann:{server.password}".encode()).decode():
            raise Refusal(401, "bad_login", "The name or password is wrong.")
        if self.headers.get("Content-Type") != "application/json" or not self.headers.get("Host"):
            raise Refusal(400, "bad_request", "A header is missing.")
        if self.path == "/manage":
            return self.manage(body)
        try:
            parts = typed.members_of(body.decode(), halves=True)
            parameters = typed.members_of(parts.get("parameters", "{}"), halves=True)
            database, query = json.loads(parts["database"]), json.loads(parts["query"])
        except (ValueError, KeyError) as e:
            raise Refusal(400, "bad_json", f"The body can't be read: {e}") from None
        if set(parts) - set(FIELDS):
            raise Refusal(400, "bad_request", "There's a field that isn't known.")
        with server.lock:
            Rows.sent, AsJson.sent = set(), set()
            given = ",".join(f"{json.dumps(name)}:{for_the_reference(name, raw)}" for name, raw in parameters.items())
            if database not in server.databases:
                raise Refusal(404, "unknown_database", "There's no database of that name.")
            reference = server.databases[database]
            before = copy.deepcopy(reference.db) if server.mistake == "field_left" and " drop column " in query else None
            found = reference.answer(f'{{"ask":{json.dumps(query)},"params":{{{given}}}}}'.encode())
            if "error" in found and server.mistake == "table_left":
                self.leave_a_table(reference, query)
            if "error" not in found and before:
                reference.db = before
                server.made += 1
        if "error" in found:
            raise self.refusal(found["error"], query)
        server.altered |= {(database, name) for name in altered_in(query)}
        self.spoil(database, query, found)
        text = ""
        if "columns" in found:
            rows = json.dumps(found["rows"], ensure_ascii=False)
            if server.mistake == "not_shortest":
                rows = self.longer(rows)
            text = '"columns":' + json.dumps([{"name": n, "type": t} for n, t in found["columns"]]) + ',"rows":' + rows + ","
        return "{" + text + f'"changed":{found["changed"]},"complete":true}}'

    def manage(self, body):
        try:
            parts = {name: json.loads(raw) for name, raw in typed.members_of(body.decode()).items()}
        except ValueError as e:
            raise Refusal(400, "bad_json", f"The body can't be read: {e}") from None
        action, name, server = parts.get("action"), parts.get("database"), self.server
        if set(parts) != {"action", "database"} or action not in ("create_database", "remove_database") or not typed.is_name(name):
            raise Refusal(400, "bad_request", "This small server only makes and removes databases.")
        with server.lock:
            if action == "remove_database":
                if name not in server.databases:
                    raise Refusal(404, "unknown_database", "There's no database of that name.")
                server.last = server.databases.pop(name)
            elif name in server.databases:
                raise Refusal(409, "name_taken", "There's already a database of that name.")
            else:
                left_over = server.mistake == "not_empty" and server.last is not None
                server.databases[name] = server.last if left_over else Reference()
                server.made += left_over
        return '{"complete":true}'

    def spoil(self, database, query, found):
        """Makes the mistake that this server was started with, wherever it fits, and counts it."""
        rows, before = found.get("rows", []), json.dumps(found)
        whats_saved = query.startswith("select id as c")        # That's how conformance_target.py asks.
        match self.server.mistake:
            case "rows" if len(rows) > 3:
                rows.pop()
            case "changed":
                found["changed"] += found["changed"] > 1
            case "places":
                found |= json.loads(re.sub(r'("-?[0-9]+)\.00"', r'\1"', before.replace("decimal(2)", "decimal")))
            case "same_row_twice" if whats_saved and rows and len(rows[0]) > 1:
                rows.insert(0, [rows[0][0], *[None] * (len(rows[0]) - 1)])
            case "another_column" if whats_saved and rows:
                found["columns"].append(["more", "int"])
                found["rows"] = [[*row, 1] for row in rows]
            case "read_changes" if whats_saved:
                found["changed"] = 99
            case "old_values" if whats_saved and (database, query.split(" from ")[-1]) in self.server.altered:
                for row in rows:
                    row[1:] = [None] * len(row[1:])
            case "one_way" if " from paths(" in query and rows:
                found["rows"] = [row for i, row in enumerate(rows) if row[0] not in [r[0] for r in rows[:i]]]
        self.server.made += json.dumps(found) != before

    def longer(self, rows):
        """Each float with all of its digits, which still gives the same float when it's read."""
        def digits(found):
            if found[1] is None:
                return found[0]
            whole = f"{Decimal(float(found[1])):f}"
            self.server.made += whole != found[1]
            return whole
        return re.sub(r'"(?:[^"\\]|\\.)*"|(-?[0-9]+\.[0-9]+(?:e[+-]?[0-9]+)?)', digits, rows)

    def leave_a_table(self, reference, query):
        """Makes the first table of a request that was refused."""
        try:
            tables = [s.table for s in language.parse(query) if isinstance(s, language.Create)]
        except CantParse:
            tables = re.findall(r"\bcreate\s+table\s+(\w+)", query)
        for name in tables[:1]:
            self.server.made += "error" not in reference.answer(json.dumps({"ask": f"create table {name} (n int)"}).encode())

    def refusal(self, error, query):
        mistake = self.server.mistake
        if mistake == "code" and error["code"] == "unknown_field":
            error["code"] = "unknown_table"
            self.server.made += 1
        made = Refusal(STATUS.get(error["code"], 400), error["code"], error["message"])
        if "line" in error:
            before = query.split("\n")[:error["line"]]
            before[-1] = before[-1][:error["column"] - 1]
            start = len("\n".join(before).encode())
            made.error["position"] = {"start": start, "end": start, "line": error["line"], "column": error["column"]}
        if details := {k: error[k] for k in ("blockers", "misfits") if k in error}:
            made.error["details"] = details
        if mistake in ("maybe_done", "failed"):
            self.server.made += 1
            made.status, made.error["maybe_done"] = (500, False) if mistake == "failed" else (made.status, True)
        return made

    def reply(self, status, text):
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if self.headers.get("Hemolith-Request"):
            self.send_header("Hemolith-Request", self.headers["Hemolith-Request"])
        # A big answer goes in chunks, as the real server does it.
        big = len(body) > 2_000
        self.send_header(*(("Transfer-Encoding", "chunked") if big else ("Content-Length", str(len(body)))))
        self.end_headers()
        self.wfile.write(b"".join(b"%x\r\n%b\r\n" % (len(p), p) for p in (body[i:i + 1_500] for i in range(0, len(body), 1_500))) + b"0\r\n\r\n" if big else body)

    def log_message(self, *_):
        pass


class ConformanceServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, password, mistake=""):
        if mistake not in ("", *MISTAKES):
            raise SystemExit(f"There's no mistake called {mistake!r}. They are: {', '.join(MISTAKES)}")
        super().__init__(("127.0.0.1", 0), Handler)
        self.mistake, self.made = mistake, 0        # What to get wrong, and how often it has.
        self.altered = set()                        # Each table that was changed, with its database.
        self.password, self.databases, self.last, self.lock = password, {}, None, threading.Lock()


if __name__ == "__main__":
    sys.setrecursionlimit(20_000)
    threading.stack_size(256 * 1024 * 1024)      # The reference calls itself a lot for a deep request.
    made = ConformanceServer(Path(sys.argv[1]).read_text().removesuffix("\n"), *sys.argv[2:3])
    print(made.server_port, flush=True)
    threading.Thread(target=made.serve_forever, daemon=True).start()
    sys.stdin.read()
    print(made.made, len(made.databases), flush=True)
