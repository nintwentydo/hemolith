#!/usr/bin/env python3
"""Checks what a server does with several databases, on real files: hidden ones, damaged ones, and ones that share a name.

    python3 hemolith/program/checks/databases.py [--program HEMOLITH] [--only WORDS]
"""

import argparse
import collections
import contextlib
import http.client
import itertools
import json
import os
import random
import re
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zlib
from pathlib import Path

from real import ANY_DISK, BTRFS, NOT_CLOSED, BadEnd, TROUBLE, WORKSPACE, Real, Refused, build, uuid7

problems = []


def check(is_right, what):
    if not is_right:
        problems.append(what)
        print("PROBLEM ", str(what)[-900:] if "Traceback" in str(what) else str(what)[:600], flush=True)


def refusal(ask, *given, **more):
    """The code of the refusal, or None if it worked."""
    try:
        ask(*given, **more)
    except Refused as e:
        return e.code
    return None


def make_user(server, admin, name, roles=(), **more):
    server.passwords[name] = admin.manage("create_user", user=name, roles=list(roles), **more)["password"]
    return server.client(name)


# Where the roots of a data file end. The rest of it is after that.
ROOTS_END = 8 << 20
ORDERS = """
create table Order (number int unique, note text optional);
create table Secret (code text unique, about references Order inverse secrets);
create table Line (number int, on_order references Order inverse lines)
"""

# What someone might try, to find out whether there's a table called Secret or a database called vault.
PRYING = [
    ("shop", q, p) for q, p in [
        ("select code from Secret", None), ("select code from Secre", None), ("select code from Secrets", None), ("select x from secret", None),
        ("select count(*) as n from Secret", None), ("select number, count(secrets) as n from Order", None), ("select secrets.code from Order", None),
        ("select number, secret from Order", None), ("select number from Order where exists(secrets)", None), ("select number from Order where secrets = 1", None),
        ("select list(code from secrets) as l from Order", None), ("select sum(code from secrets) as l from Order", None),
        ("select end.number from reachable(Secret)", None), ("select hops from paths(Secret, 2)", None), ("select number from paths(Line, 2)", None),
        ("insert into Secret set code = 'x', about = one(Order where number = 1)", None), ("insert into Secret set nothing = 1", None),
        ("update Secret set code = 'x'", None), ("delete from Secret", None), ("delete from Secret where code = $c", {"c": "a"}),
        ("insert into Order set number = one(Secret where code = 'a')", None), ("update Order set secrets = 1 where number = 1", None),
        ("update Order set note = one(Secret).code where number = 1", None), ("select number from Order where number in (select code from Secret)", None),
        ("drop table Secret", None), ("drop table Nothing", None), ("create table Secret (n int)", None), ("create table More (s references Secret)", None),
        ("alter table Secret add x int", None), ("alter table Order add secrets int", None), ("select x from Zzzzzz", None),
        ("select number from Order; select code from Secret", None), ("select code from Secret; select nope from Order", None),
        ("update Order set note = 'x' where number = 1; delete from Secret", None), ("select Secret.code from Order", None), ("select * from Secret", None),
    ]
] + [(d, q, None) for d in ("vault", "Vault", "vaul", "vault2", "") for q in ("select number from Order", "select", "drop table Order")]


def pry(client):
    """Every reply, as bytes, with and without a write ID, and from both paths."""
    found = []
    for database, query, parameters in PRYING:
        for path in ("/query", "/structure"):
            for more in ({}, {"write_id": uuid7()}, {"read_only": True}, {"row_limit": 0}):
                body = {"database": database, "query": query, **more}
                if parameters:
                    body["parameters"] = parameters
                status, got = client.post(path, json.dumps(body))
                found.append(((path, database, query, tuple(k for k in more)), status, got))
    return found


def hidden_things(program):
    """A login hears the same about a hidden table or database as about one that isn't there."""
    with Real(program, ("shop", "vault")) as server:
        server.start()
        admin = server.client()
        for database in ("shop", "vault"):
            admin.ask(ORDERS, database=database)
            admin.ask("insert into Order set number = 1; insert into Order set number = 2; insert into Line set number = 1, on_order = one(Order where number = 1)", database=database)
        admin.ask("insert into Secret set code = 'a', about = one(Order where number = 2)", database="shop")
        tables = [{"allow": allow, "database": "shop", "table": table} for allow in ("read", "change", "add", "delete") for table in ("Order", "Line")]
        admin.manage("create_role", role="clerk")
        admin.manage("grant", role="clerk", permissions=tables)
        admin.manage("create_role", role="builder")
        admin.manage("grant", role="builder", permissions=[{"allow": "structure", "database": "shop"}])
        people = {"clerk": make_user(server, admin, "cat", ["clerk"]), "nobody": make_user(server, admin, "dan")}
        check(people["clerk"].ask("select number from Order order by number")["rows"] == [[1], [2]], "the clerk can't read what they're allowed to")
        check(refusal(people["nobody"].ask, "select number from Order") == "unknown_database", "someone with no permissions can tell that shop is there")
        # A blocked delete says that something hidden is in the way. That's decided, and it's the only thing that may differ.
        try:
            people["clerk"].ask("delete from Order where number = 2")
            check(False, "a delete that a hidden row blocks went ahead")
        except Refused as e:
            check(e.code == "delete_blocked" and "Secret" not in json.dumps(e.error) and e.error["details"] == {"blockers": [], "hidden_blockers": True}, e.error)
        before = {who: pry(c) for who, c in people.items()}
        times = {name: [] for name in ("vault", "nowhere")}
        for _ in range(400):
            for name, took in times.items():
                started = time.perf_counter()
                refusal(people["nobody"].ask, "select number from Order", database=name)
                took.append(time.perf_counter() - started)
        there, not_there = (statistics.median(t) * 1e6 for t in times.values())
        print(f"  a hidden database takes {there:.0f} µs to refuse, and one that isn't there takes {not_there:.0f} µs")
        check(abs(there - not_there) < 0.25 * max(there, not_there), "the time gives away that a hidden database is there. Run this again by itself before believing it.")

        admin.ask("delete from Secret where true", database="shop")
        admin.ask("drop table Secret", database="shop")
        admin.manage("remove_database", database="vault")
        for who, c in people.items():
            same = 0
            for (what, status, got), (_, status_after, after) in zip(before[who], pry(c)):
                if (status, got) != (status_after, after):
                    check(False, f"{who}, {what}: with it there {status} {got[:250]}, and without it {status_after} {after[:250]}")
                same += (status, got) == (status_after, after)
            print(f"  {who}: {same} of {len(before[who])} replies are the same with nothing hidden")
        check(server.alive() and not server.odd_lines(), server.odd_lines())


def gone_offline(program):
    """While a database's disk fails, only logins that can use it hear about it. A permission on a dropped table doesn't count."""
    with Real(program, ("shop",), plug=True) as server:
        server.start()
        admin = server.client()
        admin.ask("create table Gone (n int); create table Kept (n int)")
        for role, table in (("old", "Gone"), ("current", "Kept")):
            admin.manage("create_role", role=role)
            admin.manage("grant", role=role, permissions=[{"allow": "read", "database": "shop", "table": table}])
        zoe, eve = make_user(server, admin, "zoe", ["old"]), make_user(server, admin, "eve", ["current"])
        admin.ask("drop table Gone")
        query = "select count(*) as n from Kept"
        check((refusal(zoe.ask, query), refusal(eve.ask, query)) == ("unknown_database", None), "it's already wrong while the database works")
        server.fail_flush("/databases/1/", always=100)
        refusal(admin.ask, "insert into Kept set n = 1")
        heard, until = {"zoe": collections.Counter(), "eve": collections.Counter()}, time.monotonic() + 3
        while time.monotonic() < until:
            heard["zoe"][refusal(zoe.ask, query)] += 1
            heard["eve"][refusal(eve.ask, query)] += 1
        server.mend()
        print(f"  {({who: dict(what) for who, what in heard.items()})}")
        check(heard["eve"]["database_unavailable"] > 10, "the database never went offline, so this shows nothing")
        check(set(heard["zoe"]) == {"unknown_database"}, "someone whose only table was dropped can tell that the database is there")


def write_over(path, offset, length, rng):
    with open(path, "r+b") as f:
        f.seek(offset)
        f.write(rng.randbytes(length))


