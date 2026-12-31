#!/usr/bin/env python3
"""Sends every kind of parameter over HTTP to real tables, and reads back what was saved.

    python3 hemolith/program/checks/params.py [--program HEMOLITH]

What each has to come back as is written out here from hemolith/wire/README.md, so nothing of Hemolith's says what's right.

  saved      Each form is saved in a field of its type, comes back as it should, and finds its row again.
  vectors    Every number of a long vector comes back with the same bits, and in as few digits as it can.
  meets      A value that says its type is refused by every field of another type. Text on its own takes the type of what it meets.
  rows       A row can be sent for a field that points at one table, or at several. A login can't tell a table that's hidden from it
             from one that isn't there.
  shown      An ID that comes with its table says which one it is, in a row and in a list. For a table that's hidden from the login, it
             says null, and a refusal doesn't name it either.
"""

import argparse
import json
import math
import random
import struct
import sys
import traceback
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal
from pathlib import Path

from real import Real, Refused, build, uuid7

ONE, TWO, SAD = uuid7(), uuid7(), uuid7()

FIELDS = {
    "t": "text", "b": "boolean", "i": "int", "d": "decimal(2)", "f": "float", "e": "enum('paid', 'sent')", "raw": "bytes", "j": "json",
    "day": "date", "at": "time", "moment": "timestamp", "one": "references One", "any": "references One | Two", "v": "vector(3, dot)",
}

# (the field, the parameter just as it's sent, the value just as it's answered)
SAVED = [
    ("t", '{"text": "5"}', '"5"'),
    ("t", '"5"', '"5"'),
    ("t", '{"text": "2026-12-31"}', '"2026-12-31"'),
    ("t", "null", "null"),
    ("b", "true", "true"),
    ("b", '{"boolean": false}', "false"),
    ("i", "5", "5"),
    ("i", '{"int": "5"}', "5"),
    ("i", '{"int": 5}', "5"),
    ("i", "9007199254740993", '"9007199254740993"'),
    ("i", '{"int": "-9223372036854775808"}', '"-9223372036854775808"'),
    ("d", "12.50", '"12.50"'),
    ("d", '{"decimal": "12.50"}', '"12.50"'),
    ("d", '"12.50"', '"12.50"'),
    ("d", "12", '"12.00"'),
    ("f", '{"float": 0.1}', "0.1"),
    ("f", '{"float": "0.1"}', "0.1"),
    ("f", "0.1", "0.1"),
    ("e", '{"enum": "paid"}', '"paid"'),
    ("e", '"sent"', '"sent"'),
    ("raw", '{"bytes": "00ff"}', '"00ff"'),
    ("raw", '"00ff"', '"00ff"'),
    ("j", '{"json": {"a": [1, 2.50, null]}}', '{"a": [1, 2.50, null]}'),
    # A plain -0.0 is an exact decimal, and those have no minus zero. With `json` it's kept as it was sent.
    ("j", '{"json": -0.0}', "-0.0"),
    # With `json` it's never a row, even if it looks like one, or like one that can't be right.
    ("j", f'{{"json": {{"table": "Two", "id": "{TWO}"}}}}', f'{{"table": "Two", "id": "{TWO}"}}'),
    ("j", '{"json": {"table": "Nothing", "id": "x"}}', '{"table": "Nothing", "id": "x"}'),
    ("day", '{"date": "2026-12-31"}', '"2026-12-31"'),
    ("day", '"2026-12-31"', '"2026-12-31"'),
    ("at", '{"time": "09:30:00.5"}', '"09:30:00.5"'),
    ("at", '"09:30:00"', '"09:30:00"'),
    ("moment", '{"timestamp": "2026-12-31T20:30:00+11:00"}', '"2026-12-31T09:30:00Z"'),
    ("moment", '"2026-12-31T09:30:00Z"', '"2026-12-31T09:30:00Z"'),
    ("one", f'{{"id": "{ONE}"}}', f'"{ONE}"'),
    ("one", f'"{ONE}"', f'"{ONE}"'),
    ("one", f'{{"table": "One", "id": "{ONE}"}}', f'"{ONE}"'),
    ("any", f'{{"table": "One", "id": "{ONE}"}}', f'{{"table":"One","id":"{ONE}"}}'),
    ("any", f'{{"table": "Two", "id": "{TWO}"}}', f'{{"table":"Two","id":"{TWO}"}}'),
    # Each number comes back as the shortest one that gives its 32-bit float. That's the largest and the smallest, then zeros, then some that need nine digits.
    ("v", '"[0.1, -2, 3e-5]"', "[0.1,-2.0,3e-5]"),
    ("v", '"[3.4028235e38, -3.4028235e38, 1e-45]"', "[3.4028235e38,-3.4028235e38,1e-45]"),
    ("v", '"[-0.0, -0, -1e-60]"', "[0.0,0.0,0.0]"),
    ("v", '"[0.12345679104328156, 1.1754943508222875e-38, 7.0385307e-26]"', "[0.12345679,1.1754944e-38,7.0385307e-26]"),
]

