#!/usr/bin/env python3
"""Sends the real server requests that nobody in their right mind would send. It has to answer each one, and keep going.

    python3 hemolith/program/checks/hostile.py [--program HEMOLITH] [--seconds 40] [--at-once 8] [--seed N]

They start as good requests from conformance/generate.py, or as good /manage requests. Then letters go missing or come twice, numbers get
huge, texts get long, and values turn up where they don't belong. Some bodies are damaged as bytes, so they're not even JSON.

Whatever comes, the answer is JSON with an error's usual parts, or a whole answer. It's never a 500, because nothing is wrong with the
disk here. The server never traps, a database that nobody touched keeps its rows, and the memory it uses stays within bounds.
"""

import argparse
import collections
import json
import os
import random
import string
import sys
import threading
import time
import traceback
from pathlib import Path

from real import WORKSPACE, Real, Refused, build, uuid7

sys.path.insert(0, str(WORKSPACE))
from conformance import generate  # noqa: E402
from conformance.reader import add_tables  # noqa: E402
from conformance.reference.schema import Schema  # noqa: E402
from over_http import Target, WithoutTextIndexes  # noqa: E402

BIG = ["9223372036854775807", "9223372036854775808", "-9223372036854775808", "1e400", "1e-400", "9" * 60, "0." + "0" * 60 + "1", "1" + "0" * 5000, "-0", "0x10", "1.", ".5", "NaN"]
ODD = ["\x00", "\ufeff", "\u202e", "é", "e\u0301", "𝄞", "\ud800", "'", '"', "`", "\\", "--", "/*", ";", "$", "$$", "@", "(", ")", "[", "]", "{", "}", ",", ".", "..", "\n", "\r", "\t", "\u2028"]
WORDS = ["select", "from", "where", "insert into", "update", "delete from", "create table", "alter table", "drop table", "with data", "where true", "null", "not", "exists(", "one(", "list(", "paths(",
         "cheapest(", "shortest(", "reachable(", "limit", "offset", "order by", "group by", "having", "between", "in (", "like", "optional", "unique", "references", "inverse", "on delete cascade", "id"]


def spoil(rng, text):
    for _ in range(rng.choice((0, 1, 1, 2, 3, 10))):
        at, to = sorted(rng.randrange(len(text) + 1) for _ in range(2))
        to = min(to, at + rng.choice((1, 3, 20, 400)))
        text = rng.choice((
            lambda: text[:at] + text[to:],
            lambda: text[:to] + text[at:],
            lambda: text[:at] + rng.choice(ODD) + text[at:],
            lambda: text[:at] + " " + rng.choice(WORDS) + " " + text[at:],
            lambda: text[:at] + rng.choice(BIG) + text[to:],
            lambda: text[:at] + rng.choice(("(", "not ", "-", "[", "a.", "one(", "1+", "'", "((((")) * rng.choice((2, 60, 3000)) + text[at:],
            lambda: text + "; " + text,
        ))()[:300_000]
    return text


def value(rng, depth=0):
    """Any JSON at all, or something shaped like a parameter with a type."""
    kind = rng.randrange(9 if depth < 4 else 6)
    if kind == 0:
        return rng.choice((None, True, False, 0, -1, 1.5, 2**63, -2**63 - 1, 10**400, -0.0, 1e308))
    if kind == 1:
        return "".join(rng.choice(ODD + list(string.ascii_letters)) for _ in range(rng.choice((0, 1, 5, 300))))
    if kind < 6:
        typed = rng.choice(("text", "int", "decimal", "float", "date", "time", "timestamp", "enum", "bytes", "id", "json", "boolean", "nonsense"))
        good = {"date": "2026-12-31", "time": "23:59:59.999999", "timestamp": "9999-12-31T23:59:59.999999Z", "id": uuid7(), "bytes": "00ff"}.get(typed, "1")
        return {typed: rng.choice((good, spoil(rng, good), rng.choice(BIG), None, 1, [])) if depth else value(rng, 5) if rng.random() < 0.3 else good}
    if kind == 6:
        return {"table": rng.choice(("Item", "Nothing", "", "x" * 300)), "id": rng.choice((uuid7(), "1", None))}
    if kind == 7:
        return [value(rng, depth + 1) for _ in range(rng.randrange(5))]
    return {rng.choice(("a", "json", "id", "", "table")): value(rng, depth + 1) for _ in range(rng.randrange(4))}