def damaged_files(program):
    """A database with damaged files doesn't stop the others, and says what's wrong. It works again once its files are back."""
    rng = random.Random(1)
    with Real(program, ("good", "bad", "fine")) as server:
        server.start()
        c = server.client()
        for database in ("good", "bad", "fine"):
            c.ask(ORDERS, database=database)
            for n in range(20):
                c.ask("insert into Order set number = $n", {"n": n}, database=database)
        make_user(server, c, "dan")
        c.manage("create_role", role="bad reader")
        c.manage("grant", role="bad reader", permissions=[{"allow": "read", "database": "bad", "all_tables": True}])
        make_user(server, c, "eve", ["bad reader"])
        c.manage("create_role", role="one table")
        c.manage("grant", role="one table", permissions=[{"allow": "read", "database": "bad", "table": "Order"}])
        server.passwords["max"] = "the password of max, long enough"
        c.manage("create_user", user="max", password=server.passwords["max"], kind="manager")
        roles = c.manage("list_roles")
        # Killed, so that the rows are still in the log. A normal stop moves them to the data file, and then nobody needs the logs.
        check(server.stop(signal.SIGKILL) == -signal.SIGKILL, "it ended before it was killed")
        folder = server.data / "databases/2"
        kept = server.folder / "kept"
        shutil.copytree(folder, kept)
        size = (folder / "data").stat().st_size

        def all_roots():
            write_over(folder / "data", 0, ROOTS_END, rng)

        def both_logs():
            for i in (0, 1):
                write_over(folder / f"log{i}", 0, 200_000, rng)

        ways = {
            "every root is written over": all_roots,
            "the whole data file is written over": lambda: write_over(folder / "data", 0, size, rng),
            "the data file is empty": lambda: os.truncate(folder / "data", 0),
            "the data file is cut short": lambda: os.truncate(folder / "data", 100_000),
            "the data file is gone": lambda: (folder / "data").unlink(),
            "both logs are gone": lambda: [(folder / f"log{i}").unlink() for i in (0, 1)],
            "both logs are written over": both_logs,
            "the folder is gone": lambda: shutil.rmtree(folder),
            "nobody can read it": lambda: folder.chmod(0),
            "the data file is a folder": lambda: ((folder / "data").unlink(), (folder / "data").mkdir()),
        }
        for what, damage in ways.items():
            damage()
            server.start()
            c, eve, dan = server.client(), server.client("eve"), server.client("dan")
            try:
                c.ask("select count(*) as n from Order", database="bad")
                check(False, f"{what}: it opened, and answered")
            except Refused as e:
                text = json.dumps(e.error)
                check(e.code == "database_unavailable" and e.status == 503 and not e.maybe_done, f"{what}: {e}")
                check(str(server.folder) not in text, f"{what}: the reply gives away where the files are: {text}")
                said = e.error["message"]
            check(refusal(eve.ask, "select count(*) as n from Order", database="bad") == "database_unavailable", f"{what}: eve can read it, and wasn't told")
            check(refusal(dan.ask, "select count(*) as n from Order", database="bad") == "unknown_database", f"{what}: dan learnt that it's there")
            # A list of roles needs the names of its tables, and whoever asks for one doesn't name a database.
            try:
                check(False, f"{what}: it listed the roles without knowing the tables: {c.manage('list_roles')}")
            except Refused as e:
                check(e.code == "database_unavailable" and "'bad'" in str(e) and not e.maybe_done, f"{what}: the refusal to list roles doesn't say which database it is: {e}")
            seen = json.dumps(server.client("max").manage("list_roles"))
            check("one table" not in seen and "'bad'" not in seen, f"{what}: a manager who has none of these roles heard about it: {seen}")
            for database in ("good", "fine"):
                check(c.value("select count(*) as n from Order", database=database) == 20, f"{what}: {database} lost rows")
                c.ask("insert into Order set number = 100; delete from Order where number = 100", database=database)
            check("bad" in json.dumps(c.manage("list_databases")), f"{what}: it isn't on the list")
            # The server says it at its next upkeep. On a fast disk, everything above can be over before that.
            until = time.monotonic() + 30
            while not (odd := server.odd_lines()) and time.monotonic() < until:
                time.sleep(0.05)
            check(odd and all(TROUBLE.match(line) and TROUBLE.sub("", line).startswith("Database 2 can't be opened: ") for line in odd), f"{what}: the log says {odd}")
            check(server.stop() == 0, f"{what}: it didn't stop cleanly")
            ran = server.command("databases", server.data, works=False)
            listed = ran.stdout
            check(re.search(r"^bad\tcan't be used: .", listed, re.M) and "good\n" in listed, f"{what}: {listed}")
            check(ran.returncode == 1 and "1 of the 3 databases" in ran.stderr, f"{what}: a script couldn't tell from {ran.returncode} and {ran.stderr!r} that one can't be used")
            print(f"  {what}: {said}")
            if folder.exists():
                folder.chmod(0o755)
                shutil.rmtree(folder)
            shutil.copytree(kept, folder)
        server.start()
        c = server.client()
        check(c.value("select count(*) as n from Order", database="bad") == 20, "it didn't come back with its files")
        check(c.manage("list_roles") == roles, "the roles changed")
        c.ask("insert into Order set number = 50", database="bad")  # so that there's something in the log for the stop to move
        check(server.stop() == 0, "it didn't stop")
        both_logs()
        server.start()
        c = server.client()
        try:
            rows = sorted(row[0] for row in c.ask("select number from Order", database="bad")["rows"])
            check(rows == [*range(20), 50], f"both logs are written over after a normal stop: it opened without the last row, or others: {rows}")
            print(f"  both logs are written over after a normal stop: it opened with {len(rows)} of 21 rows")
        except Refused as e:
            check(False, f"both logs are written over after a normal stop, when nobody needs them any more: {e}")
        # Now the newest save is in the log again, and the last tidy-up is still from that stop. Opening without this row would be a loss that nobody hears about.
        c.ask("insert into Order set number = 51", database="bad")
        check(server.stop(signal.SIGKILL) == -signal.SIGKILL, "it ended before it was killed")
        both_logs()
        server.start()
        c = server.client()
        try:
            check(False, f"a row was saved after a normal stop and a new start, then the server was killed and both logs were written over: it opened, with {c.value('select count(*) as n from Order', database='bad')} of 22 rows")
        except Refused as e:
            check(e.code == "database_unavailable" and "log is damaged" in str(e), f"a save after a normal stop, and then both logs are written over: {e}")
            print(f"  the same after one more save and a kill: {e.error['message']}")
        c.manage("remove_database", database="bad")
        check(server.stop() == 0, "it didn't stop")

        users = server.data / "users"
        shutil.copytree(users, server.folder / "users kept")
        for what, damage in {"cut short": lambda: os.truncate(users / "data", 50_000), "written over": lambda: write_over(users / "data", 0, ROOTS_END, rng),
                             "gone": lambda: shutil.rmtree(users)}.items():
            damage()
            ran = server.command("serve", server.data, "port=0", works=False)
            check(ran.returncode == 1 and ran.stderr.startswith("Can't open") or "Make its first admin" in ran.stderr, f"with its users {what}: {ran.returncode} {ran.stderr}")
            print(f"  the server's own users are {what}: {ran.stderr.strip()[-150:]}")
            if what == "gone":
                # Someone could follow that advice. It mustn't make a new, empty list over databases that are still there.
                again = server.command("setup", server.data, "mallory", works=False)
                left = sorted(p.name for p in (server.data / "databases").iterdir())
                check(again.returncode != 0, f"setup made a new admin beside databases {left} that nobody can see any more")
            shutil.rmtree(users, ignore_errors=True)
            shutil.copytree(server.folder / "users kept", users)


def change_version(path, by):
    """Makes a data file look as if another version of Hemolith had made it, with a checksum that fits."""
    with open(path, "r+b") as f:
        head = bytearray(f.read(44))
        struct.pack_into("<I", head, 8, struct.unpack_from("<I", head, 8)[0] + by)
        struct.pack_into("<I", head, 40, zlib.crc32(head[:40]))
        f.seek(0)
        f.write(head)


def files_from_elsewhere(program):
    """Files from another database or another version of Hemolith are refused. The reply says which it is, and nothing gets mixed or changed."""
    with Real(program, ("one", "two")) as server:
        server.start()
        c = server.client()
        # Both get the same writes of the same sizes, so their logs differ only in the rows and in whose they are.
        rows = {"one": list(range(100, 120)), "two": list(range(200, 220))}
        for database, numbers in rows.items():
            c.ask("create table T (n int)", database=database)
            for n in numbers:
                c.ask("insert into T set n = $n", {"n": n}, database=database)
        # Killed, so that the rows are only in the logs.
        check(server.stop(signal.SIGKILL) == -signal.SIGKILL, "it ended before it was killed")
        folder, kept = server.data / "databases", server.folder / "kept"
        shutil.copytree(folder, kept)

        def answer(database):
            try:
                return [row[0] for row in c.ask("select n from T order by n", database=database)["rows"]]
            except Refused as e:
                return f"{e.code}: {e.error['message']}"

        def put_back():
            shutil.rmtree(folder)
            shutil.copytree(kept, folder)

        mixed = "is from another database, with the ID "
        refused = 0
        for files in (["log0", "log1"], ["log0"], ["log1"]):
            for name in files:
                shutil.copyfile(kept / "1" / name, folder / "2" / name)
            server.start()
            c = server.client()
            got = answer("two")
            # A log that nothing has gone into yet is the same in every database.
            check(got == rows["two"] and len(files) == 1 or mixed in got and got.startswith("database_unavailable: "), f"with {files} of another database: {got}")
            refused += mixed in got
            check(answer("one") == rows["one"], f"with {files} of its own in another database: {answer('one')}")
            check(server.stop() == 0, "it didn't stop")
            put_back()
        check(refused >= 2, f"only {refused} of 3 were refused")

        for by, advice in ((-1, "Export it with the version that made it, and load that into this one"), (1, "A newer version made it, so use that one")):
            change_version(folder / "2/data", by)
            server.start()
            c = server.client()
            got = answer("two")
            check(advice in got and got.startswith("database_unavailable: "), f"a database from {by} versions on: {got}")
            check(advice in server.log(), f"the log about a database from {by} versions on: {server.log()[-900:]}")
            check(answer("one") == rows["one"], f"beside a database from {by} versions on: {answer('one')}")
            check(server.stop() == 0, "it didn't stop")
            put_back()
            # A whole folder from another version has the server's own small database in it too.
            change_version(server.data / "users/data", by)
            ran = server.command("serve", server.data, "port=0", works=False)
            check(ran.returncode == 1 and advice in ran.stderr, f"a server's folder from {by} versions on: {ran.returncode} {ran.stderr}")
            print(f"  {ran.stderr.strip().replace(str(server.folder), '')}")
            change_version(server.data / "users/data", -by)
        server.start()
        c = server.client()
        check({d: answer(d) for d in rows} == rows, f"with their own files again: {({d: answer(d) for d in rows})}")
        check(server.stop() == 0, "it didn't stop")


def files_of_two_copies(program):
    """Somebody copies a server's folder, and both copies go their own way. If files of the two are mixed up after that, the server refuses
    them, or it has exactly what the copy had that the data file is from. That goes for the small database too, which says who can log in."""
    with Real(program, ("one",)) as server:
        server.start()
        c = server.client()
        c.ask("create table T (n int)", database="one")
        make_user(server, c, "both")
        check(server.stop() == 0, "it didn't stop")
        first = server.folder / "first"
        shutil.copytree(server.data, first)
        copies = {}
        for number in (100, 200):
            shutil.rmtree(server.data)
            shutil.copytree(first, server.data)
            # The same changes of the same sizes, in a program that has only just begun. So nothing but the number of the opening differs.
            server.start()
            c = server.client()
            for n in range(number, number + 20):
                c.ask("insert into T set n = $n", {"n": n}, database="one")
            make_user(server, c, f"only-{number}")
            check(server.stop(signal.SIGKILL) == -signal.SIGKILL, "it ended before it was killed")
            copies[number] = server.folder / f"copy-{number}"
            shutil.copytree(server.data, copies[number])

        advice, refused = "from another copy of this database", collections.Counter()
        for own, other in ((100, 200), (200, 100)):
            for where in ("databases/1", "users"):
                for files in (["log0", "log1"], ["log0"], ["log1"], []):
                    shutil.rmtree(server.data)
                    shutil.copytree(copies[own], server.data)
                    for name in files:
                        shutil.copyfile(copies[other] / where / name, server.data / where / name)
                    what = f"{files} of the other copy in {where}"
                    try:
                        server.start()
                    except SystemExit as e:
                        check(where == "users" and files and advice in str(e), f"{what}: {e}")
                        refused[own, where] += 1
                        continue
                    c = server.client()
                    names = sorted(u["name"] for u in c.manage("list_users")["users"])
                    check(names == sorted(["ann", "both", f"only-{own}"]), f"{what}: the users are {names}")
                    try:
                        got = [row[0] for row in c.ask("select n from T order by n", database="one")["rows"]]
                        check(got == list(range(own, own + 20)), f"{what}: {got}")
                    except Refused as e:
                        check(where != "users" and files and e.code == "database_unavailable" and advice in e.error["message"] and advice in server.log(), f"{what}: {e.error} {server.log()[-900:]}")
                        refused[own, where] += 1
                    check(server.stop() == 0, "it didn't stop")
        # Nothing has moved to the other file since the copy, so that one is the same in both.
        check(len(refused) == 4 and set(refused.values()) == {2}, f"how many were refused: {dict(refused)}")
        print(f"  {sum(refused.values())} of 12 mixes were refused, and the others had exactly their own rows and users")


