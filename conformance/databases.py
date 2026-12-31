"""SQLite and Postgres, loaded with a question's tables and rows.

The table model here comes straight from the parse tree. It uses nothing from the reference except
its parser, so a mistake in the reference's own idea of a table can't hide.
"""
import csv
import io
import json
import queue
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field
from fractions import Fraction

from .compare import split_type
from .reference import text as t

SHARED, IMAGE = "hemolith-conformance", "postgres:18-alpine"


class SqlError(Exception):
    """The other database refused the query."""


@dataclass
class Table:
    name: str
    fields: dict = field(default_factory=dict)      # name to (type, details)
    ways: dict = field(default_factory=dict)        # name to (table, field), or (table, None) for friends
    ends: tuple | None = None                       # (a, b, whether it goes both ways)
    optional: set = field(default_factory=set)
    uniques: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    defaults: dict = field(default_factory=dict)
    on_delete: dict = field(default_factory=dict)


def tables_from(schema):
    """Reads `create table` text into Tables."""
    made = {}
    statements = [s for s in t.parse(schema) if isinstance(s, t.Create)] if schema.strip() else []     # Not indexes.
    for s in statements:
        table = made[s.table] = Table(s.table)
        for f in s.fields:
            details = f.details
            if f.type == "decimal":
                details = int(details[0].lstrip("0") or 0)
            elif f.type == "vector":
                details = int(details[0]), details[2]
            elif details:
                details = tuple(name for name, _ in details)
            table.fields[f.name] = ("row" if f.type == "references" else f.type, details)
            if f.optional:
                table.optional.add(f.name)
            if f.unique:
                table.uniques.append((f.name,))
            if f.default:
                table.defaults[f.name] = f.default
            table.checks += [c for c, _ in f.checks]
            table.on_delete[f.name] = f.on_delete or "restrict"
        table.uniques += [names for names, _ in s.uniques]
        table.checks += [c for c, _ in s.checks]
        if s.ends:
            table.ends = (s.ends[0].a, s.ends[0].b, s.ends[0].both_ways)
    for s in statements:
        for f in s.fields:
            for target, _ in f.details if f.type == "references" and f.inverse else ():
                made[target].ways[f.inverse] = (s.table, f.name)
        if s.ends and s.ends[0].inverse:
            made[made[s.table].fields[s.ends[0].a][1][0]].ways[s.ends[0].inverse] = (s.table, None)
    return made


def quoted(name):
    return '"' + name.lower() + '"'


def columns_of(name, kind):
    """The SQL columns one field needs, as (column, type name). A reference to several tables needs two."""
    if kind[0] == "row" and len(kind[1]) > 1:
        return [(name.lower() + "_table", "text"), (name.lower() + "_id", "text")]
    return [(name.lower(), "text" if kind[0] in ("row", "enum") else kind[0])]


def split_statements(sql):
    """Splits at semicolons that aren't inside quotes or comments."""
    found = [""]
    for part in re.findall(r"'(?:[^']|'')*'|\"[^\"]*\"|--[^\n]*|;|[^'\";-]+|.", sql, re.DOTALL):
        if part == ";":
            found.append("")
        elif not part.startswith("--"):
            found[-1] += part
    return [s.strip() for s in found if s.strip()]


class SQLite:
    name = "SQLite"
    types = {"int": "integer", "float": "real", "boolean": "integer", "bytes": "blob"}

    def __init__(self):
        self.loaded = {}

    def load(self, key, tables, rows):
        """Makes a database for one data set. `rows` are in the form a dump uses."""
        if key not in self.loaded:
            db = sqlite3.connect(":memory:", isolation_level=None)
            for table in tables.values():
                columns = [("id", "text")] + [c for n, k in table.fields.items() for c in columns_of(n, k)]
                db.execute(f"create table {quoted(table.name)} ("
                           + ", ".join(f'"{n}" {self.types.get(k, "text")}' for n, k in columns) + ', primary key ("id"))')
                for row in rows.get(table.name, ()):
                    values = [row["id"]] + [v for n, k in table.fields.items() for v in self.saved(row.get(n), k)]
                    db.execute(f"insert into {quoted(table.name)} values ({', '.join('?' * len(values))})", values)
            self.loaded[key] = db
        self.db = self.loaded[key]

    def saved(self, value, kind):
        if kind[0] == "row" and len(kind[1]) > 1:
            return [value["table"], value["id"]] if value else [None, None]
        if value is None:
            return [None]
        if kind[0] in ("json", "vector"):       # Neither has a type for vectors, so they're only kept and shown.
            return [json.dumps(value)]
        return [{"int": int, "bytes": bytes.fromhex}.get(kind[0], lambda v: v)(value)]

    def begin(self):
        self.db.execute("begin")

    def end(self):
        if self.db.in_transaction:
            self.db.execute("rollback")

    def run(self, sql):
        """Runs some statements, and gives the rows of the last one."""
        rows = None
        try:
            for statement in split_statements(sql):
                cursor = self.db.execute(statement)
                rows = [list(r) for r in cursor.fetchall()] if cursor.description else None
        except (sqlite3.Error, sqlite3.Warning, OverflowError) as error:
            raise SqlError(str(error)) from None
        return rows

    def forget(self, key):
        found = self.loaded.pop(key, None)
        if found:
            found.close()

    def close(self):
        for key in list(self.loaded):
            self.forget(key)


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True)