def deep(rng):
    n = rng.choice((10, 200, 100_000))
    return "[" * n + "]" * n if rng.random() < 0.5 else '{"a":' * n + "1" + "}" * n


def fill(client, name, tables, rows):
    """Makes a database with these tables and rows, so that good requests find something."""
    while True:
        try:
            client.manage("create_database", database=name)
            break
        except Refused as e:
            if e.code != "management_busy":
                raise
    t = Target.__new__(Target)
    t.client, t.name, t.schema = client, name, Schema()
    text = generate.Case(tables, {}, (), {}).schema
    t.ask_server(text)
    add_tables(t.schema, text)
    t.insert({table: [dict(row) for row in given] for table, given in rows.items() if given})


def request(rng, maker, database):
    """A path and a body."""
    if rng.random() < 0.12:
        if rng.random() < 0.1:
            # Only names that no check looks at. Making one is slow, so these are rare.
            return "/manage", json.dumps({"action": rng.choice(("create_database", "remove_database")), "database": rng.choice(("odd", "odder", "../odd", "\x00", "", "y" * 129, 7, None))})
        action = rng.choice(("create_user", "replace_password", "remove_user", "give_role", "take_role", "create_role", "remove_role", "grant", "revoke", "list_users", "list_roles", "allow_handing_out",
                             "stop_handing_out", "list_databases", "nonsense"))
        fields = {"action": action, "user": rng.choice(("u1", "u2", "", "x" * 200, "\x00", 5)), "role": rng.choice(("r1", "r2", "", None)), "password": "p" * rng.choice((3, 30, 2000)),
                  "permissions": [rng.choice(({"allow": "read", "database": "shop", "all_tables": True}, {"allow": rng.choice(("read", "x")), "database": "shop", "table": "Item"}, value(rng)))]}
        kept = {k: v for k, v in fields.items() if k == "action" or rng.random() < 0.7}
        return "/manage", json.dumps(kept)
    text = generate.Case((), {}, maker.request(), {}).text
    body = {"database": rng.choice((database,) * 30 + ("nothing", "", 7)), "query": spoil(rng, text) if rng.random() < 0.6 else text}
    parameters = {name: v if rng.random() < 0.8 else value(rng) for name, v in maker.params.items()}
    if rng.random() < 0.05:
        parameters[spoil(rng, "p1")] = value(rng)
    if parameters:
        body["parameters"] = parameters
    for name, odd in (("write_id", (uuid7(), uuid7(5), uuid7(2**47), "x", 5)), ("time_limit_ms", (1, 0, -1, 2**64, 5000, "5")), ("row_limit", (0, 1, -1, 2**70)), ("read_only", (True, False, 1)),
                      ("transaction", (1,)), ("extra", (1,))):
        if rng.random() < 0.02:
            body[name] = rng.choice(odd)
    body.setdefault("time_limit_ms", 3000)
    made = json.dumps(body)
    if rng.random() < 0.03:
        made = made[:-1] + ', "parameters": {"p1": {"json": ' + deep(rng) + "}}}"
    return rng.choice(("/query",) * 5 + ("/structure",)), made


# Everything else over 499 is a mistake in the server, or trouble with a disk that nobody caused here.
FINE = {(503, code) for code in ("too_busy", "management_busy", "structure_busy", "structure_changed", "memory_busy", "too_many_bodies")}