def failed_at_the_stop(program):
    """A disk fails just as the server stops, or it failed before and hasn't got better. Everything that was answered is still there, but only
    in the log. If that lost its end now, the next start couldn't tell. So this is no normal stop, and the last line says whose files have to
    stay as they are."""
    rng = random.Random(1)
    with Real(program, ("fine", "bad"), plug=True) as server:
        folder, kept = server.data / "databases/2", server.folder / "kept"
        logs = [folder / f"log{i}" for i in (0, 1)]

        def numbers():
            return sorted(row[0] for row in server.client().ask("select n from T", database="bad")["rows"])

        def ends_badly(which, when):
            wrong, last = server.stop_after_trouble(("users", "databases/1", "databases/2")), server.log().rstrip("\n").rpartition("\n")[2]
            check(wrong is None, f"{when}: {wrong}")
            check(server.process.returncode == 1 and last.startswith(f"{NOT_CLOSED}{which}. "), f"{when}, it ended with {server.process.returncode} and said: {last}")
            check("don't change or remove any of them" in last, f"{when}, nobody heard that the files have to stay as they are: {last}")
            print(f"  {when}: {last}")

        def put_back():
            shutil.rmtree(folder)
            shutil.copytree(kept, folder)

        server.start()
        for database in ("fine", "bad"):
            server.client().ask("create table T (n int)", database=database)
        check(server.stop() == 0, "it didn't stop on a healthy disk")
        server.start()
        c = server.client()
        c.ask("insert into T set n = 1", database="bad")
        after_one = [log.read_bytes() for log in logs]
        c.ask("insert into T set n = 2", database="bad")
        server.fail_flush("/databases/2/data", always=100)
        ends_badly("databases/2", "its disk fails at the stop")
        server.mend()
        shutil.copytree(folder, kept)
        server.start()
        check((rows := numbers()) == [1, 2], f"its disk failed at the stop, nobody touched its files, and it came back with {rows}")
        check(server.stop() == 0, "it didn't stop once the disk was back")
        # What that line warns of. Everything from the second save on is written over.
        put_back()
        for log, before in zip(logs, after_one):
            now = log.read_bytes()
            new = next((at for at in range(0, len(now), 4096) if now[at:at + 4096] != before[at:at + 4096]), len(now))
            write_over(log, new, len(now) - new, rng)
        server.start()
        try:
            rows = numbers()
            check(rows == [1], f"the log lost everything from the second save on, and it came back with {rows}, so this shows nothing")
            print("  known: if the log loses the second save after that, the next start doesn't notice. That line is the only warning")
        except Refused as e:
            check(e.code == "database_unavailable", f"the log lost the second save: {e}")
            print(f"  if the log loses the second save after that, the next start notices: {e.error['message']}")
        server.stop()
        put_back()

        server.start()
        c = server.client()
        c.ask("insert into T set n = 3", database="bad")
        server.fail_flush("/databases/2/", always=100)
        check(refusal(c.ask, "insert into T set n = 4", database="bad"), "a write was saved on a disk that doesn't work")
        until = time.monotonic() + 60
        while "Database 2 can't be opened" not in server.log() and time.monotonic() < until:
            time.sleep(0.02)
        check("Database 2 can't be opened" in server.log(), "it was opened on a disk that doesn't work, or nobody tried, so this shows nothing")
        c.ask("insert into T set n = 1", database="fine")
        ends_badly("databases/2", "its disk failed a while before the stop")
        server.mend()
        server.start()
        # Nobody was told whether the fourth was saved.
        check((rows := numbers()) in ([1, 2, 3], [1, 2, 3, 4]), f"its disk failed before the stop, and it came back with {rows}")

        server.fail_flush("/users/", always=100)
        password = "a-long-enough-password"
        check(refusal(server.client().manage, "create_user", user="late", password=password), "a user was saved on a disk that doesn't work")
        ends_badly("users", "the disk with the users failed")
        server.mend()
        server.start()
        refusal(server.client().manage, "create_user", user="late", password=password)  # nobody was told whether it's there
        check("late" in json.dumps(server.client().manage("list_users")), "there's no new user, though the disk is back")
        check(server.stop() == 0, "it didn't stop at the end")


def names_used_again(program):
    """One name for one database after another, while others ask. Nobody gets an answer from one that they may not read."""
    with Real(program, ()) as server:
        server.start()
        admin = server.client()
        admin.manage("create_role", role="reader")
        cat = make_user(server, admin, "cat", ["reader"])
        done, counts, seen = threading.Event(), {}, set()
        lock = threading.Lock()

        def ask(who):
            c = server.client(who)
            while not done.is_set():
                try:
                    said = c.value("select max(number) as n from Order", database="shop")
                except Refused as e:
                    said = e.code
                with lock:
                    counts[who, said if isinstance(said, str) else "a number"] = counts.get((who, said if isinstance(said, str) else "a number"), 0) + 1
                    if who == "cat" and isinstance(said, int):
                        seen.add(said)
                        check(said % 2 == 0, f"cat read number {said}, from a database they have no permission for")
                    check(said is None or isinstance(said, int) or said in ("unknown_database", "unknown_table", "missing_permission"), f"{who} heard {said}")
            c.close()

        threads = [threading.Thread(target=ask, args=(who,)) for who in ("cat", "cat", "cat", "cat", "ann", "ann")]
        for t in threads:
            t.start()
        started, g = time.monotonic(), 0
        # On a disk that's very busy, one database can take several seconds.
        try:
            while time.monotonic() < started + 15 or (g < 10 and time.monotonic() < started + 150):
                g += 1
                admin.manage("create_database", database="shop")
                admin.ask("create table Order (number int)", database="shop")
                admin.ask("insert into Order set number = $g", {"g": g}, database="shop")
                if g % 2 == 0:
                    admin.manage("grant", role="reader", permissions=[{"allow": "read", "database": "shop", "table": "Order"}])
                time.sleep(0.02)
                check(admin.value("select number from Order", database="shop") == g, f"database {g} has something else in it")
                admin.manage("remove_database", database="shop")
        except Refused as e:
            check(False, f"the admin was refused something in database {g}: {e}")
        finally:
            done.set()
            for t in threads:
                t.join(30)
        print(f"  {g} databases had the same name, one after the other. {dict(sorted(counts.items(), key=str))}")
        check(len(seen) >= 3, f"cat only ever read {seen}, so this tested nothing")
        cat.close()
        time.sleep(1)
        left = list((server.data / "databases").iterdir())
        check(not left, f"files of removed databases are still there: {left}")
        check(server.alive() and not server.odd_lines(), server.odd_lines())
        admin.manage("create_database", database="after")
        server.stop()
        server.start()
        server.client().manage("create_database", database="after that")
        numbers = sorted(int(p.name) for p in (server.data / "databases").iterdir())
        check(numbers == [g + 1, g + 2], f"after {g} databases, the next have the numbers {numbers}")


def removed_while_used(program):
    """A request that's using a database when it's removed goes on to its end."""
    with Real(program, ("shop",)) as server:
        server.start()
        admin = server.client()
        # Four rows of stops, with a road from each stop to every one in the next row. So there are STOPS ** 4 routes of three roads.
        stops = 40
        admin.ask("create table Stop (number int unique); create table Road (a references Stop inverse out, b references Stop inverse back, from a to b)", database="shop")
        admin.ask(";".join(f"insert into Stop set number = {n}" for n in range(4 * stops)), database="shop")
        for row in range(3):
            for a in range(stops):
                admin.ask(";".join(f"insert into Road set a = one(Stop where number = {row * stops + a}), b = one(Stop where number = {(row + 1) * stops + b})"
                                   for b in range(stops)), database="shop")
        slow, got = "select count(*) as n from paths(Road, 3)", []

        def ask():
            try:
                got.append(server.client().value(slow, database="shop"))
            except Refused as e:
                got.append(e)

        right = stops ** 4
        t = threading.Thread(target=ask)
        t.start()
        time.sleep(0.05)
        was_running = t.is_alive()
        started = time.monotonic()
        admin.manage("remove_database", database="shop")
        took = time.monotonic() - started
        check(refusal(admin.ask, "select number from Order", database="shop") == "unknown_database", "a removed database still answers")
        # A deleted file can still be read by whoever has it open, so the query's answer wouldn't show that its files went too early. Linux
        # does: it says which of the files that the server has open are deleted. Whether the client has its answer yet says nothing,
        # because the server is done with the files before it sends that, and on a busy computer the rest can take a second.
        held, looks, early = Path(f"/proc/{server.process.pid}/fd"), 0, set()
        while t.is_alive():
            for n in held.iterdir():
                try:
                    file = os.readlink(n)
                except FileNotFoundError:
                    continue
                if file.startswith(str(server.data / "databases")):
                    looks += 1
                    if file.endswith(" (deleted)"):
                        early.add(file)
        check(not early, f"these files went while the query was using them: {sorted(early)}")
        print(f"  saw its files open {looks} times while the query was running")
        check(looks > 0, "the query was over before anyone looked at the files")
        print(f"  was it running: {was_running}. Removing took {took * 1000:.0f} ms, and the query said {got}")
        check(was_running, "the query was too quick for this to test anything")
        check(got == [right], f"the query that was running should have said {right}")
        # Deleting them flushes the folder, and that can take seconds on a busy disk.
        until = time.monotonic() + 20
        while list((server.data / "databases").iterdir()) and time.monotonic() < until:
            time.sleep(0.01)
        check(not list((server.data / "databases").iterdir()), "its files are still there")