# A value of each type, and the fields that can take it.
MEETS = [
    ('{"text": "5"}', {"t"}),
    ('{"text": "2026-12-31"}', {"t"}),
    (f'{{"text": "{ONE}"}}', {"t"}),
    ('{"enum": "paid"}', {"e"}),
    ('{"date": "2026-12-31"}', {"day"}),
    ('{"time": "09:30:00"}', {"at"}),
    ('{"timestamp": "2026-12-31T09:30:00Z"}', {"moment"}),
    ('{"bytes": "00ff"}', {"raw"}),
    ('{"json": [1, 2, 3]}', {"j"}),
    ('{"text": "[1, 2, 3]"}', {"t"}),
    (f'{{"id": "{ONE}"}}', {"one"}),
    (f'{{"table": "One", "id": "{ONE}"}}', {"one", "any"}),
    (f'{{"table": "Two", "id": "{TWO}"}}', {"any"}),
]


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def ask(client, query, **parameters):
    """Sends each parameter exactly as it's written here. Gives back the bytes of the answer, or the code of the refusal."""
    sent = ",".join(f"{json.dumps(name)}:{value}" for name, value in parameters.items())
    status, body = client.send(f'{{"database":"shop","query":{json.dumps(query)},"parameters":{{{sent}}}}}')
    if status == 200:
        return body.decode()
    raise Refused(status, json.loads(body)["error"])


def refusal(client, query, **parameters):
    try:
        ask(client, query, **parameters)
    except Refused as e:
        return e
    return None


def cell(answer):
    """The only value of an answer, as it was written."""
    start, end = answer.index('"rows":[[') + 9, answer.rindex(']],"changed"')
    return answer[start:end]


def read(c, field, n):
    """What a row has in this field, as it was answered."""
    if field != "any":
        return cell(ask(c, f"select {field}{'.id' if field == 'one' else ''} from Every where n = $n", n=str(n)))
    # Each table is asked whether the row is one of its own as well, and that has to say the same.
    found = []
    for table in ("One", "Two"):
        for (id,) in json.loads(ask(c, f"select target.id from {table} as target where exists(Every as saved where saved.n = $n and saved.any = target)", n=str(n)))["rows"]:
            found.append(f'{{"table":"{table}","id":"{id}"}}')
    said, found = cell(ask(c, "select any.id from Every where n = $n", n=str(n))), " and ".join(found) or "null"
    need(said == found, f"any.id says {said}, and the tables say {found}")
    return said


def saved(c):
    for n, (field, sent, wanted) in enumerate(SAVED):
        what = f"{sent} in a {FIELDS[field]} field"
        ask(c, f"insert into Every set n = $n, {field} = $p", n=str(n), p=sent)
        got = read(c, field, n)
        need(got == wanted, f"{what} came back as {got}, not {wanted}")
        if sent == "null" or field in ("j", "v"):
            continue  # nothing equals any of these
        found = cell(ask(c, f"select count(*) as n from Every where n = $n and {field} = $p", n=str(n), p=sent))
        need(found == "1", f"{what} didn't find its own row: {found}")
        ask(c, f"update Every set {field} = null where n = $n; update Every set {field} = $p where n = $n", n=str(n), p=sent)
        got = read(c, field, n)
        need(got == wanted, f"{what} was changed to {got}, not {wanted}")
    return f"{len(SAVED)} forms"