def hammer(server, given, number, until, counts, lock, wrong):
    rng, maker = random.Random(given.seed * 1000 + number), WithoutTextIndexes(given.seed * 1000 + number)
    client, sent, n = server.client(timeout=60), None, 0
    try:
        while time.monotonic() < until and not wrong:
            if n % 500 == 0:
                name = f"own {number} {n}"
                fill(client, name, *maker.data())
            n += 1
            path, body = request(rng, maker, name)
            sent = body.encode("utf-8", "surrogatepass")
            if rng.random() < 0.05:
                damaged = bytearray(sent)
                for _ in range(rng.choice((1, 5))):
                    damaged[rng.randrange(len(damaged))] = rng.randrange(256)
                sent = bytes(damaged)
            status, got = client.post(path, sent)
            answer = json.loads(got)
            if "error" in answer:
                code, error = answer["error"]["code"], answer["error"]
                if status >= 500 and (status, code) not in FINE or not isinstance(error.get("message"), str):
                    raise AssertionError(f"{status}: {got[:300]}")
                # Nothing here fails while it's being saved, so nobody should be left in doubt.
                if error["settled"] not in (True, False) or error["maybe_done"] is not (code == "write_id_too_old"):
                    raise AssertionError(f"its marks are wrong: {got[:300]}")
            elif status != 200 or answer.get("complete") is not True:
                raise AssertionError(f"{status}: {got[:300]}")
            else:
                code = "it worked"
            with lock:
                counts[code] += 1
    except Exception as e:
        wrong.append(f"{str(e) or repr(e)}\n  the request was {(sent or b'')[:1500]}\n{traceback.format_exc()[-700:]}")


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--seconds", type=float, default=40)
    options.add_argument("--at-once", type=int, default=8)
    options.add_argument("--seed", type=int, default=random.randrange(1_000_000))
    given = options.parse_args()
    program = Path(given.program or build()).resolve()
    print(f"seed {given.seed}", flush=True)
    counts, lock, wrong = collections.Counter(), threading.Lock(), []
    # Each open database keeps its whole cache in memory from the start, and this opens dozens. What matters here is what requests take.
    with Real(program, ("quiet",), cache_mb=8) as server:
        server.start()
        c = server.client(timeout=60)
        c.ask("create table Kept (n int unique, words text)", database="quiet")
        c.ask(";".join(f"insert into Kept set n = {n}, words = 'row {n}'" for n in range(200)), database="quiet")
        kept = c.ask("select n, words from Kept order by n", database="quiet")
        until = time.monotonic() + given.seconds
        threads = [threading.Thread(target=hammer, args=(server, given, n, until, counts, lock, wrong)) for n in range(given.at_once)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        problems = list(wrong)
        if not server.alive():
            problems.append(f"the server ended with {server.process.returncode}: {server.log()[-1500:]}")
        else:
            if server.client(timeout=60).ask("select n, words from Kept order by n", database="quiet") != kept:
                problems.append("a database that nobody touched has changed")
            memory = server.memory()
            print(f"  it used {memory / 2**20:.0f} MB at most")
            if memory > 2.5 * 2**30:
                problems.append(f"it used {memory / 2**30:.1f} GB")
            if server.stop() != 0:
                problems.append("it didn't stop cleanly")
            said = server.odd_lines()
            server.start()
            if server.client(timeout=60).ask("select n, words from Kept order by n", database="quiet") != kept:
                problems.append("after a new start, a database that nobody touched has changed")
            server.stop()
            problems += [f"the server said: {line[:300]}" for line in said + server.odd_lines()]
        if "trap" in server.log():
            problems.append(f"it trapped: {server.log()[-800:]}")
    total = sum(counts.values())
    print(f"  {total} requests, with {len(counts)} different ends: {counts['it worked']} worked, and the others were refused, most often with {dict(counts.most_common(13)[1:])}")
    if total < 500 or counts["it worked"] < 100 or len(counts) < 30:
        problems.append("that's too few, or too much alike, to show anything")
    for what in problems:
        print(f"PROBLEM  {what}")
    if problems:
        sys.exit(f"{len(problems)} problems")
    print("Every request got an answer.")


if __name__ == "__main__":
    main()