def removed_while_waiting(program):
    """Somebody removes a database and makes another one with the same name, while a write to the old one waits for its turn. That write is
    refused, and the new database mustn't remember it. Otherwise it would refuse the same write each time it's sent again."""
    # One database can have three of the four turns, and the last one does the removing and making.
    with Real(program, ("shop",), running=4, turn_wait_ms=60_000, work=10 ** 15) as server:
        server.start()
        admin = server.client()
        tables = "create table T (n int unique); create table Stop (number int unique); create table Road (a references Stop inverse out, b references Stop inverse back, from a to b)"
        for seconds in (4, 8, 16, 32):
            admin.ask(tables if seconds == 4 else tables.partition("; ")[2], database="shop")
            admin.ask("; ".join(f"insert into Stop set number = {n}" for n in range(10)), database="shop")
            admin.ask("; ".join(f"insert into Road set a = one(Stop where number = {a}), b = one(Stop where number = {b})" for a in range(10) for b in range(10)), database="shop")
            got, write = [], {"write_id": uuid7(), "time_limit_ms": 60_000, "database": "shop"}

            def endless():
                refusal(server.client(timeout=90).ask, "select count(*) as n from paths(Road, 12)", database="shop", time_limit_ms=seconds * 1000)

            def late():
                got.append(refusal(server.client(timeout=90).ask, "insert into T set n = 1", **write))

            threads = [threading.Thread(target=endless) for _ in range(3)]
            for t in threads:
                t.start()
            time.sleep(0.5)
            threads.append(threading.Thread(target=late))
            threads[-1].start()
            time.sleep(0.5)
            admin.manage("remove_database", database="shop")
            admin.manage("create_database", database="shop")
            admin.ask("create table T (n int unique)", database="shop")
            has_waited = not got
            for t in threads:
                t.join()
            if has_waited and got != [None]:
                break
        else:
            return check(False, f"the write never waited until the new database was there, so this shows nothing. It got {got}")
        check(got == ["unknown_database"], f"a write to a database that's gone got {got}")
        again = refusal(admin.ask, "insert into T set n = 1", **write)
        check(again is None and admin.value("select count(*) as n from T", database="shop") == 1, f"the same write sent again to the new database got {again}")
        print(f"  the write waited while three requests of {seconds} s had the turns. It got {got[0]}, and sent again it {f'got {again}' if again else 'worked'}")


def stuck_log(program):
    """Whatever reads the log has stopped reading, and disks fail. Nothing may wait for the log, not even stopping."""
    with Real(program, ("shop",), plug=True) as server:
        server.pipe, server.env = True, {"PLUG_QUIET": "1"}
        server.start()
        c = server.client(timeout=20)
        c.ask("create table T (n int)")
        server.is_stuck = True
        for _ in range(1500):
            c.ask("select count(*) as n from T")
        # The server stops before the pipe is quite full. This fills what's left, so that not even one more letter fits.
        end = os.open(f"/proc/{server.process.pid}/fd/2", os.O_WRONLY | os.O_NONBLOCK)
        for size in (4096, 1):
            try:
                while True:
                    os.write(end, b"x" * size)
            except BlockingIOError:
                pass
        os.close(end)

        def longest(what, ask, seconds=4):
            """The longest that anyone waited, while the flushes of what's in `what` fail."""
            server.fail_flush(what, always=100)
            worst, until = 0, time.monotonic() + seconds
            while time.monotonic() < until:
                started = time.monotonic()
                ask()
                worst = max(worst, time.monotonic() - started)
            server.mend()
            return worst

        names = itertools.count()
        got = collections.Counter()

        def manage():
            got[refusal(c.manage, "create_user", user=f"u{next(names)}", password="a-long-enough-password")] += 1
            got[refusal(c.manage, "create_database", database=f"d{next(names)}")] += 1

        def write():
            got[refusal(c.ask, "insert into T set n = 1", write_id=uuid7())] += 1
            time.sleep(0.01)

        for what, ask in (("/users/", manage), ("/databases/1/", write)):
            got.clear()
            worst = longest(what, ask)
            print(f"  while {what} failed, nobody waited longer than {worst:.1f} s: {dict(got)}")
            check(set(got) - {None}, f"nothing failed in {what}, so this shows nothing")
            check(worst < 10, f"someone waited {worst:.1f} s while {what} failed")
        until = time.monotonic() + 90
        while refusal(c.ask, "insert into T set n = 2") or refusal(c.manage, "create_user", user=f"u{next(names)}", password="a-long-enough-password"):
            check(time.monotonic() < until, "it never got better")
            if time.monotonic() > until:
                break
            time.sleep(0.2)
        started = time.monotonic()
        try:
            check(server.stop() == 0, "it didn't stop cleanly")
            check(time.monotonic() - started < 15, "stopping waited for the log")
        except subprocess.TimeoutExpired:
            check(False, "it doesn't stop while nobody reads its log")
        os.close(server.pipe)


def one_at_a_time(program):
    """Only one program can have the folder, and a server without an admin doesn't start."""
    with Real(program, ("shop",)) as server:
        server.start()
        for words in (("serve", server.data, "port=0"), ("setup", server.data, "bob"), ("create-database", server.data, "b"),
                      ("remove-database", server.data, "shop"), ("databases", server.data)):
            try:
                ran = server.command(*words, works=False)
            except subprocess.TimeoutExpired:
                check(False, f"{words[0]} beside a server went on running")
                continue
            check(ran.returncode == 1 and "another server or command is using this folder" in ran.stderr, f"{words[0]} beside a server: {ran.returncode} {ran.stderr}")
        check(server.client().ask("create table T (n int)")["complete"], "the server minded")
        for folder in ("nothing here", "deeper/than/that"):
            ran = server.command("serve", server.folder / folder, "port=0", works=False)
            check(ran.returncode == 1 and "Make its first admin" in ran.stderr and not (server.folder / folder).exists(), f"{folder}: {ran.stderr}")


def private_folders(program):
    """Everyone's password hashes are in `users`. If that folder was there before, and others can look inside, setup has to say so."""
    with Real(program, ()) as server:
        for mode, is_link in ((0o755, False), (0o750, False), (0o755, True), (0o700, False), (0o700, True)):
            data = server.folder / f"made before {mode:o} {is_link}"
            users = server.folder / f"elsewhere {mode:o}" if is_link else data / "users"
            data.mkdir()
            users.mkdir()
            users.chmod(mode)
            if is_link:
                (data / "users").symlink_to(users)
            ran = server.command("setup", data, "ann", works=False)
            what = f"{mode:o}{' through a link' if is_link else ''}"
            if mode == 0o700:
                check(ran.returncode == 0, f"setup refused a private folder, {what}: {ran.stderr}")
            else:
                check(ran.returncode == 1 and "chmod 700" in ran.stderr, f"setup with a folder that others can look inside, {what}, ended with {ran.returncode}: {ran.stderr}")
                check(not list(users.iterdir()), f"setup left {sorted(p.name for p in users.iterdir())} in a folder that others can look inside")
        others = [str(p.relative_to(server.data)) for p in server.data.rglob("*") if p.is_dir() and p.stat().st_mode & 0o077]
        check(not others, f"others can look inside these: {others}")


def odd_names(program):
    """A name can be any text, and is never a file name."""
    names = ["../../escaped", "a/b", "/etc/passwd", ".", "..", "new\nline", "nul\0byte", "Ω" * 64, " ", "shop", "Shop", "'; drop", "con", "🦀" * 32]
    with Real(program, ()) as server:
        server.start()
        c = server.client()
        for i, name in enumerate(names):
            c.manage("create_database", database=name)
            c.ask("create table T (n int)", database=name)
            c.ask("insert into T set n = $i", {"i": i}, database=name)
        for name in ("", "x" * 129, "🦀" * 33):
            check(refusal(c.manage, "create_database", database=name) is not None, f"{name[:10]!r} was allowed")
        check(refusal(c.manage, "create_database", database="shop") is not None, "two databases can have one name")
        server.stop()
        check(sorted(p.name for p in (server.data / "databases").iterdir()) == sorted(str(i + 1) for i in range(len(names))), "a name got into the files")
        check(sorted(p.name for p in server.data.iterdir()) == ["databases", "lock", "users"], "there's something else in the folder")
        server.start()
        c = server.client()
        for i, name in enumerate(names):
            check(c.value("select n from T", database=name) == i, f"{name!r} has something else in it after a restart")
        server.stop()
        lines = server.command("databases", server.data).stdout.split("\n")[:-1]
        check(len(lines) == len(names) and "new\\u{a}line" in lines, f"the {len(names)} databases take {len(lines)} lines: {lines}")
        ran = subprocess.run([server.program, "setup", os.fsencode(server.folder) + b"/not utf-8 \xff", "ann", ANY_DISK], capture_output=True)
        check(ran.returncode == 1 and b"UTF-8" in ran.stderr, f"a folder whose name isn't UTF-8 got {ran.returncode}: {ran.stderr}")
        # A byte that isn't UTF-8 reaches the program as U+FFFD, and that's a letter like any other in a name.
        server.command("remove-database", server.data, names[0])
        server.start()
        server.client().manage("create_database", database="old\ufffd")
        server.stop()
        for verb in ("remove-database", "create-database", "setup"):
            ran = subprocess.run([server.program, verb, server.data, b"old\xff"], capture_output=True)
            check(ran.returncode == 1 and b"UTF-8" in ran.stderr, f"{verb} with a name that isn't UTF-8 got {ran.returncode}: {ran.stderr}")
        check("old\ufffd" in server.command("databases", server.data).stdout.split("\n"), "a name that isn't UTF-8 removed another database")


