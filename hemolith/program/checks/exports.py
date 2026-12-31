#!/usr/bin/env python3
"""Checks exports with things that aren't written in Blood: Python, and Postgres if you give it one.

    python3 hemolith/program/checks/exports.py [--program HEMOLITH] [--rows 2000] [--seed N] [--only WORDS] [--postgres CONTAINER]

Python makes random rows with every type at its edges, sends them to the real server over HTTP, and keeps its own copy. That copy is
what everything else is compared with, exactly:

  files      what Python reads in the export
  postgres   what Postgres gives back after `to_postgres.py`, and the answers to some questions that both databases can do.
             CONTAINER is a Docker container that runs Postgres.
  loaded     what a new server gives back over HTTP after `load` and `load-users`, and what each user can do there
  again      a second export, from the new server: the same bytes
  repeats    writes sent again to the new server, with the IDs they had on the old one
  damage     changes to every file, files that aren't files, and a new export under an old name
  tricks     files that someone changed on purpose, with checksums that fit
  later      users from before a table was dropped and made again
  older      loads and full checks beside a database that an older copy of the server's list doesn't know, or has as half made
  links      a link in every place where a command makes something. It has to leave what the link leads to alone
  in use     loads into a folder that someone uses for something else. It has to stay as it was
  warnings   what worked and still needs saying, such as a database with no tables. And names that aren't UTF-8, which are refused
  reshaped   tables whose structure was changed while they had rows, over and over
  leftovers  files that an interrupted load left. The next load removes those, and nothing else
  own files  a changed byte in the server's own files. `check` has to notice, or nothing may be different
  killed     exports and loads killed at a random moment
  naming     loads killed while the new database gets its name, and just after the program says that it's done
"""

import argparse
import collections
import hashlib
import json
import math
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from datetime import time as clock
from decimal import Decimal
from pathlib import Path

import plug
from real import ANY_DISK, WORKSPACE, Digits, Real, Refused, build, uuid7

STRUCTURE = """
create type Size as enum ('small', 'it''s "big"', 'café');
create table Person (code text unique, nick text optional, up references Person optional on delete set null, named by code);
create table Place (name text, x int, y int, constraint spot unique (x, y));
create table Kinds (
  t text, t2 text optional, b boolean, b2 boolean optional, y bytes, y2 bytes optional, j json, j2 json optional,
  s Size, s2 Size optional, o enum ('a', 'b') optional default 'b', n int, n2 int optional unique,
  d decimal(2), d0 decimal(0) optional, d28 decimal(28) optional, f float, f2 float optional,
  day date, day2 date optional, at time, at2 time optional, made timestamp default now(), made2 timestamp optional,
  v vector(3), v2 vector(2, euclidean) optional, v3 vector(16000, dot) optional,
  one references Person optional on delete cascade, any references Person | Place | Kinds optional on delete set null,
  check (n2 != 0));
create index on Kinds (day, n desc);
create table Knows (a references Person, b references Person, since date optional, between a and b inverse friends, unique (a, b), check (a != b));
create table Moves (start references Place on delete cascade, stop references Place on delete cascade, cost int, from start to stop);
create table line (n int);
create table Empty (a int)
"""

# Each table's fields: the name, the type, and what it can point at. `?` is for optional.
FIELDS = {
    "Person": {"code": "text", "nick": "text?", "up": "ref?"},
    "Place": {"name": "text", "x": "int", "y": "int"},
    "Kinds": {"t": "text", "t2": "text?", "b": "boolean", "b2": "boolean?", "y": "bytes", "y2": "bytes?", "j": "json", "j2": "json?",
              "s": "size", "s2": "size?", "o": "letter?", "n": "int", "n2": "int?", "d": "decimal2", "d0": "decimal0?", "d28": "decimal28?",
              "f": "float", "f2": "float?", "day": "date", "day2": "date?", "at": "time", "at2": "time?", "made": "timestamp",
              "made2": "timestamp?", "v": "vector3", "v2": "vector2?", "v3": "vector16000?", "one": "ref?", "any": "any?"},
    "Knows": {"a": "ref", "b": "ref", "since": "date?"},
    "Moves": {"start": "ref", "stop": "ref", "cost": "int"},
    # Whatever a script calls its own things, someone has a table with that name.
    "line": {"n": "int"},
    "Empty": {"a": "int"},
}

problems = []


def check(is_right, what):
    if not is_right:
        problems.append(what)
        print("PROBLEM ", str(what)[:900], flush=True)
    return is_right


# --- Random rows ---------------------------------------------------------------------------------

BITS = ["", "a", '"', "\\", "\n", "\r\n", "\t", "\x01", "\x02", "\x08\x0c", "\x1f", "\x7f", "é", "日本", "😀", "\u2028", "\ufeff", "null",
        '{"id":', ",", "}", "\\u0041", "\\.", "  ", "plain words ", "'", "$$", "%s"]


def some_text(rng):
    text = "".join(rng.choice(BITS) for _ in range(rng.randrange(6)))
    return text * rng.randrange(1, 3000) if rng.random() < 0.01 else text


def some_json(rng, deep=0):
    kind = rng.randrange(8 if deep < 4 else 6)
    if kind == 6:
        return [some_json(rng, deep + 1) for _ in range(rng.randrange(4))]
    if kind == 7:
        return {some_text(rng)[:20]: some_json(rng, deep + 1) for _ in range(rng.randrange(4))}
    return (None, True, False, some_text(rng), rng.randrange(-10**6, 10**6), rng.choice((2**63 - 1, -2**63, 0)))[kind]


def some_int(rng):
    edge = rng.choice((0, 2**53, -2**53, 2**63 - 3, -2**63 + 3))
    return edge + rng.randrange(-3, 3) if rng.random() < 0.3 else rng.randrange(-10**rng.randrange(1, 18), 10**rng.randrange(1, 18))


def some_decimal(rng, places):
    whole = rng.choice((0, 1, -1, 10**28 - 1, 1 - 10**28, rng.randrange(-10**6, 10**6), rng.randrange(-10**27, 10**27)))
    return Decimal(whole).scaleb(-places)


def some_float(rng):
    x = rng.choice((0.0, 0.1, -1.5, 5e-324, 1.7976931348623157e308, -2.2250738585072014e-308, 1e16, 1e21, 123456789.125, rng.uniform(-1e9, 1e9), rng.random() * 10**rng.randrange(-300, 300)))
    return x


def narrow(x):
    """A 32-bit float, as Hemolith makes one: from a 64-bit one."""
    return struct.unpack("<f", struct.pack("<f", x))[0]


# The largest and the smallest, one that needs nine digits, and the two whose shortest text isn't the usual one.
AWKWARD = [struct.unpack("<f", struct.pack("<I", bits))[0] for bits in (0, 0x7F7FFFFF, 0xFF7FFFFF, 1, 0x80000001, 0x50000000, 0x15AE43FD, 0x15AE43FE, 0x3DCCCCCD)]


def some_vector(rng, length):
    """Never all zeros, because cosine can't use that. Half of the numbers are any bits that make a number."""
    any_bits = (struct.unpack("<f", struct.pack("<I", rng.getrandbits(32)))[0] for _ in range(3 * length))
    any_bits = (x for x in any_bits if x and math.isfinite(x))
    found = tuple(rng.choice(AWKWARD) if rng.random() < 0.5 else next(any_bits, 1.5) for _ in range(length))
    return found if any(found) else (1.0,) + found[1:]


def some_time(rng):
    whole = rng.choice((0, 86_399_999_999, rng.randrange(86_400) * 10**6, rng.randrange(86_400 * 10**6)))
    return (datetime(2000, 1, 1) + timedelta(microseconds=whole)).time()


def some_date(rng):
    return rng.choice((date.min, date.max, date(1970, 1, 1), date.fromordinal(rng.randrange(1, date.max.toordinal() + 1))))


def some_moment(rng):
    return datetime.combine(some_date(rng), some_time(rng), timezone.utc)


def value(rng, kind, ids, seen):
    if kind.endswith("?"):
        if rng.random() < 0.3:
            return None
        kind = kind[:-1]
    if kind == "ref":
        return rng.choice(ids) if ids else None
    return {"text": some_text, "int": some_int, "boolean": lambda r: r.random() < 0.5, "bytes": lambda r: r.randbytes(r.randrange(40)), "json": lambda r: some_json(r) or [],
            "size": lambda r: r.choice(("small", 'it\'s "big"', "café")), "letter": lambda r: r.choice("ab"), "float": some_float,
            "decimal2": lambda r: some_decimal(r, 2), "decimal0": lambda r: some_decimal(r, 0), "decimal28": lambda r: some_decimal(r, 28),
            "vector3": lambda r: some_vector(r, 3), "vector2": lambda r: some_vector(r, 2), "vector16000": lambda r: None,
            "date": some_date, "time": some_time, "timestamp": some_moment, "any": lambda r: r.choice(seen)}[kind](rng)