class Postgres:
    """One psql session inside a container. It has no network, so nothing outside can reach it. Each run has a container of its
    own, and `keep` uses one that everyone shares and nobody here removes."""
    name = "Postgres"
    types = {"int": "bigint", "float": "double precision", "decimal": "numeric", "boolean": "boolean", "bytes": "bytea",
             "json": "json", "date": "date", "time": "time", "timestamp": "timestamptz", "text": 'text collate "C"'}
    settings = ("--rm", "--network", "none", "--memory", "1g", "-e", f"POSTGRES_PASSWORD={secrets.token_hex(16)}")

    def __init__(self, keep=False):
        self.keep, self.loaded, self.holding, self.psql = keep, {}, None, None
        self.container = SHARED if keep else f"{SHARED}-{secrets.token_hex(6)}"
        self.mark, self.null = f"done-{secrets.token_hex(8)}", f"null-{secrets.token_hex(8)}"
        try:
            self.share() if keep else self.start()
            self.wait()
            self.psql = subprocess.Popen(
                ["docker", "exec", "-i", self.container, "psql", "-X", "-q", "-U", "postgres", "--csv", "-P", f"null={self.null}"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.lines = queue.Queue()
            threading.Thread(target=self.listen, daemon=True).start()
            self.send("set timezone to 'UTC'")
            self.send("set statement_timeout to '20s'")
        except BaseException:       # Ctrl-C too. Nobody else would remove it.
            self.close()
            raise

    def share(self):
        if docker("inspect", self.container).returncode:
            made = docker("run", "-d", "--name", self.container, *self.settings, IMAGE, "-c", "fsync=off")
            if made.returncode and "already in use" not in made.stderr:     # Another run might have just started it.
                raise SqlError(f"Postgres didn't start. {made.stderr.strip()}")

    def start(self):
        """The container stops once nothing holds its input open, and then Docker removes it. So it goes away with this process,
        even if that's killed and never reaches `close`."""
        made = docker("create", "-i", "--name", self.container, *self.settings, "--entrypoint", "sh", IMAGE,
                      "-c", "docker-entrypoint.sh postgres -c fsync=off & cat")
        if made.returncode:
            raise SqlError(f"Postgres didn't start. {made.stderr.strip()}")
        # In a session of its own, so Ctrl-C doesn't reach it before `close` does.
        self.holding = subprocess.Popen(["docker", "start", "-ai", self.container], stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def wait(self):
        for _ in range(300):
            # The first server only sets things up, and it listens on a socket. The real one listens on TCP.
            if docker("exec", self.container, "pg_isready", "-q", "-h", "127.0.0.1").returncode == 0:
                return
            time.sleep(0.1)
        raise SqlError("Postgres didn't start within 30 seconds.")

    def listen(self):
        for line in self.psql.stdout:
            self.lines.put(line.decode())
        self.lines.put(None)

    def send(self, statement):
        self.psql.stdin.write(f"{statement}\n;\n\\echo\n\\echo {self.mark} :ERROR :LAST_ERROR_MESSAGE\n".encode())
        self.psql.stdin.flush()
        found = []
        while True:
            try:
                line = self.lines.get(timeout=30)
            except queue.Empty:
                raise SqlError("Postgres didn't reply within 30 seconds.") from None
            if line is None:
                raise SqlError("The psql session stopped.")
            if line.startswith(self.mark):
                break
            found.append(line)
        failed, _, why = line[len(self.mark) + 1:].strip().partition(" ")
        if failed == "true":
            raise SqlError(why)
        rows = list(csv.reader(io.StringIO("".join(found)[:-1])))
        # psql writes a lone empty text as a blank line.
        return [[None if v == self.null else v for v in row or [""]] for row in rows[1:]] if rows else None

    def load(self, key, tables, rows):
        if any("\0" in v for table in rows.values() for row in table for v in row.values() if isinstance(v, str)):
            raise SqlError("Postgres can't hold text with a NUL in it.")
        if key not in self.loaded:
            self.loaded[key] = f"d{len(self.loaded) + 1}_{secrets.token_hex(3)}"
            self.send(f"create schema {self.loaded[key]}")
            self.send(f"set search_path to {self.loaded[key]}")
            for table in tables.values():
                columns = [("id", "text")] + [c for n, k in table.fields.items() for c in columns_of(n, k)]
                self.send(f"create table {quoted(table.name)} ("
                          + ", ".join(f'"{n}" {self.types.get(k, self.types["text"])}' for n, k in columns)
                          + ', primary key ("id"))')
                values = [", ".join([self.literal(row["id"])] + [self.literal(v) for n, k in table.fields.items()
                                                                 for v in self.saved(row.get(n), k)])
                          for row in rows.get(table.name, ())]
                if values:
                    self.send(f"insert into {quoted(table.name)} values " + ", ".join(f"({v})" for v in values))
        self.send(f"set search_path to {self.loaded[key]}")

    def saved(self, value, kind):
        if kind[0] == "row" and len(kind[1]) > 1:
            return [value["table"], value["id"]] if value else [None, None]
        if kind[0] in ("json", "vector") and value is not None:
            return [json.dumps(value)]
        return ["\\x" + value if kind[0] == "bytes" and value is not None else value]

    def literal(self, value):
        if value is None:
            return "null"
        if isinstance(value, str):
            return "'" + value.replace("'", "''") + "'"
        return f"'{value!r}'" if isinstance(value, float) else str(value).lower()

    def begin(self):
        self.send("begin")

    def end(self):
        self.send("rollback")

    def run(self, sql):
        rows = None
        for statement in split_statements(sql):
            rows = self.send(statement)
        return rows

    def forget(self, key):
        if key in self.loaded:
            self.send(f"drop schema {self.loaded.pop(key)} cascade")

    def close(self):
        if self.psql:
            self.psql.stdin.close()
            self.psql.wait()
            self.psql.stdout.close()
        if not self.keep:
            docker("rm", "-f", "-v", self.container)
        if self.holding:
            self.holding.stdin.close()
            self.holding.wait()


# Turning what comes back into the forms format.md gives. A value that doesn't fit is left alone, so it fails.

class Number(str):
    """A JSON number with a point, kept as text so nothing rounds it."""


def plain(value):
    """JSON that was inside a list, with its numbers back to normal."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return float(value) if isinstance(value, Number) else value


def decode_item(type, raw):
    return plain(raw) if type == "json" or type.startswith("vector(") else decode(type, raw)


def decode(type, raw):
    name, items = split_type(type)
    if raw is None:
        return None
    if name == "list":
        if isinstance(raw, str):
            if re.fullmatch(r"\{[^\"{}]*\}", raw):
                raw = f"[{raw[1:-1]}]"
            raw = json.loads(raw, parse_float=Number)
        if not isinstance(raw, list):
            return raw
        if len(items) == 1:
            return [decode_item(items[0], v) for v in raw]
        return [[decode_item(k, v) for k, v in zip(items, r)] if isinstance(r, list) and len(r) == len(items) else r
                for r in raw]
    if name == "int":
        if isinstance(raw, str) and re.fullmatch(r"-?\d+", raw):
            raw = int(raw)
        return str(raw) if type_is(raw, int) and abs(raw) > 2**53 - 1 else raw
    if name.startswith("decimal"):
        return decimal_form(raw, None if name == "decimal" else int(name[8:-1]))
    if name == "float":
        return float(raw) + 0.0 if isinstance(raw, (str, int, float)) and not isinstance(raw, bool) else raw
    if name == "boolean":
        return {"t": True, "f": False, 1: True, 0: False}.get(raw, raw)
    if name == "bytes":
        return raw.hex() if isinstance(raw, bytes) else raw.removeprefix("\\x") if isinstance(raw, str) else raw
    if name == "timestamp" and isinstance(raw, str):
        return re.sub(r"(\+00(:00)?|Z)$", "Z", raw.replace(" ", "T"))
    if name == "table_and_id" and isinstance(raw, str):
        return dict(zip(("table", "id"), raw.split("/")))
    if name == "json" or name.startswith("vector("):
        return json.loads(raw) if isinstance(raw, str) else raw
    return raw


def type_is(value, kind):
    return isinstance(value, kind) and not isinstance(value, bool)


def decimal_form(raw, places):
    """Exact decimal text with the right number of places. A float is never let in."""
    if type_is(raw, int):
        raw = str(raw)
    if not isinstance(raw, str) or not re.fullmatch(r"-?\d+(\.\d+)?", raw):
        return raw
    value = Fraction(raw)
    if places is None:
        whole, _, part = raw.partition(".")
        part = part.rstrip("0")
        return "0" if value == 0 else whole + (f".{part}" if part else "")
    scaled = abs(value) * 10**places
    if scaled.denominator != 1:
        return raw
    digits = str(scaled.numerator).rjust(places + 1, "0")
    return ("-" if value < 0 else "") + (f"{digits[:-places]}.{digits[-places:]}" if places else digits)