def what_stays(program):
    """Someone has a file of their own in the folders of many databases, and all of those are removed. The log says about each folder that
    it stays, and why, however many there are and whatever else is going on."""
    names = [f"d{i}" for i in range(12)]
    # Each change to the list takes a while. So the files are often gone before their folder can go off the list.
    with Real(program, names, slow=(150, "users/"), cache_mb=8) as server:
        folders = [server.data / "databases" / str(i + 1) for i in range(len(names))]
        for folder in folders:
            (folder / "notes.txt").write_text("mine")
        server.start()
        c = server.client()
        for name in names:
            c.manage("remove_database", database=name)
        until = time.monotonic() + 60
        while (missing := [f.name for f in folders if f"databases/{f.name} stays" not in server.log()]) and time.monotonic() < until:
            time.sleep(0.05)
        check(not missing, f"the log never said that these stay: {missing}")
        check("can't be sure" not in server.log(), "the log says that it isn't sure whose folder it was, after it deleted the files in it")
        check(all([p.name for p in f.iterdir()] == ["notes.txt"] for f in folders), "something else is in the folders now")
        server.stop()
        for folder in folders:
            shutil.rmtree(folder)
    # The same for databases that can't be opened. There's no room for them all, so the log counts the rest.
    with Real(program, names, cache_mb=8) as server:
        for i in range(len(names)):
            shutil.rmtree(server.data / "databases" / str(i + 1))
        server.start()
        until = time.monotonic() + 30
        while "can't be opened: " not in server.log().split("besides those")[-1] and time.monotonic() < until:
            time.sleep(0.05)
        said = server.log()
        named, others = len(set(re.findall(r"Database (\d+) can't be opened", said))), re.search(r"besides those that can't be opened: (\d+)", said)
        check(others is not None and named + int(others[1]) == len(names), f"{len(names)} databases can't be opened, and the log says: {said[:1500]}")
    # `databases` can be a disk of its own, and many of those have this in them from the start.
    with Real(program, ()) as server:
        data = server.folder / "on a disk of its own"
        (data / "databases/lost+found").mkdir(parents=True)
        ran = server.command("setup", data, "ann", works=False)
        check(ran.returncode == 0 and (data / "databases/lost+found").is_dir(), f"setup beside a lost+found ended with {ran.returncode}: {ran.stderr}")
        # Someone mistypes the folder. Nothing in theirs changes.
        theirs = server.folder / "someone's"
        (theirs / "users").mkdir(parents=True)
        (theirs / "users/names.txt").write_text("mine")
        for words in (("databases", theirs), ("create-database", theirs, "a"), ("remove-database", theirs, "a"), ("serve", theirs, "port=0")):
            ran = server.command(*words, works=False)
            check(ran.returncode == 1 and sorted(p.name for p in theirs.rglob("*")) == ["names.txt", "users"], f"{words[0]} ended with {ran.returncode}, and in someone's own folder there's now {sorted(p.name for p in theirs.rglob('*'))}")


def last_words(program):
    """The same, and then the server stops a moment later, or it's killed before it could finish any of them and a command does the rest.
    Somebody has said about each folder why it stays."""
    names = [f"d{i}" for i in range(8)]
    for how in ("a stop", "a kill and a command"):
        is_stopped = how == "a stop"
        with Real(program, names, plug=not is_stopped, slow=(20, "users/") if is_stopped else None, cache_mb=8) as server:
            folders = [server.data / "databases" / str(i + 1) for i in range(len(names))]
            for folder in folders:
                (folder / "notes.txt").write_text("mine")
            server.start()
            c = server.client()
            if not is_stopped:
                # The server flushes a folder before it takes its mark away. So it can't finish any, however fast it is.
                server.fail_flush(f"{server.data}/databases", always=100)
            for name in names[:-1]:
                c.manage("remove_database", database=name)
            if is_stopped:
                time.sleep(0.3)
                c.manage("remove_database", database=names[-1])
                check(server.stop() == 0, "it didn't stop")
                said = server.log()
                check(said.splitlines().count("Stopped") == 1, f"it said 'Stopped' before it had said everything: {said[-600:]}")
                server.start()
                time.sleep(3)
                said += server.log()
            else:
                server.stop(9)
                said = server.command("remove-database", server.data, names[-1]).stderr
            missing = [f.name for f in folders if f"databases/{f.name} stays, because" not in said]
            check(not missing, f"after {how}, nobody said why these stay: {missing}. It said: {said[-1500:]}")


def busy_disk(program):
    """Making a database takes a while on a busy disk, and nobody else has to wait for it."""
    with Real(program, (), slow=(400, "databases/")) as server:
        server.start()
        admin = server.client()
        make_user(server, admin, "cat")
        made = []

        def make(name):
            started = time.monotonic()
            # Its turn can come up while someone else has it for longer than the server waits. The files are ready by then.
            while refusal(server.client(timeout=60).manage, "create_database", database=name) == "management_busy":
                pass
            made.append(time.monotonic() - started)

        threads = [threading.Thread(target=make, args=(name,)) for name in ("a", "b", "c")]
        for t in threads:
            t.start()
        waits, together = [], 0
        while any(t.is_alive() for t in threads):
            started = time.monotonic()
            # Other programs keep the disk busy too, so one flush of the small database can take seconds.
            while refusal(admin.manage, "replace_password", user="cat") == "management_busy":
                pass
            waits.append(time.monotonic() - started)
            together = max(together, len(list(server.data.glob("databases/*/new.*"))))
            time.sleep(0.05)
        for t in threads:
            t.join()
        print(f"  3 databases took {min(made):.1f} to {max(made):.1f} s to make, and {len(waits)} new passwords meanwhile took {statistics.median(waits):.2f} s, and {max(waits):.2f} s at most")
        check(min(made) > 1.5, "the disk wasn't slow, so this tested nothing")
        check(len(waits) >= 8 and statistics.median(waits) < min(made) / 8, "a new password had to wait for a database's files")
        check(together == 3, f"only {together} databases were being made at the same time")
        check(sorted(admin.manage("list_databases")["databases"]) == ["a", "b", "c"], "they aren't all there")


def many_at_once(program):
    """However many are asked for at the same moment, only a few are ever on the disk without a name."""
    names = [f"d{i}" for i in range(12)]
    with Real(program, (), slow=(200, "databases/")) as server:
        server.start()
        ready = threading.Barrier(len(names) + 1)

        def make(name):
            client = server.client(timeout=60)
            client.manage("list_databases")
            ready.wait()
            while refusal(client.manage, "create_database", database=name) == "management_busy":
                time.sleep(0.05)

        threads = [threading.Thread(target=make, args=(name,)) for name in names]
        for t in threads:
            t.start()
        admin, most = server.client(), 0
        ready.wait()
        while any(t.is_alive() for t in threads):
            # In this order, one that's given a name in between makes the difference smaller, and never bigger.
            files = len(list((server.data / "databases").iterdir()))
            most = max(most, files - len(admin.manage("list_databases")["databases"]))
            time.sleep(0.02)
        for t in threads:
            t.join()
        print(f"  {len(names)} were asked for at once, and up to {most} were there without a name")
        check(2 <= most <= 5, f"{most} databases without a name were on the disk")
        check(sorted(admin.manage("list_databases")["databases"]) == sorted(names), "they aren't all there")


def number_not_saved(program):
    """If the disk fails before a new database has a name, then it isn't there, and the reply doesn't leave that open."""
    with Real(program, (), plug=True) as server:
        server.start()
        admin = server.client()
        for lose in (False, True):
            # The first thing that's saved for a new database is that its number is taken.
            server.fail_flush("users/", lose=lose)
            try:
                admin.manage("create_database", database="new")
                check(False, "the database was made, though its number couldn't be saved")
            except Refused as e:
                print(f"  it said {e.code}, maybe done: {e.maybe_done}")
                check(e.code == "not_saved" and not e.maybe_done, f"it said {e}, maybe done: {e.maybe_done}")
            check(server.flush_failed(), "no flush failed, so this tested nothing")
            until = time.monotonic() + 30
            while refusal(admin.manage, "list_databases") and time.monotonic() < until:
                time.sleep(0.1)
            check(admin.manage("list_databases")["databases"] == [], "a database without a name is on the list")
        until = time.monotonic() + 30
        while refusal(admin.manage, "create_database", database="new") and time.monotonic() < until:
            time.sleep(0.1)
        check(admin.manage("list_databases")["databases"] == ["new"], "no database can be made after that")


def room_for_files(program):
    """Linux can hold every thread up while it makes room for more open files. So the server makes that room before it starts."""
    connections, new = 5, 48  # so few connections that it's the databases that need the room

    def room(server):
        return int(re.search(r"^FDSize:\s*(\d+)", Path(f"/proc/{server.process.pid}/status").read_text(), re.M)[1])

    def open_files(server):
        """Only what's in its folder. Blood opens some for itself now and then, once for each thread that needs it."""
        there = 0
        for file in Path(f"/proc/{server.process.pid}/fd").iterdir():
            try:
                there += os.readlink(file).startswith(f"{server.data}/databases/")
            except FileNotFoundError:
                pass  # It has just closed that one.
        return there

    with Real(program, ("a",), connections=connections, running=connections) as server:
        rooms = {}
        for there in (1, 5):
            server.start()
            c = server.client()
            c.manage("list_databases")
            rooms[there], before = room(server), open_files(server)
            if there == 1:
                for i in range(4):
                    c.manage("create_database", database=f"b{i}")
                each = (open_files(server) - before) / 4
                check(room(server) == rooms[1], f"making 4 databases took more room for files: {rooms[1]} became {room(server)}")
            server.stop()
        print(f"  a database keeps {each:g} files open, and with 1 and 5 of them there's room for {rooms[1]} and {rooms[5]}")
        check(each == 4, "place.blood says that it's 4")
        for there in rooms:
            # 40 for everything else, and 72 for the connections that wait to hear that there's no room.
            need = 3 * connections + 40 + 72 + int(each) * (there + new)
            check(rooms[there] >= need, f"with {there} databases there's room for {rooms[there]} files, and it can need {need}")