def vectors(c):
    """Random 32-bit floats go into rows and come back with the same bits, and nobody could have written them shorter."""
    rng, numbers = random.Random(5), []
    while len(numbers) < 16_000:
        bits = rng.getrandbits(32) if rng.random() < 0.8 else (rng.getrandbits(9) << 23) + rng.choice([-1, 0, 1, 2]) & 0xffffffff     # around the powers of two
        if (x := struct.unpack("<f", struct.pack("<I", bits))[0]) and math.isfinite(x):
            numbers.append(x)
    c.ask("create table Many (v vector(16000, dot))")
    ask(c, "insert into Many set v = $v", v=json.dumps(json.dumps(numbers)))
    got = json.loads(cell(ask(c, "select v from Many")), parse_float=str)
    for x, digits in zip(numbers, got, strict=True):
        need(as_f32(digits) == x, f"{x!r} came back as {digits}")
        # Python writes as many digits as it's told to, so it's a fair judge of how few will do.
        fewest = next(n for n in range(1, 10) if any(as_f32(str(Context(prec=n, rounding=r).create_decimal(Decimal(x)))) == x for r in (ROUND_FLOOR, ROUND_CEILING)))
        need(len(Decimal(digits).normalize().as_tuple().digits) == fewest, f"{x!r} came back as {digits}, and {fewest} digits would do")
    ask(c, "update Many set v = $v where true", v=json.dumps(cell(ask(c, "select v from Many"))))
    need(json.loads(cell(ask(c, "select v from Many")), parse_float=str) == got, "a vector changed when it was saved again")
    return f"{len(numbers)} numbers"


def as_f32(digits):
    """The 32-bit float for some digits, read as a 64-bit one first."""
    try:
        return struct.unpack("<f", struct.pack("<f", float(digits)))[0]
    except OverflowError:
        return math.inf


def meets(c):
    refused = 0
    for sent, fits in MEETS:
        for field in FIELDS:
            for query in (f"insert into Every set n = 1000, {field} = $p", f"select n from Every where {field} = $p"):
                e = refusal(c, query, p=sent)
                if field in fits and not (field == "j" and query.startswith("select")):     # JSON can be saved, and never compared.
                    need(e is None, f"{sent} was refused by a {FIELDS[field]} field: {e}")
                    ask(c, "delete from Every where n = 1000")
                    continue
                need(e and e.code == "type_mismatch" and e.status == 400, f"{sent} with a {FIELDS[field]} field: {e or 'it was taken'}")
                refused += 1
    need(cell(ask(c, "select count(*) as n from Every where n = 1000")) == "0", "something that was refused was saved")
    return f"{refused} refused"


def rows(server, admin):
    def code(client, sent, query="insert into Every set n = 2000, any = $p"):
        e = refusal(client, query, p=sent)
        return e and e.code

    got = code(admin, f'{{"id": "{ONE}"}}')
    need(got == "type_mismatch", f"an ID with no table, for a field that points at several, got {got}")
    got = code(admin, f'{{"table": "Sad", "id": "{SAD}"}}')
    need(got == "type_mismatch", f"a row of a table that the field can't point at got {got}")
    got = code(admin, f'{{"table": "Two", "id": "{ONE}"}}')
    need(got == "missing_row", f"a row that isn't in the table it names got {got}")
    got = code(admin, '{"table": "Two", "id": "7f0c6d5e-1111-4222-8333-444455556666"}')
    need(got == "bad_value", f"an ID that isn't a UUIDv7 got {got}")

    # This login can use every table but Two.
    admin.manage("create_role", role="most")
    for table in ("Every", "One", "Sad"):
        admin.manage("grant", role="most", permissions=[{"allow": allow, "database": "shop", "table": table} for allow in ("read", "add", "change", "delete")])
    server.passwords["bob"] = admin.manage("create_user", user="bob", roles=["most"])["password"]
    bob = server.client("bob")
    ask(bob, "insert into Every set n = 2001, any = $p", p=f'{{"table": "One", "id": "{ONE}"}}')
    for query in ("insert into Every set n = 2002, any = $p", "select n from Every where any = $p", "select $p as x from One"):
        said = []
        for table in ("Two", "Owt"):
            e = refusal(bob, query, p=f'{{"table": "{table}", "id": "{TWO}"}}')
            need(e, f"a login could send a row of {table}, which it can't see: {query}")
            said.append((e.status, json.dumps(e.error).replace(table, "NAME")))
        need(said[0] == said[1], f"a login can tell that a hidden table is there: {said}")
    return "one table, several, and one that's hidden"