def make_rows(rng, count):
    """Every table, as {ID: {field: value}}. A reference to one of several tables is (table, ID)."""
    all_rows = {table: {} for table in FIELDS}

    def new_id():
        # A UUIDv7 with a time from any year so far.
        n = rng.choice((0, 1, rng.randrange(1_798_000_000_000))) << 80 | 7 << 76 | rng.getrandbits(12) << 64 | 2 << 62 | rng.getrandbits(62)
        text = f"{n:032x}"
        return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))

    people, places, taken = [], [], set()
    for i in range(count // 2):
        row = {"code": f"{i}{some_text(rng)[:100]}", "nick": value(rng, "text?", None, None), "up": value(rng, "ref?", people, None)}
        people.append(new_id())
        all_rows["Person"][people[-1]] = row
    for i in range(count // 10):
        places.append(new_id())
        all_rows["Place"][places[-1]] = {"name": some_text(rng), "x": i, "y": some_int(rng)}
    seen = [("Person", i) for i in people[:50]] + [("Place", i) for i in places[:50]]
    for _ in range(count):
        row = {name: value(rng, kind, people, seen) for name, kind in FIELDS["Kinds"].items()}
        if row["n2"] in taken or row["n2"] == 0:
            row["n2"] = None
        taken.add(row["n2"])
        mine = new_id()
        all_rows["Kinds"][mine] = row
        if len(seen) < 150:
            seen.append(("Kinds", mine))
    # One is enough, because it's 200 KB as text.
    all_rows["Kinds"][mine]["v3"] = some_vector(rng, 16_000)
    pairs = set()
    for _ in range(count):
        a, b = rng.choice(people), rng.choice(people)
        if a == b or (a, b) in pairs or (b, a) in pairs:
            continue
        pairs.add((a, b))
        all_rows["Knows"][new_id()] = {"a": a, "b": b, "since": value(rng, "date?", None, None)}
    for _ in range(count):
        all_rows["Moves"][new_id()] = {"start": rng.choice(places), "stop": rng.choice(places), "cost": rng.randrange(1000)}
    for _ in range(3):
        all_rows["line"][new_id()] = {"n": some_int(rng)}
    return all_rows


def parameter(kind, v):
    """What to send for a value, with its type said out loud."""
    kind = kind.rstrip("?")
    if v is None:
        return None
    if kind == "ref":
        return {"id": v}
    if kind == "any":
        return {"table": v[0], "id": v[1]}
    if kind.startswith("vector"):
        return json.dumps(v)        # Plain text, which takes the field's type.
    name = {"size": "enum", "letter": "enum"}.get(kind, "decimal" if kind.startswith("decimal") else kind)
    return {name: {"int": str, "bytes": bytes.hex, "decimal": lambda d: f"{d:f}", "float": repr, "date": date.isoformat, "time": clock.isoformat,
                   "timestamp": datetime.isoformat}.get(name, lambda x: x)(v)}


def send_rows(client, rows, table, database="shop", at_once=40):
    ids = list(rows)
    for i in range(0, len(ids), at_once):
        words, sent = [], {}
        for k, mine in enumerate(ids[i:i + at_once]):
            row = rows[mine]
            sent[f"i{k}"] = {"id": mine}
            for name, kind in FIELDS[table].items():
                sent[f"{name}_{k}"] = parameter(kind, row[name])
            words.append(f"insert into {table} set id = $i{k}, " + ", ".join(f"{name} = ${name}_{k}" for name in FIELDS[table]))
        client.ask("; ".join(words), sent, database=database)


# --- Reading it back -----------------------------------------------------------------------------

def moment(text):
    assert text.endswith("Z"), text
    return datetime.fromisoformat(text[:-1]).replace(tzinfo=timezone.utc)


def exact(kind, v, is_file):
    """A value from an export, or from an answer over HTTP, as Python's own. It fails if it's written in any other way."""
    kind = kind.rstrip("?")
    if v is None:
        return None
    if kind == "int":
        assert type(v) is (int if abs(int(v)) < 2**53 else str), f"{v!r} is written the wrong way"
        return int(v)
    if kind.startswith("decimal"):
        assert type(v) is str and len(v.partition(".")[2]) == int(kind[7:]), f"{v!r} is written the wrong way"
        return Decimal(v)
    if kind == "float":
        assert type(v) in (float if is_file else Digits, int), f"{v!r} is written the wrong way"
        return float(v)
    if kind.startswith("vector"):
        assert type(v) is list and len(v) == int(kind[6:]) and all(type(x) in (float if is_file else Digits, int) for x in v), f"{v!r:.200} is written the wrong way"
        return tuple(narrow(float(x)) for x in v)
    if kind == "json":
        return json.loads(v) if is_file else v
    if kind == "any":
        return (v["table"], v["id"])
    return {"bytes": bytes.fromhex, "date": date.fromisoformat, "time": clock.fromisoformat, "timestamp": moment}.get(kind, lambda x: x)(v)


def same(what, found, expected):
    """Compares whole tables, and says where the first few differences are."""
    if not check(found.keys() == expected.keys(), f"{what}: {len(expected.keys() - found.keys())} rows are missing, and {len(found.keys() - expected.keys())} are new"):
        return
    wrong = [(mine, name, found[mine].get(name), v) for mine, row in expected.items() for name, v in row.items()
             if name not in found[mine] or type(found[mine][name]) is not type(v) or found[mine][name] != v]
    check(not wrong, f"{what}: {len(wrong)} values are different, such as {wrong[:1]}")
    check(all(found[mine].keys() == row.keys() for mine, row in expected.items()), f"{what}: a row has other fields")


def same_tables(what, found, expected):
    if check(found.keys() == expected.keys(), f"{what}: the tables are {list(found)}"):
        for table in expected:
            same(f"{what}, {table}", found[table], expected[table])


def read_files(folder):
    """An export, with nothing but Python."""
    about = json.loads((folder / "export.json").read_text("utf-8"))
    tables = {}
    kinds = {f["name"]: f["type"] for t in about["tables"] if t["table"] == "Kinds" for f in t["fields"]}
    check(kinds["v"] == "vector(3)" and kinds["v2"] == "vector(2, euclidean)" and kinds["v3"] == "vector(16000, dot)", f"export.json says the vectors are {kinds}")
    for t in about["tables"]:
        lines = (folder / t["file"]).read_bytes().split(b"\n")
        assert lines.pop() == b"" and len(lines) == t["rows"]
        rows = [json.loads(line) for line in lines]
        tables[t["table"]] = {row.pop("id"): {name: exact(FIELDS[t["table"]][name], v, True) for name, v in row.items()} for row in rows}
        assert len(tables[t["table"]]) == t["rows"]
    return tables


def read_server(client, targets, database="shop"):
    """Everything over HTTP. `targets` are the rows that `any` points at. Each has to be found by way of its index too."""
    tables = {}
    for table, fields in FIELDS.items():
        if table == "Knows":
            # A link that goes both ways comes back as two paths, and nothing says which way round it was saved.
            answer = client.ask("select first.id as id, start.id as a, end.id as b, first.since as since from paths(Knows, 1)", database=database, time_limit_ms=120_000)
            check(len(answer["rows"]) == 2 * len({row[0] for row in answer["rows"]}), "Knows: a link doesn't go both ways")
            tables[table] = {row[0]: {"ends": {row[1], row[2]}, "since": exact("date?", row[3], False)} for row in answer["rows"]}
            continue
        asked = [f"{name}.id as {name}" if kind.rstrip("?") in ("ref", "any") else name for name, kind in fields.items()]
        answer = client.ask(f"select id, {', '.join(asked)} from {table}", database=database, time_limit_ms=120_000)
        tables[table] = {row[0]: {name: exact(kind, v, False) for (name, kind), v in zip(fields.items(), row[1:])} for row in answer["rows"]}
    for table, target in targets:
        found = client.ask(f"select id from Kinds where any = one({table} where id = $i)", {"i": {"id": target}}, database=database)["rows"]
        check(sorted(mine for (mine,) in found) == sorted(mine for mine, row in tables["Kinds"].items() if row["any"] == (table, target)), f"looking for what points at {target} in {table} gives other rows")
    return tables


def either_way(rows):
    """The rows as `read_server` can see them."""
    return {**rows, "Knows": {mine: {"ends": {row["a"], row["b"]}, "since": row["since"]} for mine, row in rows["Knows"].items()}}


# --- Postgres ------------------------------------------------------------------------------------

def to_sql(folder, works=True):
    made = subprocess.run([sys.executable, WORKSPACE / "hemolith/export/to_postgres.py", folder], capture_output=True)
    check((made.returncode == 0) == works, f"to_postgres.py ended with {made.returncode}: {made.stderr.decode()[-400:]}")
    return made


class Postgres:
    def __init__(self, container):
        self.container, self.name = container, f"check_{os.getpid()}"
        self.psql("postgres", f"create database {self.name}")

    def psql(self, database, sql):
        ran = subprocess.run(["docker", "exec", "-i", self.container, "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-qAt", "--single-transaction" if database != "postgres" else "-q", database],
                             input=sql if isinstance(sql, bytes) else sql.encode(), capture_output=True, timeout=600)
        if ran.returncode:
            raise SystemExit(f"Postgres said: {ran.stderr.decode()[-900:]}")
        return ran.stdout.decode()

    def load(self, folder):
        self.psql(self.name, to_sql(folder).stdout)

    def read(self):
        """Everything, through Postgres's own way of writing JSON."""
        tables = {}
        for table, fields in FIELDS.items():
            columns = ["id"]
            for name, kind in fields.items():
                kind = kind.rstrip("?")
                q = f'"{name}"'
                columns.append({"bytes": f"encode({q}, 'hex')", "json": f"{q}::text", "any": f'case when {q} is null then null else json_build_object(\'table\', "{name}_table", \'id\', {q}) end',
                                "timestamp": f"to_char({q} at time zone 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')", "int": f"case when abs({q}::numeric) < 2^53::numeric then to_json({q}) else to_json({q}::text) end",
                                "float": f"{q}"}.get(kind, f"{q}::text" if kind.startswith("decimal") else f"{q}::float8[]" if kind.startswith("vector") else q) + f" as {q}")
            rows = [json.loads(line) for line in self.psql(self.name, f'select row_to_json(each_row) from (select {", ".join(columns)} from "{table}") each_row').split("\n")[:-1]]
            tables[table] = {row.pop("id"): {name: exact(fields[name], v, True) for name, v in row.items()} for row in rows}
        return tables

    def ask(self, sql):
        return [json.loads(line) for line in self.psql(self.name, f"select row_to_json(each_row) from ({sql}) each_row").split("\n")[:-1]]

    def close(self):
        self.psql("postgres", f"drop database {self.name}")


# The same questions, in Hemolith's words and in Postgres's.
QUESTIONS = [
    ("select count(*) as n, min(d0) as least, max(d28) as most from Kinds", 'select count(*) n, min(d0)::text least, max(d28)::text most from "Kinds"'),
    ("select sum(d) as s, sum(n) as t from Kinds where d < 1000000 and d > -1000000 and n < 1000000000 and n > -1000000000", 'select sum(d)::text s, sum(n) t from "Kinds" where d < 1000000 and d > -1000000 and n < 1000000000 and n > -1000000000'),
    ("select min(day) as a, max(day2) as b, count(at2) as c from Kinds", 'select min(day) a, max(day2) b, count(at2) c from "Kinds"'),
    ("select s, count(*) as n from Kinds group by s order by n, s", 'select s, count(*) n from "Kinds" group by s order by n, array_position(array[\'small\', \'it\'\'s "big"\', \'café\'], s)'),
    ("select count(*) as n from Kinds where one.up.nick is not null", 'select count(*) n from "Kinds" k join "Person" p on p.id = k.one join "Person" u on u.id = p.up where u.nick is not null'),
    ("select start.x as x, count(*) as n, sum(cost) as c from Moves group by start.x order by x limit 50", 'select p.x, count(*) n, sum(cost) c from "Moves" m join "Place" p on p.id = m.start group by p.x order by p.x limit 50'),
    ("select count(*) as n from paths(Knows, 1) where start.code < end.code", 'select count(*) n from "Knows" k join "Person" a on a.id = k.a join "Person" b on b.id = k.b'),
]


# --- Checks --------------------------------------------------------------------------------------

def run(server, *words):
    return server.command(*words, works=False)


def works(server, *words):
    ran = run(server, *words)
    check(ran.returncode == 0, f"hemolith {words} said: {ran.stderr}")
    return ran.stderr


def refused(server, says, *words):
    """It has to say what's wrong, and end with 1 rather than fall over."""
    ran = run(server, *words)
    check(ran.returncode == 1 and says in ran.stderr and "trap" not in ran.stderr, f"hemolith {[str(w) for w in words]} ended with {ran.returncode} and said: {ran.stderr[-400:]}. It should say: {says}")
    return ran.stderr


# As long as a name can be. Postgres cuts off anything after that.
LONG = "l" * 63


def make_people(server, admin):
    admin.manage("create_database", database="vault")
    admin.ask(f"create table Secret (n int); create table Old (n int); create table Odd (a references Secret | Odd optional, a_table text optional, {LONG} references Secret | Odd optional); "
              f"insert into Secret set n = 1; insert into Odd set a_table = 'mine', a = one(Secret where n = 1), {LONG} = one(Secret where n = 1)", database="vault")
    everywhere = {"allow": "export", "all_databases": True}
    roles = {
        "all sorts": [{"allow": "read", "database": "shop", "all_tables": True}, {"allow": "add", "database": "shop", "table": "Person"}, {"allow": "delete", "database": "shop", "table": "Moves"}],
        'odd "name" é\n': [{"allow": "structure", "database": "shop"}, {"allow": "export", "database": "vault"}],
        "secrets": [{"allow": "change", "database": "vault", "table": "Secret"}, {"allow": "read", "database": "vault", "table": "Old"}, everywhere],
        "nothing": [],
    }
    for name, permissions in roles.items():
        admin.manage("create_role", role=name)
        if permissions:
            admin.manage("grant", role=name, permissions=permissions)
    for name, given, kind in (("reader", ["all sorts"], "ordinary"), ("keeper", ["nothing"], "manager"), ("both: %", ["all sorts", "secrets"], "ordinary"), ("second", [], "admin"), ("nobody", [], "ordinary")):
        server.passwords[name] = admin.manage("create_user", user=name, roles=given, kind=kind)["password"]
    for role in ("secrets", 'odd "name" é\n'):
        admin.manage("allow_handing_out", user="keeper", role=role)
    server.passwords["made"] = server.client("keeper").manage("create_user", user="made", roles=["secrets"])["password"]
    admin.ask("drop table Old", database="vault")


def what_each_can_do(server):
    """What each user is told, for a list of things to try. None of them changes anything."""
    tries = [("shop", "select count(*) as n from Person"), ("shop", "select count(*) as n from Moves"), ("shop", "delete from Moves where cost = -1"), ("shop", "delete from Person where code = 'nobody has this'"),
             ("shop", "create table Person (a int)"), ("vault", "select n from Secret"), ("vault", "update Secret set n = 1 where n = 2"), ("vault", "create table Secret (a int)")]
    found = {}
    for name in server.passwords:
        c = server.client(name)
        for database, query in tries:
            try:
                answer = c.ask(query, database=database)
                found[name, query] = (answer.get("rows"), answer["changed"])
            except Refused as e:
                found[name, query] = (e.code, e.error["message"])
        for action in ("list_users", "list_roles", "list_databases"):
            try:
                found[name, action] = c.manage(action)
            except Refused as e:
                found[name, action] = e.code
    return found


def sealed(folder, change):
    """Changes the text of export.json, and gives it a checksum that fits."""
    path = folder / "export.json"
    text = change(path.read_text("utf-8"))
    start = text[:text.rindex('  "sha256": "')]
    path.write_text(f'{start}  "sha256": "{hashlib.sha256(start.encode()).hexdigest()}"\n}}\n', "utf-8")


def altered(folder, name, change):
    """Changes the lines of a file, and puts what fits in export.json."""
    path = folder / name
    data = path.read_bytes()
    lines = change(data.splitlines(keepends=True))
    path.write_bytes(b"".join(lines))
    old, new = ((len(d.splitlines()), len(d), hashlib.sha256(d).hexdigest()) for d in (data, path.read_bytes()))
    count = "rows" if name.startswith("rows/") else "lines"
    facts = '"file": "%s", "%s": %d, "bytes": %d, "sha256": "%s"'
    before, after = facts % (name, count, *old), facts % (name, count, *new)

    def swap(text):
        assert before in text, before
        return text.replace(before, after)
    sealed(folder, swap)


def check_damage(server, export, rng):
    folder = server.folder / "damaged"

    def each(what, says, change, commands=("quick-check", "full-check", "load")):
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(export, folder, symlinks=True)
        change()
        for command in commands:
            refused(server, says, *(("load", server.data, "broken", folder) if command == "load" else (command, folder)))
        check(not Path(f"{folder}.full-check").exists(), f"{what}: the throwaway database is still there")

    files = [p.relative_to(export) for p in sorted(export.rglob("*")) if p.is_file()]
    for name in files:
        path = folder / name

        def flip():
            data = bytearray(path.read_bytes())
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
            path.write_bytes(data)

        def cut():
            path.write_bytes(path.read_bytes()[:-rng.randrange(1, path.stat().st_size + 1)])

        def fifo():
            path.unlink()
            os.mkfifo(path)

        def link():
            path.unlink()
            path.symlink_to(export / name)

        only_quick = ("quick-check",)
        if (export / name).stat().st_size:
            each(f"a flipped bit in {name}", "", flip, only_quick)
            each(f"{name} cut short", "", cut, only_quick)
        each(f"no {name}", "", path.unlink, only_quick)
        each(f"a pipe as {name}", "", fifo)
        each(f"a link as {name}", "", link, only_quick)
    each("no export.json", "export.json", lambda: (folder / "export.json").unlink())
    each("a link as the folder of the rows", "rows: It isn't a folder", lambda: (shutil.move(folder / "rows", server.folder / "elsewhere"), (folder / "rows").symlink_to(server.folder / "elsewhere")))
    shutil.rmtree(server.folder / "elsewhere")
    each("a newer form", "newer", lambda: sealed(folder, lambda t: t.replace('"hemolith_export": 1', '"hemolith_export": 2')))
    each("one more row in the list", "", lambda: sealed(folder, lambda t: t.replace('"rows": 0', '"rows": 1', 1)))
    check("broken" not in works_text(server, "databases", server.data), "an export that was refused left a database")
    # Some computers put files of their own in every folder. `export.json` doesn't list it, so nothing reads it.
    shutil.rmtree(folder)
    shutil.copytree(export, folder)
    (folder / "rows/.DS_Store").write_bytes(b"\0")
    works(server, "full-check", folder)


def check_tricks(server, export, pg):
    """Everything here passes the quick check, because the checksums fit."""
    folder = server.folder / "tricked"
    places = next(name for name in (f"rows/{n}-Place.jsonl" for n in range(9)) if (export / name).exists())

    def fresh(change):
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(export, folder)
        change()
        works(server, "quick-check", folder)

    # Only loading it can tell.
    for says, change in (("points at a row that isn't in the export", lambda: altered(folder, places, lambda lines: lines[1:])),
                         ("the same ID as another one", lambda: altered(folder, places, lambda lines: lines + lines[:1])),
                         ("This line is too long", lambda: altered(folder, places, lambda lines: lines + [b"x" * 17_000_000 + b"\n"])),
                         ("old IDs", lambda: sealed(folder, lambda t: re.sub(r'"id_limit": \d+', '"id_limit": 281474976710656', t))),
                         ("old IDs", lambda: sealed(folder, lambda t: re.sub(r'"write_id_floor": "[^"]+"', '"write_id_floor": "00000000-0000-7000-8000-000000000000"', t)))):
        fresh(change)
        refused(server, says, "full-check", folder)
        refused(server, says, "load", server.data, "broken", folder)
    names = works_text(server, "databases", server.data).split()
    check("broken" not in names, "an export that was refused left a database")
    check(len(list((server.data / "databases").iterdir())) == len(names), "a load that was refused left its files")
    # A name can't make the terminal do anything.
    fresh(lambda: sealed(folder, lambda t: t.replace('"database": "shop"', '"database": "a\\u001b[31m\\nb"')))
    said = works(server, "load", server.data, "renamed", folder)
    check("\x1b" not in said and "a\\u{1b}[31m\\u{a}b" in said, f"the name went to the terminal as it is: {said!r}")
    works(server, "remove-database", server.data, "renamed")
    # An export from a computer with its clock 20 years ahead.
    ahead = uuid7(int((time.time() + 20 * 365 * 86400) * 1000))
    fresh(lambda: sealed(folder, lambda t: re.sub(r'"write_id_floor": "[^"]+"', f'"write_id_floor": "{ahead}"', t)))
    check("later than this computer's clock" in works(server, "full-check", folder), "nobody hears that a clock is wrong")
    # Nothing in the files can turn into a command for Postgres.
    for change in (lambda: altered(folder, places, lambda lines: lines + [b"\\.\n", b"create table hacked (a int);\n"]),
                   lambda: altered(folder, places, lambda lines: lines + [b"\x01\n"]),
                   lambda: sealed(folder, lambda t: t.replace('"type": "text"', '"type": "text); create table hacked (a int); --"', 1)),
                   lambda: sealed(folder, lambda t: t.replace('"type": "decimal(2)"', '"type": "decimal(2)); create table hacked (a int); --)"', 1)),
                   lambda: sealed(folder, lambda t: t.replace('"name": "nick"', '"name": "n\\" int); create table hacked (a int); --"', 1)),
                   lambda: sealed(folder, lambda t: t.replace('"name": "nick"', '"name": "n\'"', 1))):
        fresh(change)
        sql = to_sql(folder, works=False).stdout
        check(b"hacked" not in sql, "to_postgres.py passed on a command from the files")
        if pg:
            ran = subprocess.run(["docker", "exec", "-i", pg.container, "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-qAt", "--single-transaction", pg.name], input=sql, capture_output=True)
            check(ran.returncode != 0 and pg.ask("select count(*) n from pg_tables where schemaname = 'public'") == [{"n": 0}], f"Postgres kept a part of an export that was refused: {ran.stderr[-300:]}")


def check_later(program, old, export, people):
    """The users are from before a table was dropped and made again. Nobody can use the new one with a permission for the old one."""
    old.start()
    old.client().ask("drop table Odd with data; drop table Secret with data; create table Secret (n int); insert into Secret set n = 7", database="vault")
    old.stop()
    vault = old.folder / "vault later"
    works(old, "export", old.data, "vault", vault)
    with Real(program, databases=(), there=(Path(tempfile.mkdtemp(prefix="hemolith-real-", dir=os.environ.get("CHECK_FOLDER"))).resolve(), old.passwords)) as new:
        new.is_mine = True
        works(new, "load", new.data, "shop", export)
        works(new, "load", new.data, "vault", vault)
        said = works(new, "load-users", new.data, people)
        check("Left out 1 permission" in said and "'secrets' could change 'Secret' in 'vault'" in said, f"load-users didn't say what it left out: {said}")
        new.start()
        for name, may in (("ann", True), ("both: %", False), ("made", False)):
            try:
                new.client(name).ask("update Secret set n = 8 where true", database="vault")
                check(may, f"{name} can change a table that isn't the one they could change before")
            except Refused as e:
                check(not may, f"{name}: {e}")
        new.stop()


def file_sums(folder):
    return {str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def check_older(program, old, vault):
    """Someone put back an older copy of `users`, which has the list. A load may only ever delete what that same load made."""
    with Real(program, databases=(), there=(Path(tempfile.mkdtemp(prefix="hemolith-real-", dir=os.environ.get("CHECK_FOLDER"))).resolve(), old.passwords)) as new:
        new.is_mine = True
        users, databases, copies = new.data / "users", new.data / "databases", new.folder / "copies"
        broken = new.folder / "broken"
        shutil.copytree(vault, broken)
        # The same row twice is only noticed once there are files for the new database.
        altered(broken, "rows/1-Secret.jsonl", lambda lines: lines + lines)

        def put_back(name):
            shutil.rmtree(users)
            shutil.copytree(copies / name, users)

        works(new, "load", new.data, "one", vault)
        shutil.copytree(users, copies / "before")
        # This copy is from the middle of the load, when the list has the database as half made.
        process = subprocess.Popen([new.program, "load", str(new.data), "two", str(vault), ANY_DISK], stderr=subprocess.DEVNULL)
        while not (databases / "2").exists() and process.poll() is None:
            time.sleep(0.0005)
        process.send_signal(signal.SIGSTOP)
        check(not any(p.name.startswith("database.") for p in (databases / "2").iterdir()), "the copy was taken too late to show anything")
        shutil.copytree(users, copies / "during")
        process.send_signal(signal.SIGCONT)
        check(process.wait() == 0, "the second load failed")
        shutil.copytree(users, copies / "after")
        two = file_sums(databases / "2")
        for name in ("before", "during"):
            put_back(name)
            said = works(new, "load", new.data, "three", vault)
            check("don't belong to any database" in said and ": 2." in said, f"{name}: nothing was said about folder 2: {said}")
            # Only the second list has it as something to delete, and it isn't the folder that the list means.
            check(("The folder databases/2 stays" in said) == (name == "during"), f"{name}: wrong about whether folder 2 stays: {said}")
            made = sorted(p.name for p in databases.iterdir())
            refused(new, "same ID", "load", new.data, "four", broken)
            refused(new, "same ID", "full-check", broken)
            check(sorted(p.name for p in databases.iterdir()) == made, f"{name}: a load that failed left something, or took something: {made}")
            # This one deletes everything that the list says is on its way out.
            works(new, "remove-database", new.data, "three")
            check(sorted(p.name for p in databases.iterdir()) == ["1", "2"], f"{name}: there should be two folders")
            check(file_sums(databases / "2") == two, f"{name}: the files of the second database changed")
        put_back("after")
        for name in ("one", "two"):
            works(new, "export", new.data, name, new.folder / name)
            rows = new.folder / name / "rows"
            check(rows.exists() and file_sums(rows) == file_sums(vault / "rows"), f"'{name}' lost rows")


def check_links(program, old, vault):
    with Real(program, databases=(), there=(Path(tempfile.mkdtemp(prefix="hemolith-real-", dir=os.environ.get("CHECK_FOLDER"))).resolve(), old.passwords)) as new:
        new.is_mine = True
        works(new, "load", new.data, "one", vault)
        # It's a real database, so whatever looks inside would find what it expects.
        kept = new.folder / "kept"
        shutil.copytree(new.data / "databases" / "1", kept)
        before = file_sums(kept)
        tries = {
            "out": ("export", new.data, "one", new.folder / "out"), "out.partial": ("export", new.data, "one", new.folder / "out"),
            "people": ("export-users", new.data, new.folder / "people"), "people.partial": ("export-users", new.data, new.folder / "people"),
            "work": ("full-check", vault, new.folder / "work"), "work/": ("full-check", vault, f"{new.folder}/work/"),
        }
        for name, words in tries.items():
            for target in (kept, new.folder / "nowhere"):
                link = new.folder / name.rstrip("/")
                link.symlink_to(target)
                refused(new, "already" if name != "work/" or target == kept else "File exists", *words)
                check(link.is_symlink() and not (new.folder / "nowhere").exists(), f"{words[0]} did something to a link at {name}")
                link.unlink()
        # The next database can't have the number of a link, whether the load works or not.
        broken = new.folder / "broken"
        shutil.copytree(vault, broken)
        altered(broken, "rows/1-Secret.jsonl", lambda lines: lines + lines)
        link = new.data / "databases" / "2"
        link.symlink_to(kept)
        works(new, "load", new.data, "two", vault)
        refused(new, "same ID", "load", new.data, "three", broken)
        works(new, "remove-database", new.data, "two")
        check(link.is_symlink() and sorted(p.name for p in link.parent.iterdir()) == ["1", "2"], f"there should be a folder and a link: {sorted(link.parent.iterdir())}")
        check(file_sums(kept) == before, "something changed what a link leads to")


def check_in_use(program, old, vault, people):
    """`load` and `load-users` make a server if there isn't one. That can't be in with someone else's files, whatever those are called."""
    with Real(program, databases=(), there=(Path(tempfile.mkdtemp(prefix="hemolith-real-", dir=os.environ.get("CHECK_FOLDER"))).resolve(), old.passwords)) as new:
        new.is_mine = True
        theirs = new.folder / "theirs"
        theirs.write_text("keep this")
        for i, names in enumerate((["notes.txt"], ["users/log0", "users/log1"], ["users/data.new"], ["users/data.new -> theirs", "users/log0"], ["databases/"], ["users/"], [".hidden"], ["export.json"], ["lock"])):
            folder = new.folder / f"used {i}"
            for name in names:
                path = folder / name.split(" -> ")[0]
                path.parent.mkdir(parents=True, exist_ok=True)
                if name.endswith("/"):
                    path.mkdir()
                elif "->" in name:
                    path.symlink_to(theirs)
                else:
                    path.write_text("keep this too")
            before = sorted((str(p.relative_to(folder)), p.is_symlink() or p.is_dir() or p.read_text()) for p in folder.rglob("*"))
            half = all(name.split("/")[0] in ("users", "databases") and "/" in name for name in names)
            said = refused(new, "something in it already", "load", folder, "shop", vault)
            check(("only half made" in said) == half, f"loading into a folder with {names} says {said}")
            refused(new, "something in it already", "load-users", folder, people)
            after = sorted((str(p.relative_to(folder)), p.is_symlink() or p.is_dir() or p.read_text()) for p in folder.rglob("*") if p.name != "lock" or "lock" in names)
            check(after == before, f"a load changed a folder with {names} in it: {after}")
        check(theirs.read_text() == "keep this", "a load wrote through a link")
        # An empty folder is fine, and so is one that isn't there, with others above it that aren't either.
        (new.folder / "empty").mkdir()
        for folder in (new.folder / "empty", new.folder / "a" / "b" / "c"):
            works(new, "load", folder, "shop", vault)
            check("nothing wrong" in works(new, "check", folder, "shop"), f"{folder} isn't right")


def check_warnings(program, vault):
    """What worked and still needs saying. Each of these is easy to take for good news."""
    with Real(program, databases=("empty",)) as new:
        empty, lone = new.folder / "empty", new.folder / "lone.json"
        said = [works(new, *words) for words in (("export", new.data, "empty", empty), ("quick-check", empty), ("full-check", empty), ("load", new.data, "again", empty), ("check", new.data, "empty"))]
        check(all("has no tables" in one for one in said), f"nothing says that a database has no tables: {said}")
        ahead = new.folder / "ahead"
        shutil.copytree(vault, ahead)
        later = uuid7(int(time.time() * 1000) + 86_400_000)
        sealed(ahead, lambda text: re.sub(r'"write_id_floor": "[^"]+"', f'"write_id_floor": "{later}"', text))
        said = [works(new, *words) for words in (("full-check", ahead), ("load", new.data, "ahead", ahead), ("full-check", vault))]
        check(["later than this computer's clock" in one for one in said] == [True, True, False], f"a clock that was ahead: {said}")
        other = new.folder / "other"
        works(new, "load", other, "empty", empty)
        check("this server has no users" in works(new, "export-users", other, lone), "export-users doesn't say that there are no users")
        check("none of them is an admin" in works(new, "load-users", other, lone), "load-users doesn't say that nobody is an admin")
        # The program sees another name than the one that was typed.
        odd, before = os.fsencode(new.folder) + b"/caf\xe9", sorted(p.name for p in new.folder.iterdir())
        for words in (("export", new.data, "empty", odd), ("export", new.data, b"caf\xe9", new.folder / "x"), ("load", new.data, b"caf\xe9", empty), ("load", odd, "empty", empty), ("quick-check", odd),
                      ("full-check", odd), ("full-check", empty, odd), ("check", odd), ("check", new.data, b"caf\xe9"), ("export-users", new.data, odd), ("load-users", new.data, odd)):
            ran = subprocess.run([new.program, *words], capture_output=True)
            check(ran.returncode == 1 and b"UTF-8" in ran.stderr, f"{words} isn't UTF-8, and it ended with {ran.returncode}: {ran.stderr}")
        check(sorted(p.name for p in new.folder.iterdir()) == before, "a name that isn't UTF-8 made a file")


def check_reshaped(program, rng):
    """Changes tables that have rows, and adds, changes and deletes rows in between. Some rows are still saved the way they were before
    several of the changes, and an export has to give each one as it is now. Python makes the same changes to its own copy."""
    grades, kinds = ["low", "mid", "high"], {"Shelf": {"name": "text"}, "Part": {"code": "text", "n": "int", "size": "int", "grade": "size", "shelf": "ref?"}, "Other": {"a": "int"}}
    rows, count, looks = {"Shelf": {}, "Part": {}, "Other": {uuid7(): {"a": 1}}}, 0, 0
    called = {mine: mine for mine in rows}  # what each one's table is called now

    def any_value(name, kind):
        nonlocal count
        count += 1
        if name in ("code", "name"):
            return f"{count} {some_text(rng)[:50]}"
        if name == "size":
            return rng.randrange(-10**6, 10**6) if kind == "int" else Decimal(rng.randrange(-10**8, 10**8)).scaleb(-2)
        return rng.choice(grades) if name == "grade" else value(rng, kind, list(rows["Shelf"]), None)

    def ask(words, **given):
        client.ask(words, {name: parameter(kind, v) for name, (kind, v) in given.items()})

    def write(table, how_many):
        """New rows, and then changes to a few old ones and the end of a few."""
        mine = kinds[table]
        for _ in range(how_many):
            row, new = {name: any_value(name, kind) for name, kind in mine.items()}, uuid7()
            ask(f"insert into {called[table]} set id = $i, " + ", ".join(f"{name} = ${name}" for name in mine), i=("ref", new), **{name: (mine[name], v) for name, v in row.items()})
            rows[table][new] = row
        for old in rng.sample(list(rows[table]), 3):
            name = rng.choice(list(mine))
            rows[table][old][name] = v = any_value(name, mine[name])
            ask(f"update {called[table]} set {name} = $v where id = $i", i=("ref", old), v=(mine[name], v))
        old = rng.choice(list(rows[table]))
        ask(f"delete from {called[table]} where id = $i", i=("ref", old))
        del rows[table][old]
        for row in rows["Part"].values() if table == "Shelf" else ():
            row["shelf"] = None if row["shelf"] == old else row["shelf"]

    def change(words, kind=None, **to):
        """Runs a change, and gives each part what it now has in each field. `kind` is the type of a field that's new or has another one."""
        ask(words)
        for name, now in to.items():
            if now is None:
                del kinds["Part"][name]
            else:
                kinds["Part"][name] = kind or kinds["Part"][name]
            for row in rows["Part"].values():
                if now is None:
                    del row[name]
                else:
                    row[name] = now(row)
        write("Shelf", 4)
        write("Part", 12)

    def renamed(old, new):
        kinds["Part"][new] = kinds["Part"].pop(old)
        for row in rows["Part"].values():
            row[new] = row.pop(old)

    def seen(client, database):
        found = {}
        for mine, table in called.items():
            asked = [f"{name}.id as {name}" if kind.rstrip("?") == "ref" else name for name, kind in kinds[mine].items()]
            found[table] = {row[0]: {name: exact(kind, v, False) for (name, kind), v in zip(kinds[mine].items(), row[1:])} for row in client.ask(f"select id, {', '.join(asked)} from {table}", database=database)["rows"]}
        return found

    def look(when):
        """Exports what's there now, reads the files, loads them in the new server, and compares each with Python's copy."""
        nonlocal client, looks
        looks += 1
        name, export, again = f"look{looks}", old.folder / f"export{looks}", old.folder / f"again{looks}"
        expected = {called[mine]: all_there for mine, all_there in rows.items()}
        same_tables(f"reshaped, the old server {when}", seen(client, "shop"), expected)
        old.stop()
        if looks > 1:
            new.stop()
        works(old, "check", old.data)
        works(old, "export", old.data, "shop", export)
        works(old, "full-check", export)
        found, kinds_of = {}, {called[mine]: fields for mine, fields in kinds.items()}
        for table in json.loads((export / "export.json").read_text("utf-8"))["tables"]:
            read = [json.loads(line) for line in (export / table["file"]).read_bytes().splitlines()]
            found[table["table"]] = {row.pop("id"): {field: exact(kinds_of[table["table"]][field], v, True) for field, v in row.items()} for row in read}
        same_tables(f"reshaped, the files {when}", found, expected)
        works(new, "load", new.data, name, export)
        works(new, "check", new.data)
        works(new, "export", new.data, name, again)
        for path in sorted(p for p in export.rglob("*") if p.is_file() and p.name != "export.json"):
            check(path.read_bytes() == (again / path.relative_to(export)).read_bytes(), f"reshaped: {path.name} is different the second time, {when}")
        new.start()
        same_tables(f"reshaped, the new server {when}", seen(new.client(timeout=120), name), expected)
        old.start()
        client = old.client(timeout=120)

    with Real(program) as old, Real(program, databases=()) as new:
        old.start()
        client = old.client(timeout=120)
        ask("create type Grade as enum ('low', 'mid', 'high'); create table Shelf (name text unique); "
            "create table Part (code text unique, n int, size int, grade Grade, shelf references Shelf optional on delete set null); create table Other (a int); insert into Other set id = $i, a = 1", i=("ref", *rows["Other"]))
        write("Shelf", 8)
        write("Part", 30)
        change("alter table Part add column price decimal(2) default 1.50", "decimal2", price=lambda row: Decimal("1.50"))
        change("alter table Part add column note text optional", "text?", note=lambda row: None)
        change("alter table Part alter column price set default 9.99")
        # The same name again, for something else.
        change("alter table Part drop column n with data; alter table Part add column n text default 'new'", "text", n=lambda row: "new")
        grades.append("top")
        change("alter type Grade add value 'top'")
        look("before any row was written again")
        grades.remove("mid")
        change("update Part set grade = 'low' where grade = 'mid'; alter type Grade drop value 'mid'", grade=lambda row: "low" if row["grade"] == "mid" else row["grade"])
        grades[grades.index("high")] = "best"
        change("alter type Grade rename value 'high' to 'best'", grade=lambda row: "best" if row["grade"] == "high" else row["grade"])
        change("alter table Part alter column size type decimal(2)", "decimal2", size=lambda row: Decimal(row["size"]).quantize(Decimal("0.01")))
        change("update Part set note = '' where note is null; alter table Part alter column note drop optional, add unique (code, size), add check (size > -10000000)", "text", note=lambda row: row["note"] or "")
        change("create index on Part (price desc, code); drop table Other with data; create table Other (a text)")
        renamed("note", "remark")
        change("alter table Part rename column note to remark")
        ask("alter table Part rename to Item")
        called["Part"] = "Item"
        kinds["Other"], rows["Other"] = {"a": "text"}, {}
        look("at the end")
        # Now every row was written in the newest form. These leave them behind again.
        change("alter table Item add column late int default 7, add column later text optional", "int", late=lambda row: 7)
        kinds["Part"]["later"] = "text?"
        for row in rows["Part"].values():
            row.setdefault("later", None)
        write("Part", 5)
        look("after two more fields")
        some = next(iter(rows["Part"].values()))
        client = new.client(timeout=120)
        for words in ("insert into Item set code = $c, size = 1, grade = 'top', remark = ''", "insert into Item set code = 'x', size = -10000000, grade = 'top', remark = ''",
                      "insert into Item set code = 'x', size = 1, grade = 'mid', remark = ''", "insert into Item set code = 'x', size = 1, grade = 'top'"):
            try:
                client.ask(words, {"c": {"text": some["code"]}} if "$c" in words else {}, database="look3")
                check(False, f"reshaped: this worked on the new server: {words}")
            except Refused:
                pass
        client.ask("insert into Item set code = 'x', size = 1, grade = 'top', remark = ''", database="look3")
        check(client.ask("select price, n, late from Item where code = 'x'", database="look3")["rows"] == [["9.99", "new", 7]], "reshaped: a new row gets other defaults")
        return sum(map(len, rows.values()))


def check_own_files(program, old, export, rng, times):
    """Changes one byte in a server's files. `check` has to notice, or the export that comes after has to be the same as before."""
    names = [p.relative_to(old.data) for p in sorted(old.data.rglob("*")) if p.is_file() and p.stat().st_size]
    before = {p.name: p.read_bytes() for p in sorted((export / "rows").iterdir())}
    noticed, same = collections.Counter(), collections.Counter()

    def one(name, at, bit):
        folder = Path(tempfile.mkdtemp(prefix="hemolith-own-", dir=os.environ.get("CHECK_FOLDER"))).resolve()
        try:
            shutil.copytree(old.data, folder / "data")
            with open(folder / "data" / name, "r+b") as f:
                f.seek(at)
                byte = f.read(1)[0]
                f.seek(at)
                f.write(bytes([byte ^ 1 << bit]))
            ran = run(old, "check", folder / "data")
            check(ran.returncode in (0, 1) and "trap" not in ran.stderr, f"{name}, byte {at}, bit {bit}: check ended with {ran.returncode}: {ran.stderr[-300:]}")
            if ran.returncode:
                check("damaged" in ran.stderr or "Can't open" in ran.stderr, f"{name}, byte {at}, bit {bit}: {ran.stderr[-300:]}")
                noticed[str(name)] += 1
                return
            same[str(name)] += 1
            works(old, "export", folder / "data", "shop", folder / "export")
            after = {p.name: p.read_bytes() for p in sorted((folder / "export" / "rows").iterdir())}
            # A write was made after the first export, and that one went into Empty.
            check({k: v for k, v in after.items() if "Empty" not in k} == {k: v for k, v in before.items() if "Empty" not in k},
                  f"{name}, byte {at}, bit {bit}: check says that nothing's wrong, and rows are different")
        finally:
            shutil.rmtree(folder)

    def any_change(name):
        data = (old.data / name).read_bytes()
        # Most of a log is zeros that nobody has used yet.
        used = [n for n in range(0, len(data), 4096) if data[n:n + 4096].strip(b"\0")] or [0]
        start = rng.choice(used)
        return name, rng.randrange(start, min(start + 4096, len(data))), rng.randrange(8)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda job: one(*job), [any_change(names[i % len(names)]) for i in range(times)]))
        # Old pages that nothing uses any more aren't empty, and a small database's file is mostly those. So it can take a few more tries.
        for wanted in ("users/data", "databases/1/data"):
            for _ in range(10):
                if not noticed[wanted]:
                    list(pool.map(lambda job: one(*job), [any_change(Path(wanted)) for _ in range(8)]))
            check(noticed[wanted], f"no changed byte in {wanted} was noticed")
    print("own files: noticed", dict(noticed), "and no difference from", dict(same))


def works_text(server, *words):
    ran = run(server, *words)
    check(ran.returncode == 0, f"hemolith {words} said: {ran.stderr}")
    return ran.stdout


def check_killed(server, export, rng, times):
    """Kills exports and loads. There's all of it or none of it, and the server's folder still works."""
    began = time.monotonic()
    works(server, "load", server.data, "timed", export)
    took = time.monotonic() - began
    works(server, "remove-database", server.data, "timed")
    # The database can have changed since `export` was made.
    works(server, "export", server.data, "shop", server.folder / "whole")
    whole = file_sums(server.folder / "whole" / "rows")
    counts = {"export": [0, 0], "load": [0, 0]}
    for i in range(times):
        for kind in counts:
            out, name = server.folder / f"killed {i}", f"killed {i}"
            words = ("export", server.data, "shop", out) if kind == "export" else ("load", server.data, name, export, ANY_DISK)
            process = subprocess.Popen([server.program, *map(str, words)], stderr=subprocess.DEVNULL)
            time.sleep(rng.random() * took)
            process.send_signal(signal.SIGKILL)
            is_done = process.wait() == 0
            if kind == "export":
                is_there = out.exists()
                if is_there:
                    works(server, "quick-check", out)
                    check(file_sums(out / "rows") == whole, "an export that was killed has its name, and it isn't whole")
                elif Path(f"{out}.partial").exists() and run(server, "quick-check", f"{out}.partial").returncode == 0:
                    # It was killed after the last file and before the new name, so nothing can be missing.
                    works(server, "full-check", f"{out}.partial")
                    check(file_sums(Path(f"{out}.partial") / "rows") == whole, "a partial export passed, and it isn't whole")
                shutil.rmtree(out, ignore_errors=True)
                shutil.rmtree(f"{out}.partial", ignore_errors=True)
            else:
                is_there = name in works_text(server, "databases", server.data).split("\n")
                if is_there:
                    works(server, "check", server.data, name)
                    works(server, "remove-database", server.data, name)
            check(is_there or not is_done, f"{kind} said it had finished, and there's nothing there")
            counts[kind][is_there] += 1
    print(f"killed: (nothing there, all of it there) = {counts}")


def has_its_files(journal, seen):
    """Whether the load has finished the files of the new database, in a folder that isn't one of the `old` ones. Then it flushes the
    folder of all the databases, opens the new one, and gives it its name. `seen` is what this knew last time."""
    for number, (_, _, path, *_) in enumerate(plug.records(journal)):
        if number < seen["records"]:
            continue
        seen["records"] = number + 1
        path = Path(path)
        seen["files"] |= path.name == "data" and path.parent.parent.name == "databases" and path.parent.name not in seen["old"]
        if seen["files"] and path.name == "databases":
            return True
    return False


def check_leftovers(server, export):
    """Kills one more load, so that there are files of a database that never was. The next load has to remove them, and nothing else."""
    for theirs in ((), ("sort", "data.new", "notes.txt")):
        leave_one(server, export, theirs)
    print("leftovers: gone at the next load, and someone else's files stayed")


def leave_one(server, export, theirs):
    """`theirs` are files that someone puts beside what the killed load left. Some have a name that Hemolith uses, or used."""
    folder = server.data / "databases"
    before = {p.name for p in folder.iterdir()}
    process = subprocess.Popen([server.program, "load", str(server.data), "never", str(export), ANY_DISK], stderr=subprocess.DEVNULL)
    while process.poll() is None and not any((p / "data").exists() for p in folder.iterdir() if p.name not in before):
        time.sleep(0.001)
    process.send_signal(signal.SIGKILL)
    process.wait()
    left = {p.name for p in folder.iterdir()} - before
    if "never" in works_text(server, "databases", server.data).split("\n"):
        works(server, "remove-database", server.data, "never")
        check(False, "the load ended before it could be killed")
        return
    check(left, "a load that was killed left nothing, so this shows nothing")
    # It had its `data` by then, so it was done with `data.new`.
    for name in theirs:
        for each in left:
            (folder / each / name).write_text("mine")
    said = works(server, "load", server.data, "next", export)
    names = [n for n in works_text(server, "databases", server.data).split("\n") if n]
    if theirs:
        for each in left:
            has = {p.name: p.read_bytes() for p in (folder / each).iterdir()} if (folder / each).exists() else {}
            check(has == {name: b"mine" for name in theirs}, f"beside what a killed load left were {theirs}, and now there's {sorted(has)}")
            check(f"databases/{each} stays" in said, f"nothing says that databases/{each} is still there: {said}")
            shutil.rmtree(folder / each, ignore_errors=True)
    there = {p.name for p in folder.iterdir()}
    check(not left & there, f"a load left what an earlier one didn't finish: {sorted(left & there)}")
    check(len(there) == len(names), f"there are {len(names)} databases, and the folders are {sorted(there)}")
    works(server, "remove-database", server.data, "next")
    check(len(list(folder.iterdir())) == len(names) - 1, "a removed database left its folder")


def check_naming(server, export, rng, times):
    """Kills loads at the very end. Once a load has said that it's done, the database is there and has every row."""
    library = plug.build(server.folder)
    rows = file_sums(export / "rows")
    counts = {"while it gets its name": [0, 0], "just after it's done": [0, 0]}
    for i in range(times):
        for when in counts:
            name, journal = f"named {i}", server.folder / "journal"
            journal.unlink(missing_ok=True)
            old = {p.name for p in (server.data / "databases").iterdir()}
            # Slower flushes make the last part long enough to hit.
            env = {**os.environ, "LD_PRELOAD": str(library), "PLUG_ROOT": str(server.data), "PLUG_JOURNAL": str(journal), "PLUG_SLOW": "20 /"}
            process = subprocess.Popen([server.program, "load", str(server.data), name, str(export), ANY_DISK], stderr=subprocess.PIPE, env=env)
            if when == "just after it's done":
                said = process.stderr.readline()
                check(said.startswith(b"Loaded "), f"load said: {said}")
                time.sleep(rng.random() * 0.03)
            else:
                while not journal.exists() and process.poll() is None:
                    time.sleep(0.001)
                seen = {"records": 0, "files": False, "old": old}
                with open(journal, "rb") as f:
                    while not has_its_files(f, seen):
                        if process.poll() is not None:
                            check(False, "the load ended before it could be killed")
                            break
                        time.sleep(0.001)
                time.sleep(rng.random() * 0.5)
            process.send_signal(signal.SIGKILL)
            said = process.communicate()[1]
            is_there = name in works_text(server, "databases", server.data).split("\n")
            check(is_there or (when != "just after it's done" and b"Loaded " not in said), "load said that it was done, and there's nothing there")
            if is_there:
                works(server, "check", server.data, name)
                out = server.folder / "named again"
                works(server, "export", server.data, name, out)
                check(file_sums(out / "rows") == rows, f"a load that was killed {when} lost rows")
                shutil.rmtree(out, ignore_errors=True)
                works(server, "remove-database", server.data, name)
            counts[when][is_there] += 1
    print(f"naming: (nothing there, all of it there) = {counts}")


# The names are the ones at the top of this file.
PARTS = [line.split("  ")[1] for line in __doc__.splitlines() if line.startswith("  ") and line[2] != " "]


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--rows", type=int, default=2000)
    options.add_argument("--kills", type=int, default=15)
    options.add_argument("--seed", type=int, default=random.randrange(10**6))
    options.add_argument("--only", default="")
    options.add_argument("--postgres")
    given = options.parse_args()
    if not any(given.only in part for part in PARTS):
        sys.exit(f"nothing here is called {given.only}")
    program = Path(given.program or build()).resolve()
    print(f"seed {given.seed}")
    rng = random.Random(given.seed)

    def wants(what):
        assert what in PARTS
        return given.only in what

    with Real(program) as old:
        old.start()
        admin = old.client(timeout=120)
        admin.ask(STRUCTURE)
        rows = make_rows(rng, given.rows)
        targets = sorted({row["any"] for row in rows["Kinds"].values()} - {None})
        for table in FIELDS:
            send_rows(admin, rows[table], table)
        # Some are changed and deleted, so that the export isn't only of new rows.
        gone = rng.sample(list(rows["Moves"]), len(rows["Moves"]) // 5)
        for mine in gone:
            admin.ask("delete from Moves where id = $i", {"i": {"id": mine}})
            del rows["Moves"][mine]
        for mine in rng.sample(list(rows["Moves"]), len(rows["Moves"]) // 5):
            admin.ask("update Moves set cost = 5000 where id = $i", {"i": {"id": mine}})
            rows["Moves"][mine]["cost"] = 5000
        make_people(old, admin)
        old_write = {"query": "insert into Empty set a = 1", "write_id": uuid7()}
        admin.ask(**old_write)
        admin.ask("delete from Empty where true")
        answers = [admin.ask(ours)["rows"] for ours, _ in QUESTIONS]
        can_do = what_each_can_do(old)
        same_tables("the old server", read_server(admin, targets), either_way(rows))
        old.stop()
        export, vault, people = old.folder / "export", old.folder / "vault", old.folder / "users.json"
        works(old, "check", old.data)
        works(old, "export", old.data, "shop", export)
        works(old, "export", old.data, "vault", vault)
        works(old, "export-users", old.data, people)
        for path in (export, people):
            works(old, "quick-check", path)
            check(path.stat().st_mode & 0o077 == 0, f"others can read {path.name}")
        works(old, "full-check", export)
        refused(old, "", "export", old.data, "shop", export)
        refused(old, "", "export-users", old.data, people)
        # A write after the export. The new server has never heard of it.
        old.start()
        late_write = {"query": "insert into Empty set a = 2", "write_id": uuid7()}
        old.client().ask(**late_write)
        old.stop()

        if wants("files"):
            same_tables("the files", read_files(export), rows)
            print("files: compared", sum(map(len, rows.values())), "rows")
        if given.postgres and wants("postgres"):
            pg = Postgres(given.postgres)
            try:
                pg.load(export)
                same_tables("Postgres", pg.read(), rows)
                for (ours, theirs), answer in zip(QUESTIONS, answers):
                    found = [list(row.values()) for row in pg.ask(theirs)]
                    check(found == answer, f"{ours}: Hemolith said {answer[:3]}, and Postgres said {found[:3]}")
                print("postgres: compared every row, and", len(QUESTIONS), "questions")
            finally:
                pg.close()
            pg = Postgres(given.postgres)
            try:
                pg.load(vault)
                found = pg.ask(f'select a_table, a_table2, a = (select id from "Secret") as is_it, {"l" * 50}_table as l from "Odd"')
                check(found == [{"a_table": "mine", "a_table2": "Secret", "is_it": True, "l": "Secret"}], f"names that clash: Postgres said {found}")
            finally:
                pg.close()
        with Real(program, databases=(), there=(Path(tempfile.mkdtemp(prefix="hemolith-real-", dir=os.environ.get("CHECK_FOLDER"))).resolve(), old.passwords)) as new:
            new.is_mine = True
            refused(new, "Load the databases first", "load-users", new.data, people)
            works(new, "load", new.data, "shop", export)
            refused(new, "Load the databases first", "load-users", new.data, people)
            works(new, "load", new.data, "vault", vault)
            refused(new, "already", "load", new.data, "shop", export)
            works(new, "load-users", new.data, people)
            refused(new, "already", "load-users", new.data, people)
            works(new, "check", new.data)
            if wants("again"):
                works(new, "export", new.data, "shop", new.folder / "export")
                works(new, "export-users", new.data, new.folder / "users.json")
                for path in sorted(p for p in export.rglob("*") if p.is_file() and p.name != "export.json"):
                    check(path.read_bytes() == (new.folder / "export" / path.relative_to(export)).read_bytes(), f"{path.name} is different the second time")
                first, second = (json.loads(p.read_text()) for p in (people, new.folder / "users.json"))
                check(all(first[k] == second[k] for k in ("users", "roles")), "the users are different the second time")
                print("again: the same bytes")
            new.start()
            c = new.client(timeout=120)
            if wants("loaded"):
                same_tables("the new server", read_server(c, targets), either_way(rows))
                found = what_each_can_do(new)
                check(found == can_do, f"users can do other things: {[(k, can_do[k], found[k]) for k in can_do if can_do[k] != found[k]][:2]}")
                check([c.ask(ours)["rows"] for ours, _ in QUESTIONS] == answers, "the new server answers differently")
                for query, code in (("insert into Knows set a = $a, b = $b", "unique"), ("insert into Knows set a = $b, b = $a", None)):
                    k = next(iter(rows["Knows"].values()))
                    try:
                        c.ask(query, {"a": {"id": k["a"]}, "b": {"id": k["b"]}})
                        check(False, f"{query} worked, and that pair is there already")
                    except Refused as e:
                        check(e.status == 409, f"{query}: {e}")
                print("loaded: compared every row, and what", len(new.passwords), "users can do")
            if wants("repeats"):
                try:
                    c.ask(**old_write)
                    check(False, "a write from before the export happened again")
                except Refused as e:
                    check(e.code == "write_id_too_old" and e.maybe_done, f"a write from before the export: {e}")
                check(c.value("select count(*) as n from Empty") == 0, "a repeat added a row")
                check(c.ask(**late_write)["changed"] == 1, "a write from after the export didn't happen")
                c.ask(**late_write)
                check(c.value("select count(*) as n from Empty") == 1, "a write happened twice")
                mine = next(iter(rows["Moves"]))
                place = next(iter(rows["Place"]))
                for used in (mine, gone[0]):
                    try:
                        c.ask("insert into Moves set id = $i, start = $p, stop = $p, cost = 1", {"i": {"id": used}, "p": {"id": place}})
                        check(False, f"{used} was the ID of a row before the export, and a new row got it")
                    except Refused as e:
                        check(e.code == "id_taken", f"an ID that was used: {e}")
                print("repeats: an old write was refused, and a later one happened once")
            check(not new.odd_lines(), f"the server said {new.odd_lines()}")
            new.stop()
            works(new, "check", new.data)
            if wants("damage"):
                check_damage(new, export, rng)
                print("damage: tried every kind")
            if wants("tricks"):
                pg = Postgres(given.postgres) if given.postgres else None
                try:
                    check_tricks(new, export, pg)
                finally:
                    if pg:
                        pg.close()
                print("tricks: tried every one")
            if wants("killed"):
                check_killed(new, export, rng, given.kills)
                works(new, "check", new.data)
            if wants("naming"):
                check_naming(new, export, rng, given.kills)
                works(new, "check", new.data)
            if wants("leftovers"):
                check_leftovers(new, export)
        if wants("later"):
            check_later(program, old, export, people)
            print("later: tried who can use a new table with an old name")
        if wants("links"):
            check_links(program, old, vault)
            print("links: none was followed")
        if wants("in use"):
            check_in_use(program, old, vault, people)
            print("in use: nothing was changed")
        if wants("warnings"):
            check_warnings(program, vault)
            print("warnings: all said")
        if wants("reshaped"):
            print("reshaped: compared", check_reshaped(program, rng), "rows of tables that were changed")
        if wants("own files"):
            check_own_files(program, old, export, rng, 60)
        if wants("older"):
            check_older(program, old, vault)
            print("older: loaded beside databases that the list doesn't know")
    if problems:
        sys.exit(f"{len(problems)} problems")
    print("Everything agreed.")


if __name__ == "__main__":
    main()