def little_memory(program):
    """If the caches of all the databases could take more memory than there is, the log says so, with both figures. The server works anyway."""

    def warnings(server):
        time.sleep(1)  # it's said a tenth of a second later at most, and this machine can be busy
        check(not [line for line in server.odd_lines() if not line.startswith("Warning: ")], f"it said something went wrong: {server.odd_lines()}")
        return [tuple(map(int, re.search(r"(\d+) databases? with cache_mb=(\d+) can take (\d+) MB .* there's (\d+) MB here.* lower cache_mb", line).groups())) for line in server.odd_lines()]

    with Real(program, ("a", "b"), pretend_mb=64, cache_mb=16) as server:
        server.start()
        c = server.client()
        for name in ("c", "d"):
            c.manage("create_database", database=name)
        check(warnings(server) == [], f"four caches of 16 MB fit in 64 MB, and it said {warnings(server)}")
        c.manage("create_database", database="e")
        check(warnings(server) == [(5, 16, 80, 64)], f"with a fifth it said {warnings(server)}")
        c.manage("remove_database", database="a")
        c.manage("create_database", database="f")
        c.manage("create_database", database="g")
        told = warnings(server)
        # The two were made so soon after each other that there can be one warning for both.
        check(told[0] == (5, 16, 80, 64) and told[-1] == (6, 16, 96, 64) and len(told) in (2, 3), f"after one more was removed and two were made it said {told}")
        c.ask("create table T (n int)", database="g")
        check(server.stop() == 0, "it didn't stop cleanly")
        made = server.command("create-database", server.data, "h")
        check("cache_mb" not in made.stderr, f"a command can't know which cache_mb the server gets, and it said {made.stderr}")
        server.start()
        check(warnings(server) == [(7, 16, 112, 64)], f"after a new start it said {warnings(server)}")
        check(server.client().ask("select n from T", database="g")["complete"], "it warned, and then it didn't work")
        server.stop()
        server.settings["cache_mb"] = 8
        server.start()
        check(warnings(server) == [], f"with a lower cache_mb it still said {warnings(server)}")
        print("  7 databases and 64 MB of memory: a warning with cache_mb=16, and none with 8")
    # If there isn't enough, Linux can stop the server while it opens the databases. So it has to say this before that, also if there's a warning
    # about the disk to say first. Opening one takes seconds here, so it listens long after that.
    with Real(program, ("a", "b"), pretend_mb=64, cache_mb=40, slow=(500, "databases/")) as server:
        server.env["PLUG_KIND"] = BTRFS
        server.begin()
        seen, until = {}, time.monotonic() + 60
        while len(seen) < 2 and server.alive() and time.monotonic() < until:
            for words in ("lower cache_mb", "Listening on"):
                if words not in seen and words in server.log():
                    seen[words] = time.monotonic()
            time.sleep(0.01)
        check(len(seen) == 2 and seen["Listening on"] - seen["lower cache_mb"] > 1, f"the warning about memory came too late, or never: {server.log()}")
    # Each request that can run at once needs a bit of the cache, so the usual number of them has to leave this room.
    with Real(program, ("a",), cache_mb=6) as server:
        server.start()
        c = server.client()
        c.ask("create table T (n int); insert into T set n = 1", database="a")
        check(c.value("select count(*) as n from T", database="a") == 1, "a database can't be used with cache_mb=6")


def left_alone(program):
    """A database that the server has given up on stays shut until the next start, whatever happens under the users and the list. If its
    disk fails, each opening uses up something on it, and everyone who manages anything would wait for a slow one."""
    with Real(program, ("shop", "other"), plug=True) as server:
        folder, aside, look = server.data / "databases/1", server.folder / "aside", "select count(*) as n from T"
        server.start()
        server.client().ask("create table T (n int)", database="shop")
        server.stop()
        folder.rename(aside)
        server.start()
        c = server.client()
        check(refusal(c.ask, look, database="shop") == "database_unavailable", "a database without a folder can be used")
        # Nothing tells the server that this is back. So if the database works later, something opened it.
        aside.rename(folder)
        server.fail_flush("/users/", always=100)
        try:
            c.manage("remove_database", database="other")
            unsure = False
        except Refused as e:
            unsure = e.maybe_done
        check(unsure, "the change to the list wasn't unsure, so this shows nothing")
        # The next change has to find out which list was saved.
        server.mend()
        until = time.monotonic() + 30
        while refusal(c.manage, "create_database", database="after") is not None and time.monotonic() < until:
            time.sleep(0.05)
        check(refusal(c.ask, look, database="shop") == "database_unavailable", "a database that the server had given up on was opened again")
        check((code := refusal(c.ask, "create table T (n int)", database="after")) is None, f"a database made after that gets {code}")
        server.stop()
        server.start()
        check((code := refusal(server.client().ask, look, database="shop")) is None, f"after a new start it gets {code}")


def never_finished(program):
    """The server is killed while it makes databases. Nobody will ever open those, so the next start doesn't need files for them. With a
    lot of them it couldn't start, and only a start would have cleared them up. `create-database` clears them up too."""
    connections = 5
    with Real(program, ("a",), slow=(100, "databases/"), connections=connections, running=connections) as server:
        def wanted():
            """How many files a start asks for. It says so if it can't have them."""
            ran = subprocess.run(["prlimit", "--nofile=100", program, "serve", server.data, "port=0", f"connections={connections}", f"running={connections}"], capture_output=True, text=True, timeout=60)
            found = re.search(r"connections need (\d+) open files", ran.stderr)
            check(ran.returncode == 1 and found is not None, f"a start with room for 100 files ended with {ran.returncode}: {ran.stderr[-600:]}")
            return found and int(found[1])

        def folders():
            return {p.name for p in (server.data / "databases").iterdir()}

        def make(name):
            with contextlib.suppress(ConnectionError, http.client.HTTPException):  # The server is killed before it can answer.
                refusal(server.client(timeout=60).manage, "create_database", database=name)

        before, tries, left, listed = wanted(), 0, set(), ["a"]
        # On a very busy machine, they can be finished before this gets to kill it.
        while len(left) - len(listed) < 2:
            tries += 1
            if tries > 5:
                raise SystemExit(f"This shows nothing: the server was killed {tries - 1} times while it made databases, and there are {len(left)} folders for {listed}")
            server.start()
            there = len(folders())
            for i in range(3):
                threading.Thread(target=make, args=(f"b{tries}.{i}",), daemon=True).start()
            until = time.monotonic() + 30
            while len(folders()) < there + 2 and time.monotonic() < until:
                time.sleep(0.01)
            server.stop(9)
            left, listed = folders(), server.command("databases", server.data).stdout.split()
        check(wanted() == before + 4 * (len(listed) - 1), f"with {len(left) - len(listed)} databases that were never finished, a start wants {wanted()} files instead of {before}")
        # Someone has a file of their own in there. So the folders stay, and that's said even if the new database can't be made.
        for name in left - {"1"}:
            (server.data / "databases" / name / "notes.txt").write_text("mine")
        ran = server.command("create-database", server.data, "a", works=False)
        check(ran.returncode == 1 and "'a' wasn't made" in ran.stderr, f"making a database with a name that's taken ended with {ran.returncode}: {ran.stderr}")
        cleared = {name for name in folders() if [p.name for p in (server.data / "databases" / name).iterdir()] == ["notes.txt"]}
        check(len(cleared) == len(left) - len(listed), f"{len(left) - len(listed)} databases were never finished, and `create-database` cleared up {sorted(cleared)}")
        check(all(f"databases/{name} stays, because" in ran.stderr for name in cleared), f"nobody said why {sorted(cleared)} stay: {ran.stderr}")