def shown(server, admin):
    """Runs after `rows`, which makes bob. He can use every table but Two."""
    bob = server.client("bob")
    for n, table, id in ((3001, "One", ONE), (3002, "Two", TWO)):
        ask(admin, "insert into Every set n = $n, any = $p", n=str(n), p=f'{{"table": "{table}", "id": "{id}"}}')
    ways = {"a row": "select any.id as x from Every where n = $n", "a list": "select list(saved.any.id from Every as saved where saved.n = $n) as x from One"}
    for who, client in (("the admin", admin), ("bob", bob)):
        for n, table, id in ((3001, "One", ONE), (3002, "Two", TWO)):
            name = "null" if client is bob and table == "Two" else f'"{table}"'
            for where, query in ways.items():
                said, wanted = ask(client, query, n=str(n)), f'{{"table":{name},"id":"{id}"}}'
                need(cell(said) == (wanted if where == "a row" else f"[{wanted}]"), f"{who} got {said} in {where}, not {wanted}")
                need('table_and_id' in said, f"the column of {where} isn't table_and_id: {said}")
    # The name isn't in what bob is refused, but there's a field that points at something.
    for query in ("select any.n as x from Every", "select any as x from Every", "select n from Every where any = 5", "update Every set any = 5 where true"):
        e = refusal(bob, query)
        need(e, f"bob could ask {query}")
        need("Two" not in json.dumps(e.error), f"a refusal names the hidden table: {e.error}")
        need("Two" in json.dumps(refusal(admin, query).error) or "any = 5" not in query, f"the admin isn't told which tables any can name, so this shows nothing: {query}")
    # The same object is a row on its own, and JSON when it says so.
    for sent, wanted, kind in ((f'{{"table": "One", "id": "{ONE}"}}', f'{{"table":"One","id":"{ONE}"}}', "table_and_id"), (f'{{"json": {{"table": "One", "id": "{ONE}"}}}}', f'{{"table": "One", "id": "{ONE}"}}', "json")):
        said = ask(bob, "select $p as x from One", p=sent)
        need(cell(said) == wanted and f'"{kind}"' in said, f"{sent} was answered with {said}")
    return "a row, a list and a refusal, with one table hidden"


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    given = options.parse_args()
    problems = 0
    with Real(Path(given.program or build())) as server:
        server.start()
        c = server.client()
        c.ask("create table One (n int); create table Two (n int); create table Sad (n int)")
        c.ask("create table Every (n int, " + ", ".join(f"{name} {kind} optional" for name, kind in FIELDS.items()) + ")")
        for table, id in (("One", ONE), ("Two", TWO), ("Sad", SAD)):
            ask(c, f"insert into {table} set id = $id, n = 1", id=f'{{"id": "{id}"}}')
        for name, check in (("saved", lambda: saved(c)), ("vectors", lambda: vectors(c)), ("meets", lambda: meets(c)), ("rows", lambda: rows(server, c)), ("shown", lambda: shown(server, c))):
            try:
                print(f"{name}: {check()}", flush=True)
            except Bad as e:
                problems += 1
                print(f"PROBLEM  {name}: {e}", flush=True)
            except Exception:
                problems += 1
                print(f"PROBLEM  {name}: {traceback.format_exc()[-900:]}", flush=True)
        if not server.alive() or server.odd_lines():
            problems += 1
            print(f"PROBLEM  the server said {server.odd_lines()}")
    if problems:
        sys.exit(f"{problems} problems")
    print("Every kind of parameter works, and is refused where it doesn't fit.")


if __name__ == "__main__":
    main()