def removal_in_doubt(program):
    """The disk fails while a removal is being saved, so nobody knows whether the database still exists. Until that's certain, nobody may
    be told that a row was saved in it: if it did go, the row goes too. The others go on."""
    with Real(program, ("shop", "other"), plug=True) as server:
        server.start()
        for name in ("shop", "other"):
            server.client().ask("create table T (n int)", database=name)
        c, sure, is_there = server.client(), 0, True
        for turn in range(12):
            server.fail_flush("/users/", lose=turn % 2 == 0, always=100)
            try:
                c.manage("remove_database", database="shop")
                check(False, "a removal was saved on a disk that doesn't work")
            except Refused as e:
                check(e.maybe_done or e.code == "not_saved", f"the removal got {e}")
                if not e.maybe_done:
                    server.mend()
                    time.sleep(0.3)
                    continue
            sure += 1
            got = refusal(c.ask, f"insert into T set n = {turn}", database="shop")
            check(got == "database_unavailable", f"nobody knows whether this database was removed, and a write in it got {got or 'done'}")
            check((got := refusal(c.ask, f"insert into T set n = {turn}", database="other")) is None, f"another database got {got}")
            server.mend()
            until = time.monotonic() + 90
            while (got := refusal(c.ask, "select n from T", database="shop")) == "database_unavailable" and time.monotonic() < until:
                time.sleep(0.05)
            listed = "shop" in c.manage("list_databases")["databases"]
            check(listed == (got is None), f"with {got or 'an answer'} from it, the list says {listed}")
            if not listed:
                break
        check(sure > 0, "no removal was in doubt, so this shows nothing")
        # The same while one is being made. Whoever wants to know what became of it can't be told that it isn't there.
        make_user(server, c, "bob")
        made, kept = 0, 0
        # Its number is saved first, and its name later. So the disk stops working after each number of flushes.
        for turn in range(10):
            # A new start, because after many failures in a row the server waits a minute before it tries that disk again.
            check(server.stop() == 0, "it didn't stop")
            server.start()
            c, bob, name = server.client(), server.client("bob"), f"new {turn}"
            server.fail_flush("/users/", lose=turn % 2 == 0, always=100, after=turn // 2)
            try:
                c.manage("create_database", database=name)
            except Refused as e:
                if e.maybe_done:
                    made += 1
                    check((got := refusal(c.ask, "create table T (n int)", database=name)) == "database_unavailable", f"nobody knows whether this database was made, and a request in it got {got or 'done'}")
                    check((got := refusal(bob.ask, "create table T (n int)", database=name)) == "unknown_database", f"someone who may not see it got {got or 'done'}")
            server.mend()
            until = time.monotonic() + 90
            while ((got := refusal(c.ask, "create table T (n int)", database=name)) == "database_unavailable" or refusal(c.manage, "list_databases")) and time.monotonic() < until:
                time.sleep(0.05)
            listed = name in c.manage("list_databases")["databases"]
            check(listed == (got is None), f"with {got or 'an answer'} from it, the list says {listed}")
            kept += listed
        check(made > 0, "no new database was in doubt, so this shows nothing")
        print(f"  {sure} removals were in doubt, and {made} new databases. {kept} of those were there afterwards")
        time.sleep(2)
        check(" stays" not in server.log(), f"the files of a database that never came to be are still there: {server.odd_lines()[-3:]}")
        check(server.stop() == 0, "it didn't stop")
    # Setup shows a password only once it's saved. If nobody knows whether it was, following the advice has to end with an admin.
    unsure = 0
    for works in range(20):
        with Real(program, (), plug=True) as server:
            data = server.folder / "new"
            server.fail_flush("/users/", always=100, after=works)
            env = {**os.environ, "LD_PRELOAD": str(server.plug), "PLUG_ROOT": str(server.folder), "PLUG_JOURNAL": str(server.folder / "journal"), "PLUG_FAIL": str(server.folder / "fail")}
            ran = subprocess.run([server.program, "setup", data, "ann", ANY_DISK], env=env, capture_output=True, text=True, timeout=60)
            if ran.returncode == 0:
                break
            check(not ran.stdout, f"setup failed and showed a password: {ran.stderr}")
            unsure += "nobody knows" in ran.stderr
            again = server.command("setup", data, "bea" if "another name" in ran.stderr else "ann", works=False)
            check(again.returncode == 0 and again.stdout.strip(), f"setup said {ran.stderr!r}, and then {again.stderr!r}")
    check(ran.returncode == 0 and unsure > 0, f"setup was in doubt {unsure} times, and at last it ended with {ran.returncode}")
    # The commands have to say it too, wherever in their work the disk stops working.
    for action, name, done in (("remove-database", "shop", "Removed"), ("create-database", "new", "Made")):
        unsure = 0
        for works in range(20):
            with Real(program, plug=True) as server:
                server.fail_flush("/users/log", always=100, after=works)
                env = {**os.environ, "LD_PRELOAD": str(server.plug), "PLUG_ROOT": str(server.folder), "PLUG_JOURNAL": str(server.folder / "journal"), "PLUG_FAIL": str(server.folder / "fail")}
                ran = subprocess.run([server.program, action, server.data, name, *([ANY_DISK] if action == "create-database" else [])], env=env, capture_output=True, text=True, timeout=60)
                listed = name in server.command("databases", server.data).stdout.split()
                said = "\n".join(line for line in ran.stderr.split("\n") if not line.startswith("plug:"))
                if ran.returncode == 0:
                    check(done in said and listed == (action == "create-database"), f"{action} worked, and listed is {listed}: {said}")
                    if "plug:" not in ran.stderr:
                        break
                    continue
                check(ran.returncode == 1, f"{action} ended with {ran.returncode}: {said}")
                if "nobody knows" in said.lower():
                    unsure += 1
                    check("wasn't" not in said and "hemolith databases" in said, f"{action} says that it's certain and that it isn't: {said}")
                else:
                    # It says that nothing happened, so nothing may have.
                    check(listed == (action == "remove-database"), f"after {works} flushes, {action} said this, and listed is {listed}: {said}")
        else:
            check(False, f"{action} still fails after {works} flushes")
        check(unsure > 0, f"{action} was never in doubt, so this shows nothing")


def while_making(program):
    """While a database is being made, the save of another change fails, so the server reads its list again. The new one is on it, and
    only half made. It mustn't be taken for what's left of one that nobody finished."""
    with Real(program, ("one",), plug=True) as server:
        server.env["PLUG_SLOW"] = f"200 {server.data}/databases/2"
        server.start()
        c, got = server.client(timeout=60), []
        making = threading.Thread(target=lambda: got.append(refusal(server.client(timeout=60).manage, "create_database", database="two")))
        making.start()
        until = time.monotonic() + 30
        while not (server.data / "databases/2/data.new").exists() and time.monotonic() < until:
            time.sleep(0.005)
        server.fail_flush("/users/log")
        failed = refusal(c.manage, "remove_database", database="one")
        server.mend()
        while refusal(c.manage, "list_databases") and time.monotonic() < until:
            time.sleep(0.02)
        check(failed is not None and making.is_alive(), "nothing failed while the database was being made, so this shows nothing")
        making.join()
        check(got == [None], f"making a database got {got[0]}, because another change failed meanwhile")
        for again in (False, True):
            if again:
                check(server.stop() == 0, "it didn't stop")
                server.start()
                c = server.client()
            else:
                check((code := refusal(c.ask, "create table T (n int); insert into T set n = 7", database="two")) is None, f"a write in the new database got {code}")
            code = refusal(c.ask, "select n from T", database="two")
            check(code is None and c.value("select n from T", database="two") == 7, f"{'after a restart' if again else 'at first'} the row in the new database is gone: {code}")


def another_list(program):
    """While a database is being made, the disk fails and another disk appears in its place, with an older list on it. That list has never
    heard of the new database, so nobody may be told that it was made: the next start wouldn't know it either."""
    with Real(program, ("one",), plug=True) as server:
        # It takes a while to make the second one, so that all this fits in between.
        server.env["PLUG_SLOW"] = f"200 {server.data}/databases/2"
        users, spare, away = server.data / "users", server.folder / "spare", server.folder / "away"
        shutil.copytree(users, spare)
        server.start()
        c, got = server.client(), []
        making = threading.Thread(target=lambda: got.append(refusal(server.client(timeout=60).manage, "create_database", database="two")))
        making.start()
        until = time.monotonic() + 30
        while not (server.data / "databases/2/data.new").exists() and time.monotonic() < until:
            time.sleep(0.005)
        away.mkdir()
        users.rename(away / "users")
        spare.rename(users)
        # The server still has the old files open. When a flush fails, it opens whatever is there now.
        server.fail_flush("/away/users/log")
        refusal(c.manage, "remove_database", database="one")
        while "one" not in (refusal(c.manage, "list_databases") or c.manage("list_databases")["databases"]) and time.monotonic() < until:
            time.sleep(0.05)
        check(making.is_alive(), "the database was made too fast, so this shows nothing")
        making.join()
        listed = c.manage("list_databases")["databases"]
        check(got[0] is not None and "two" not in listed, f"making a database that isn't on the list any more got {got[0] or 'done'}, and the list says {listed}")
        check(server.stop() == 0, "it didn't stop")
        said = server.command("databases", server.data).stdout.split()
        check(said == listed, f"it said that there are {listed}, and after a restart there are {said}")
        check((server.data / "databases/2/data").exists() or (server.data / "databases/2/data.new").exists(), "the files that the list doesn't know are gone")


def log_limits(program):
    """A log that was filled with one `log_mb` opens with any other, bigger or smaller. If the disk is too small for `log_mb`, the server
    clears the log and goes on, so no write is refused."""
    size, rng, rows = 250_000, random.Random(3), {}

    def fill(c, mb):
        for _ in range(mb * 1_000_000 // size):
            n, text = rng.randrange(10), rng.randbytes(size // 2).hex()
            c.ask("update T set body = $b where n = $n", {"b": text, "n": n})
            rows[n] = text

    def look(c, when):
        wrong = [n for n, text in rows.items() if c.value("select body from T where n = $n", {"n": n}) != text]
        check(not wrong and c.value("select count(*) from T") == 10, f"{when} these rows are wrong: {wrong}")

    def make(c):
        c.ask("create table T (n int unique, body text)")
        rows.clear()
        for n in range(10):
            c.ask("insert into T set n = $n, body = ''", {"n": n})
            rows[n] = ""

    def logs(server):
        return [(server.data / "databases/1" / name).stat().st_size for name in ("log0", "log1")]

    with Real(program, log_mb=1) as server:
        server.start()
        make(server.client())
        for before, after, mb in ((1, 64, 5), (64, 1024, 30), (1024, 1, 50), (1, 16_384, 5), (16_384, 64, 5)):
            fill(server.client(timeout=60), mb)
            server.stop(signal.SIGKILL)
            sizes = logs(server)
            server.settings["log_mb"] = after
            server.start()
            c = server.client(timeout=60)
            look(c, f"after a kill with log_mb={before} and a start with {after},")
            if before == 1024:
                check(max(sizes) > 64_000_000, f"the log never got full, so this shows nothing: {sizes}")
        check(server.stop() == 0 and not server.odd_lines(), f"it said {server.odd_lines()}")
        server.settings["log_mb"] = 16_385
        server.begin()
        until = time.monotonic() + 60
        while server.alive() and not server.find_port() and time.monotonic() < until:
            time.sleep(0.02)
        check(server.process.poll() == 1 and "log_mb" in server.log() and "16384" in server.log(), f"with log_mb=16385 it ended with {server.process.poll()} and said {server.log()}")
    with Real(program, disk_mb=150, log_mb=1024) as server:
        server.start()
        c = server.client(timeout=60)
        make(c)
        for part in range(4):
            code = refusal(fill, c, 100)
            check(code is None, f"on a disk of 150 MB, after {part} times 100 MB of changes, a write was refused with {code}")
            look(c, f"on a disk of 150 MB, after {part + 1} times 100 MB of changes,")
            if code:
                break
        room = subprocess.run(["nsenter", "--preserve-credentials", "-U", "-m", "-t", str(server.process.pid), "df", "--output=pcent", str(server.data)], capture_output=True, text=True)
        check(int(room.stdout.split()[-1].rstrip("%")) > 90, f"the disk never got full, so this shows nothing: {room}")
        check(server.stop() == 0, "it didn't stop")


def odd_settings(program):
    """Whatever a setting is, the server either works or says what's wrong with it. It never just crashes."""
    settings = ["port"] + re.findall(r'^        "(\w+)" => (?:s\.|o\.)', (WORKSPACE / "hemolith/program/settings.blood").read_text(), re.M)
    check(len(settings) > 25, f"only found the settings {settings}")
    started = 0
    with Real(program, ("shop",)) as server:
        for name in settings:
            for value in (0, 2 ** 64 - 1):
                server.settings = {name: value}
                server.begin()
                until = time.monotonic() + 60
                while server.alive() and not server.find_port() and time.monotonic() < until:
                    time.sleep(0.005)
                if server.find_port():
                    started += 1
                    try:
                        server.client().ask("select 1 as one")
                    except Refused:
                        pass  # such as a limit of no work at all
                    check(server.stop() == 0, f"with {name}={value} it didn't stop cleanly: {server.log()[-300:]}")
                    continue
                check(not server.alive(), f"with {name}={value} it neither starts nor ends")
                code = server.stop(signal.SIGKILL) if server.alive() else server.process.returncode
                check(code == 1 and "trap" not in server.log() and server.log().count("\n") <= 2, f"with {name}={value} it ended with {code}: {server.log()[-300:]}")
    print(f"  {len(settings)} settings, and it started {started} times out of {2 * len(settings)}")


def add_until_it_fails(c, database, n):
    """Adds rows from `n` on, until a flush fails. Gives the numbers that were saved, and the one that nobody knows about."""
    saved = []
    while True:
        try:
            c.ask("insert into T set n = $n", {"n": n}, database=database)
        except Refused as e:
            return saved, (n if e.maybe_done else None)
        saved.append(n)
        n += 1


def stays_shut(program):
    """On a disk that Hemolith wasn't tested on, nothing is opened again after the disk has failed, until somebody starts the server again. It
    says what to do before that, and whoever does it finds every row there, both on the disk and in the copy."""
    look = "select n from T order by n"
    with Real(program, ("shop", "other"), plug=True) as server:
        server.env["PLUG_KIND"] = BTRFS
        server.start()
        c = server.client()
        for name in ("shop", "other"):
            c.ask("create table T (n int)", database=name)
        saved, fresh = [], 0

        def is_shut(folder, probe):
            """It says so, and it stays like that though the disk works again. On ext4 it's open again within a tenth of a second."""
            advice = f"First copy the folder {folder} to another disk. Then restart the computer if you can"
            until = time.monotonic() + 20
            while advice not in server.log() and time.monotonic() < until:
                time.sleep(0.05)
            check(server.log().count(advice) == 1, f"after {folder}'s disk failed, the log says {server.log()[-900:]}")
            check("be opened again." not in server.log(), f"it says that it opens {folder} again: {server.log()[-900:]}")
            until = time.monotonic() + 3
            while (code := probe()) is not None and time.monotonic() < until:
                time.sleep(0.05)
            check(code is not None, f"{folder} was opened again after its disk failed")
            return code

        def after_a_copy(folder, uses_copy):
            """What the log says to do, with the server still running for the copy."""
            aside = server.folder / "copy"
            shutil.copytree(server.data / folder, aside)
            code = server.stop()
            server.mend()
            last = server.log().strip().split("\n")[-1]
            check(code == 1 and last.startswith(NOT_CLOSED + folder) and f"First copy {folder} to another disk. Then restart the computer if you can" in last, f"with {folder} shut, it ended with {code} and {last}")
            if uses_copy:
                shutil.rmtree(server.data / folder)
                shutil.copytree(aside, server.data / folder)
            shutil.rmtree(aside)
            server.start()
            return server.client()

        for turn, where in enumerate(("log", "data", "log", "")):
            # No number is ever used twice, so a row that's missing or there twice shows.
            for n in range(fresh, fresh + 20):
                c.ask("insert into T set n = $n", {"n": n}, database="shop")
            server.fail_flush(f"/databases/1/{where}")
            more, maybe = add_until_it_fails(c, "shop", fresh + 20)
            saved += [*range(fresh, fresh + 20), *more]
            fresh = saved[-1] + 2
            code = is_shut("databases/1", lambda: refusal(c.ask, look, database="shop"))
            check(code == "database_unavailable", f"a database that stays shut gets {code}")
            check(refusal(c.ask, look, database="other") is None and refusal(c.manage, "create_role", role=f"r{turn}") is None, "the rest of the server doesn't work")
            c = after_a_copy("databases/1", uses_copy=turn % 2 == 1)
            there = [n for n, in c.ask(look, database="shop")["rows"]]
            check(there in (saved, sorted([*saved, *([] if maybe is None else [maybe])])), f"rows are missing, or there are others: {sorted(((had := collections.Counter(saved)) - (has := collections.Counter(there))) + (has - had))[:20]}")
            saved = there

        # It fails while the server opens it.
        server.stop()
        server.fail_flush("/databases/1/", always=100)
        server.start(waits=False)
        c = server.client()
        server.mend()
        is_shut("databases/1", lambda: refusal(c.ask, look, database="shop"))
        server.stop()
        server.start()
        c = server.client()
        check([n for n, in c.ask(look, database="shop")["rows"]] == saved, "rows are missing after an opening that failed")

        # The small database. Only changes to it need it.
        server.fail_flush("/users/")
        check(refusal(c.manage, "create_role", role="late") is not None, "a role was saved on a disk that failed")
        code = is_shut("users", lambda: refusal(c.manage, "create_role", role="later"))
        check(code == "not_saved", f"a change while the small database stays shut gets {code}")
        check(refusal(server.client().ask, look, database="shop") is None, "a login or a query doesn't work while the small database is shut")
        c = after_a_copy("users", uses_copy=True)
        check(refusal(c.manage, "create_role", role="latest") is None, "a role can't be saved after a new start")

        # It fails while the server stops, so nothing was said before the last line.
        c.ask("insert into T set n = $n", {"n": saved[-1] + 1}, database="shop")
        saved.append(saved[-1] + 1)
        server.fail_flush("/databases/1/data", always=100)
        c = after_a_copy("databases/1", uses_copy=False)
        check([n for n, in c.ask(look, database="shop")["rows"]] == saved, "rows are missing after a stop that failed")
        check(server.stop() == 0, "it didn't stop")
        print(f"  shut after a failure while it was used, while it opened and while it stopped, and in the small database. {len(saved)} rows, and all were there each time")


def any_disk(program):
    """On a disk that Hemolith wasn't tested on, it only makes a database if it's told to. Then it warns about it at each start."""
    memory = Path("/dev/shm")
    if "tmpfs" not in subprocess.run(["stat", "-f", "-c", "%T", memory], capture_output=True, text=True).stdout:
        print("  not looked at, because there's no disk in memory here")
        return
    folder = Path(tempfile.mkdtemp(prefix="hemolith-any-disk-", dir=memory))
    try:
        for words in ((), ("allow_unproven_disk=0",), ("allow_unproven_disk=1", "more")):
            ran = subprocess.run([program, "setup", folder / "data", "ann", *words], capture_output=True, text=True, timeout=60)
            check(ran.returncode == 1 and not ran.stdout and not (folder / "data").exists(), f"setup with {words} on a disk in memory ended with {ran.returncode}: {ran.stderr}")
            if not words:
                check("tmpfs" in ran.stderr and "ext4 or XFS" in ran.stderr and "allow_unproven_disk" in ran.stderr, f"setup on a disk in memory says: {ran.stderr}")
        password = subprocess.run([program, "setup", folder / "data", "ann", ANY_DISK], check=True, capture_output=True, text=True, timeout=60).stdout.strip()
        # Another admin for a server that's there already makes no database.
        ran = subprocess.run([program, "setup", folder / "data", "bob"], capture_output=True, text=True, timeout=60)
        check(ran.returncode == 0 and ran.stdout, f"a second admin on a disk in memory ended with {ran.returncode}: {ran.stderr}")
        for words, works in (((), False), (("allow_unproven_disk=0",), False), ((ANY_DISK,), True)):
            ran = subprocess.run([program, "create-database", folder / "data", "made", *words], capture_output=True, text=True, timeout=60)
            check((ran.returncode == 0) == works, f"create-database with {words} on a disk in memory ended with {ran.returncode}: {ran.stderr}")
            if not words:
                check("tmpfs" in ran.stderr and "allow_unproven_disk" in ran.stderr, f"create-database on a disk in memory says: {ran.stderr}")
            listed = subprocess.run([program, "databases", folder / "data"], capture_output=True, text=True, timeout=60).stdout.split()
            check(listed == ["made"] * works, f"after create-database with {words} there's {listed}")
        # The same goes for putting a backup in a new server. A full check goes ahead, because nobody keeps what it makes.
        export, people = folder / "export", folder / "people"
        for words in (("export", folder / "data", "made", export), ("full-check", export), ("export-users", folder / "data", people)):
            subprocess.run([program, *words], check=True, capture_output=True, timeout=60)
        for command in (("load", folder / "second", "made", export), ("load-users", folder / "third", people), ("load", folder / "data", "again", export)):
            for words, works in (((), False), (("allow_unproven_disk=0",), False), ((ANY_DISK, "more"), False), ((ANY_DISK,), True)):
                ran = subprocess.run([program, *command, *words], capture_output=True, text=True, timeout=60)
                check((ran.returncode == 0) == works, f"{command} with {words} on a disk in memory ended with {ran.returncode}: {ran.stderr}")
                if not words:
                    check("tmpfs" in ran.stderr and "allow_unproven_disk" in ran.stderr, f"{command} on a disk in memory says: {ran.stderr}")
                if not works:
                    check(command[1] == folder / "data" or not command[1].exists(), f"{command} with {words} was refused, and left something behind")
        with Real(program, there=(folder, {"ann": password})) as server:
            # The third one tries the refused name again. None leaves the setting out.
            for allowed, name in ((None, "new"), (0, "new"), (1, "new"), (None, "newer")):
                server.settings["allow_unproven_disk"] = allowed
                server.start()
                c = server.client()
                got = refusal(c.manage, "create_database", database=name)
                check(got == (None if allowed else "not_saved"), f"with allow_unproven_disk={allowed}, making a database gets {got}")
                check((name in c.manage("list_databases")["databases"]) == bool(allowed), f"with allow_unproven_disk={allowed}, {name} is on the list or off it, and got {got}")
                check((code := refusal(c.ask, f"create table T{server.starts} (n int)", database="made")) is None, f"using a database on a disk in memory gets {code}")
                until = time.monotonic() + 10
                while "hasn't been tested" not in server.log() and time.monotonic() < until:
                    time.sleep(0.05)
                check(server.stop() == 0, "it didn't stop")
                said = [line for line in server.log().split("\n") if "hasn't been tested" in line]
                check(len(said) == 1 and f"The folder {folder / 'data'} is on tmpfs" in said[0] and "Keep backups" in said[0], f"the log says {said}")
        print("  refused without the setting, made with it, and one warning at each start")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


CHECKS = [any_disk, stays_shut, busy_disk, never_finished, many_at_once, number_not_saved, hidden_things, gone_offline, damaged_files, files_from_elsewhere, files_of_two_copies, failed_at_the_stop, names_used_again, removed_while_used, removed_while_waiting, stuck_log, one_at_a_time, private_folders, odd_names, room_for_files, little_memory, left_alone, removal_in_doubt, while_making, another_list, what_stays, last_words, log_limits, odd_settings]


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--only", default="")
    given = options.parse_args()
    program = given.program or build()
    if not any(given.only in run.__name__ for run in CHECKS):
        sys.exit(f"nothing here is called {given.only}")
    for run in CHECKS:
        if given.only in run.__name__:
            print(run.__name__.replace("_", " "), flush=True)
            before = len(problems)
            try:
                run(program)
            except BadEnd as e:
                check(False, e)
            except Exception:
                check(False, f"{run.__name__} broke: {traceback.format_exc()[-900:]}")
            if len(problems) == before:
                print("  fine", flush=True)
    if problems:
        sys.exit(f"{len(problems)} problems")


if __name__ == "__main__":
    main()
