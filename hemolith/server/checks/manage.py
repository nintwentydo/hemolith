#!/usr/bin/env python3
"""Checks managing users, roles and databases over HTTP.

What the server should answer comes from hemolith/access/checks/expected.py. That works the rules out in Python
and shares no code with Hemolith.

Usage: manage.py [--program STAND_IN] [--only WORDS]
       HEMOLITH_PASSWORD=... manage.py --server HOST:PORT --user ADMIN [--restart COMMAND] [--only WORDS]

Without --program it builds the stand-in first.

With --server it checks one that's running, whatever is behind it. It has to be a new one, with one admin and no
roles or databases, because every check removes everything. COMMAND kills that server without warning and starts it
again at the same address. The checks that need the stand-in's bad disk are left out, and it says which.
"""

import argparse
import base64
import http.client
import itertools
import json
import os
import random
import re
import signal
import socket
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(1, str(Path(__file__).resolve().parents[2] / "access" / "checks"))
import expected
from answers import Wrong, expect, run, run_on, v7
from client import DATABASES, TABLES, Incomplete, Refused, basic, build, permission, side_by_side
from given import Given

STATUS = {
    "not_allowed": 403, "bad_login": 401, "unknown_user": 404, "unknown_role": 404, "unknown_database": 404, "unknown_table": 404, "name_taken": 409,
    "name_empty": 400, "name_too_long": 400, "password_too_short": 400, "password_too_long": 400, "last_admin": 409, "not_a_manager": 409, "maker_cannot_hand_out": 409,
}


def tried(client, action, **fields):
    """The answer, or the code it was refused with."""
    try:
        return client.manage(action, **fields)
    except Refused as e:
        expect(e.status == STATUS.get(e.code, e.status), f"{e.code} came with a {e.status}")
        expect(e.settled is False, f"{e.error} says it's settled")
        return e.code


def works(server, name, password):
    """Whether someone can log in."""
    c = server.log_in(name, password)
    status, body = c.send(json.dumps({"database": "no such one", "query": "who"}))
    c.close()
    code = json.loads(body)["error"]["code"]
    expect((status, code) in ((401, "bad_login"), (404, "unknown_database")), f"logging in as {name!r} got {status} {code}")
    return status == 404


def sees(client, database):
    """Whether a login is told that there's such a database. The query itself doesn't matter."""
    status, body = client.send(json.dumps({"database": database, "query": "nonsense"}))
    return json.loads(body)["error"]["code"] != "unknown_database"


def everything(client):
    """All that an admin can see."""
    return client.manage("list_users"), client.manage("list_roles"), client.manage("list_databases")


def number_in(server):
    """The databases and tables by name, from the stand-in's own file, with their numbers."""
    raw = (server.folder / "users.databases").read_bytes()
    at = 0

    def u32():
        nonlocal at
        at += 4
        return int.from_bytes(raw[at - 4: at], "little")

    def numbered():
        nonlocal at
        number, size = u32(), u32()
        at += size
        return number, raw[at - size: at].decode()

    following, found = u32(), {}
    for _ in range(u32()):
        number, name = numbered()
        u32()
        found[name] = number
        for _ in range(u32()):
            numbered()
    return following, found


# --- Against the rules worked out in Python --------------------------------------------------------------


def short(p):
    """A permission from expected.py, the way `permission` takes it."""
    return f"{p[0]}:{p[1]}" + (f".{p[2]}" if len(p) == 3 and p[2] != "*" else "")


def as_words(sent):
    """A permission from an answer, the way expected.py writes it."""
    allow = sent["allow"]
    if sent.get("all_databases") is True:
        expect(set(sent) == {"allow", "all_databases"}, f"an odd permission: {sent}")
        return f"{allow} *"
    number = {v: k for k, v in DATABASES.items()}[sent["database"]]
    if allow in ("structure", "export"):
        expect(set(sent) == {"allow", "database"}, f"an odd permission: {sent}")
        return f"{allow} {number}"
    if "table" in sent:
        expect(set(sent) == {"allow", "database", "table"}, f"an odd permission: {sent}")
        return f"{allow} {number}.{ {v: k for k, v in TABLES[number].items()}[sent['table']]}"
    expect(sent["all_tables"] is True and set(sent) == {"allow", "database", "all_tables"}, f"an odd permission: {sent}")
    return f"{allow} {number}.*"


def shown_users(answer):
    out = []
    for u in answer["users"]:
        expect(("hands_out" in u) == (u["kind"] == "manager"), f"{u}")
        expect(set(u) <= {"name", "kind", "roles", "hands_out", "made_by"}, f"a user has more in it than it should: {u}")
        out.append(f"[{u['name']} {u['kind']} {u.get('made_by', '-')} {','.join(u['roles'])} / {','.join(u.get('hands_out', []))}]")
    return "ok " + " ".join(out)


def shown_roles(answer):
    return "ok " + " ".join(f"[{r['name']} {','.join(sorted(map(as_words, r['permissions']))) if 'permissions' in r else '?'}]" for r in answer["roles"])


def one_history(seed, steps):
    """Random requests, half of them from managers trying their luck. Every reply, both lists, and what each login
    may do in the very next request have to be what the rules say. The server crashes a few times on the way."""

    def check(server):
        rng = random.Random(seed)
        first = "a-password-for-the-first-admin"
        expect(server.client().manage("replace_password", user="ada", password=first) == {}, "ada's password")
        creds, asked, codes = [], 0, set()
        for step, (request, want, w) in enumerate(expected.one_history(seed, steps)):
            what, args = request[0], request[1:]
            if step == 0:
                creds = [("ada", first)]
                continue
            if what == "setup":
                # The setup command can't run beside a server. An admin making an admin comes to the same.
                boss = next(i for i, p in enumerate(w.logins) if p in w.people and p.kind == "admin" and i < len(creds))
                what, args = "create", (boss, args[0], "admin", [], args[1])
            # Whatever goes wrong here, one of these is an admin.
            server.admins = creds + [(p.name, p.password) for p in w.logins]
            if what == "login":
                expect(works(server, *args) == want.startswith("ok"), f"step {step}: {request} should be {want}")
                continue
            if what != "check":
                by = args[0]
                c = server.log_in(*creds[by])
                gone = want == "not_allowed" and w.logins[by] not in w.people
                fields, field = fields_for(what, args, rng)
                got = tried(c, NAMES[what], **fields)
                if gone:
                    want = "bad_login"
                if want.startswith("ok"):
                    right = {} if field is None else {field: [x for x in want[3:].split(",") if x]}
                    if field == "still_allowed_by" and isinstance(got, dict):
                        got = {field: sorted(map(as_words, got[field]))}
                else:
                    right = want.split(" ")[0]
                    codes.add(right)
                expect(got == right, f"step {step}: {request} got {got}, and should get {want}")
                c.close()
                asked += 1
            creds = [(p.name, p.password) for p in w.logins]
            if step % 97 == 96:
                server.crash()
            who = rng.randrange(len(creds))
            if w.actor(who) is None:
                if not any(p.name == creds[who][0] and p.password == creds[who][1] for p in w.people):
                    expect(not works(server, *creds[who]), f"step {step}: {creds[who][0]} is gone and can still log in")
                continue
            c = server.log_in(*creds[who])
            for action, mine, shown in (("list_users", w.users, shown_users), ("list_roles", w.rolelist, shown_roles)):
                right, got = expected.reply(mine, who), tried(c, action)
                got = got if isinstance(got, str) else shown(got)
                expect(got == right, f"step {step}: after {request}, {action} for {creds[who][0]} got\n{got}\nand should get\n{right}")
            for need in rng.sample(expected.NEEDS, 3):
                person, d = w.logins[who], need[1]
                may, shows = w.can(person, need), person.kind == "admin" or any(p[1] in (d, "*") for r in person.roles for p in r.permissions)
                if not server.is_stand_in:
                    expect(sees(c, DATABASES[d]) == shows, f"step {step}: {creds[who][0]} {'should' if shows else 'should not'} see {DATABASES[d]}")
                    continue
                try:
                    got = c.value(f"may {short(need)} 0", database=DATABASES[d])
                except Refused as e:
                    got = e.code
                expect(got == (("yes yes" if may else "no no") if shows else "unknown_database"), f"step {step}: {creds[who][0]} asked for {need} and got {got}")
            c.close()
        print(f"      history {seed}: {asked} changes tried, refused in {len(codes)} ways")

    check.__name__ = f"history_{seed}"
    return check


NAMES = {
    "create": "create_user", "remove": "remove_user", "password": "replace_password", "give": "give_role", "take": "take_role", "hand": "allow_handing_out",
    "unhand": "stop_handing_out", "newrole": "create_role", "delrole": "remove_role", "grant": "grant", "revoke": "revoke",
}


def fields_for(what, args, rng):
    """What to send, and the field that the answer should have."""
    if what == "create":
        fields = {"user": args[1], "kind": args[2], "roles": args[3], "password": args[4]}
        if args[2] == "ordinary" and rng.random() < 0.5:
            del fields["kind"]
        if not args[3] and rng.random() < 0.5:
            del fields["roles"]
        return fields, None
    if what in ("remove", "password"):
        return ({"user": args[1]}, "removed") if what == "remove" else ({"user": args[1], "password": args[2]}, None)
    if what in ("newrole", "delrole"):
        return {"role": args[1]}, None
    if what in ("grant", "revoke"):
        return {"role": args[1], "permissions": [permission(short(args[2]))]}, "still_allowed_by" if what == "revoke" else None
    return {"user": args[1], "role": args[2]}, "taken_from" if what == "unhand" else None


# --- What a login isn't told ------------------------------------------------------------------------------


def a_small_office(server):
    """An admin, two managers with a role each, and someone made by each of the three."""
    root = server.client()
    for role in ("reads", "writes", "hidden"):
        root.manage("create_role", role=role)
    root.manage("grant", role="reads", permissions=[permission("read:1")])
    root.manage("grant", role="hidden", permissions=[permission("read:2")])
    for name, role in (("mgr_a", "reads"), ("mgr_b", "writes")):
        server.passwords[name] = root.manage("create_user", user=name, kind="manager")["password"]
        root.manage("allow_handing_out", user=name, role=role)
        server.passwords[f"by_{name}"] = server.client(name).manage("create_user", user=f"by_{name}", roles=[role])["password"]
    server.passwords["by_root"] = root.manage("create_user", user="by_root", roles=["hidden"])["password"]
    return root


def refusals_hide_names(server):
    """Naming something a login may not know gets the same answer, byte for byte, as naming what isn't there."""
    a_small_office(server)
    before = everything(server.client())
    users, missing = ["root", "mgr_b", "by_mgr_b", "by_root"], {}
    for name in users + ["hidden", "writes", "shop", "vault"]:
        missing[name] = "".join("q" if x.isalnum() else x for x in name)
    good = "a-password-long-enough-1"
    seen = 0
    for login in ("mgr_a", "by_mgr_a"):
        c = server.client(login)

        def same(action, name, status, code, **fields):
            nonlocal seen
            answers = []
            for shown in (name, missing[name]):
                sent = json.loads(json.dumps(fields).replace("NAME", shown))
                got = c.post("/manage", json.dumps({"action": action, **sent}))
                answers.append((got[0], got[1].replace(shown.encode(), b"NAME")))
            expect(answers[0] == answers[1], f"{login} sent {action} for {name} and got {answers[0]}. For something that isn't there it's {answers[1]}")
            got = answers[0][0], json.loads(answers[0][1])["error"]["code"]
            expect(got == ((403, "not_allowed") if login != "mgr_a" else (status, code)), f"{login} sent {action} for {name} and got {got}")
            seen += 1

        for name in users:
            for more in ({}, {"password": good}, {"password": "short"}):
                same("replace_password", name, 404, "unknown_user", user="NAME", **more)
            same("remove_user", name, 404, "unknown_user", user="NAME")
            for action in ("give_role", "take_role"):
                same(action, name, 404, "unknown_user", user="NAME", role="reads")
                same(action, name, 404, "unknown_user", user="NAME", role="hidden")
        for name in ("hidden", "writes"):
            for action in ("give_role", "take_role"):
                same(action, name, 404, "unknown_role", user="by_mgr_a", role="NAME")
            same("create_user", name, 404, "unknown_role", user="new", roles=["NAME"])
            same("create_user", name, 404, "unknown_role", user="new", roles=["reads", "NAME"], password=good)
            for action in ("create_role", "remove_role"):
                same(action, name, 403, "not_allowed", role="NAME")
            for action in ("grant", "revoke"):
                same(action, name, 403, "not_allowed", role="NAME", permissions=[permission("read:1")])
            for action in ("allow_handing_out", "stop_handing_out"):
                same(action, name, 403, "not_allowed", user="mgr_a", role="NAME")
        for name in ("shop", "vault"):
            for action in ("create_database", "remove_database"):
                same(action, name, 403, "not_allowed", database="NAME")
            for action in ("grant", "revoke"):
                same(action, name, 403, "not_allowed", role="reads", permissions=[{"allow": "read", "database": "NAME", "table": "Order"}])
                same(action, name, 403, "not_allowed", role="reads", permissions=[{"allow": "export", "database": "NAME"}])
        expect(tried(c, "list_databases") == "not_allowed", f"{login} can list databases")
        for kind in ("admin", "manager"):
            expect(tried(c, "create_user", user="new", kind=kind) == "not_allowed", f"{login} can make a {kind}")
    m = server.client("mgr_a")
    expect([u["name"] for u in m.manage("list_users")["users"]] == ["by_mgr_a"], "a manager sees other people's users")
    expect(m.manage("list_roles") == {"roles": [{"name": "reads"}]}, "a manager sees other roles, or what they allow")
    expect(everything(server.client()) == before, "a refusal changed something")
    print(f"      {seen} pairs of refusals were the same")


# --- Saving -----------------------------------------------------------------------------------------------


def try_changes(root, n):
    """One of each kind of change. They're worded so that `n` makes them new, and each would show in a list."""
    return [
        ("create_user", {"user": f"u{n}", "roles": ["r"], "password": f"password number {n:>10}"}), ("create_user", {"user": f"v{n}"}), ("replace_password", {"user": "keep", "password": f"password number {n:>10}"}),
        ("remove_user", {"user": "gone"}), ("give_role", {"user": "keep", "role": "r"}), ("take_role", {"user": "has", "role": "r"}), ("allow_handing_out", {"user": "m", "role": "r"}),
        ("stop_handing_out", {"user": "m2", "role": "r"}), ("create_role", {"role": f"r{n}"}), ("remove_role", {"role": "old"}), ("grant", {"role": "r", "permissions": [permission("read:1.1")]}),
        ("revoke", {"role": "r", "permissions": [permission("add:1")]}), ("create_database", {"database": f"d{n}"}), ("remove_database", {"database": "vault"}),
    ]


def saving_fails(server):
    """However saving fails, what's in use is what's on the disk, and the error says which of the two it is."""
    root = server.client()
    for role in ("r", "old"):
        root.manage("create_role", role=role)
    root.manage("grant", role="r", permissions=[permission("add:1")])
    first = "the first password of keep"
    root.manage("create_user", user="keep", password=first)
    root.manage("create_user", user="gone")
    root.manage("create_user", user="has", roles=["r"])
    for m in ("m", "m2"):
        root.manage("create_user", user=m, kind="manager")
    root.manage("allow_handing_out", user="m2", role="r")
    before = everything(root)
    n = 0
    # What happens to each save in turn, and whether the answer can be sure that nothing changed.
    for fates, code, sure in [("n", "not_saved", True), ("f", "disk_full", True), ("o", "not_saved", True), ("w", "not_saved", True), ("oO", "not_saved", False), ("oN", "not_saved", False),
                              ("wO", "not_saved", False), ("wW", "not_saved", False), ("wN", "not_saved", False), ("wF", "not_saved", False)]:
        for action, fields in try_changes(root, n):
            n += 1
            if "database" in fields and fates not in ("n", "f", "o"):
                # A layer looks after its own list of databases, so there's no second try to put it back. See `unsure_databases`.
                continue
            root.ask(f"disk {fates}")
            try:
                got = root.manage(action, **fields)
                raise Wrong(f"{action} was confirmed with a disk that did {fates}: {got}")
            except Refused as e:
                own = "database" in fields and fates == "o"
                expect((e.status, e.code, e.maybe_done) == ((507 if code == "disk_full" else 503 if sure and not own else 500), code, not sure or own), f"{action} with {fates} got {e.status} {e.error}")
            expect(works(server, "keep", first) and not works(server, "keep", fields.get("password", "x" * 20)), f"{action} with {fates} changed a password")
            if not sure:
                # Something else may be on the disk, and a restart would go by that. So nobody can hear for sure what's there.
                for what, more in [("list_users", {}), ("list_roles", {}), ("list_databases", {}), ("remove_user", {"user": f"u{n - 1}"}), ("remove_role", {"role": f"r{n - 1}"}), ("create_role", {"role": "another"})]:
                    try:
                        raise Wrong(f"after {action} with {fates}, {what} got {root.manage(what, **more)}")
                    except Refused as e:
                        expect((e.status, e.code, e.maybe_done) == (503, "not_saved", False), f"after {action} with {fates}, {what} got {e}")
            root.ask("disk y")
            expect(everything(root) == before, f"{action} with {fates} changed what's in use")
            if n % 5 == 0:
                server.crash()
                root = server.client()
                expect(everything(root) == before, f"after {action} with {fates} and a crash, something else was saved")
        # The disk works again, and so does the next change.
        root.manage("create_role", role=f"after_{fates}")
        before = everything(root)
        server.crash()
        root = server.client()
        expect(everything(root) == before, f"after {fates}, what was saved isn't what was in use")
        expect(works(server, "keep", first), f"after {fates}, the password is another one")
    print(f"      {n} changes met a bad disk")


def keep_upkeep_busy(root):
    """Keeps the thread busy that would settle what nobody knows by itself, for as long as the server runs."""
    root.ask("upkeep 100000")
    calls = -1
    while calls != (calls := int(root.value("upkeep"))):
        time.sleep(1)


def unsure_databases(server):
    """After a save of the databases that nobody knows about, nobody hears anything about them until it's certain what's there."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("grant", role="r", permissions=[permission("read:1"), permission("read:1.1")])
    names = lambda: root.manage("list_databases")["databases"]
    n = 0
    for first, then in itertools.product("ow", ["", "O", "N", "W", "F"]):
        for action in ("create_database", "remove_database"):
            n += 1
            name = f"d{n}"
            if action == "remove_database":
                root.manage("create_database", database=name)
            before = names()
            changed = [*before, name] if action == "create_database" else [x for x in before if x != name]
            root.ask(f"disk {first}{then}")
            try:
                raise Wrong(f"{action} was confirmed with {first}{then}: {root.manage(action, database=name)}")
            except Refused as e:
                expect((e.status, e.code, e.maybe_done) == (500, "not_saved", True), f"{action} with {first}{then} got {e.status} {e.error}")
            asked = root.value("files")
            if then:
                for what, more in [("list_databases", {}), ("create_database", {"database": name}), ("remove_database", {"database": name}), ("create_database", {"database": "shop"}), ("remove_database", {"database": "never"}), ("list_roles", {}),
                                   ("grant", {"role": "r", "permissions": [permission("add:1")]}), ("grant", {"role": "r", "permissions": [{"allow": "structure", "database": name}]}), ("revoke", {"role": "r", "permissions": [permission("read:1")]})]:
                    try:
                        raise Wrong(f"after {action} with {first}{then}, {what} {more} got {root.manage(what, **more)}")
                    except Refused as e:
                        expect((e.status, e.code, e.maybe_done) == (503, "not_saved", False), f"after {action} with {first}{then}, {what} {more} got {e.status} {e.error}")
                expect(root.value("files") == asked, f"after {action} with {first}{then}, files were made while nobody knew which databases there are")
                expect([u["name"] for u in root.manage("list_users")["users"]] == ["root"] and root.value("may read:1.1 0") == "yes yes", "users or queries had to wait as well")
                root.ask("disk y")
            there = changed if first == "w" else before
            expect(names() == there, f"{action} with {first}{then} left {names()}")
            server.crash()
            root = server.client()
            expect(names() == there, f"after {action} with {first}{then} and a crash, there's {names()}")
            # Sending it again gives what the README says.
            again = tried(root, action, database=name)
            expect(again == ({} if first == "o" else "name_taken" if action == "create_database" else "unknown_database"), f"{action} again after {first}{then} got {again}")
            expect(names() == changed, f"{action} again after {first}{then} left {names()}")
    expect(root.manage("list_roles")["roles"][0]["permissions"] == [permission("read:1"), permission("read:1.1")], "a role changed")


def unsure_settles_itself(server):
    """Once the disk works again, the server makes sure without being asked. So does stopping it."""
    root = server.client()
    good = "a password that is long enough"
    root.manage("create_user", user="fired", password=good)
    before = everything(root)
    for how in ("by itself", "stopping"):
        # A slow upkeep keeps the thread busy that would try again, so that only stopping can put things right.
        slow = "upkeep 600" if how == "stopping" else "upkeep 0"
        for action, fields in [("remove_user", {"user": "fired"}), ("create_user", {"user": "ghost", "password": good}), ("replace_password", {"user": "fired", "password": good + "!"})]:
            calls = int(root.value(slow))
            while how == "stopping" and int(root.value("upkeep")) < calls + 2:
                time.sleep(0.005)
            root.ask("disk wN")
            expect(tried(root, action, **fields) == "not_saved", f"{action} was confirmed")
            if how == "stopping":
                root.ask("disk y")
                # An open connection makes stopping take longer.
                root.close()
                server.stop()
                server.start()
            else:
                root.ask("disk y")
                until = time.monotonic() + 20
                while root.value("letters"):
                    expect(time.monotonic() < until, "the server never tried again")
                    time.sleep(0.05)
                time.sleep(0.05)
                server.crash()
            root = server.client()
            expect(everything(root) == before, f"after {action} and {how}, something else was saved")
            expect(works(server, "fired", good) and not works(server, "ghost", good), f"after {action} and {how}, the wrong logins work")
    # It never waits for a change that's running, or the database's own upkeep would have to wait as well. This change's save fails, and
    # then it's stuck while it puts back what was there.
    root.ask("disk wh")
    got = []
    stuck = threading.Thread(target=lambda: got.append(tried(server.client(), "create_role", role="stuck")))
    stuck.start()
    until = time.monotonic() + 20
    while root.value("letters"):
        expect(time.monotonic() < until, "it never got to saving")
        time.sleep(0.002)
    calls, until = int(root.value("upkeep")), time.monotonic() + 8
    while int(root.value("upkeep")) < calls + 4:
        expect(time.monotonic() < until, "upkeep waits for a change")
        time.sleep(0.02)
    expect(not got, "the change had ended already, so this shows nothing")
    root.ask("disk y")
    stuck.join()
    expect(got == ["not_saved"] and everything(root) == before, f"the change got {got}")
    # When the disk still fails, all the server can do is say so.
    root.ask("disk wN")
    expect(tried(root, "remove_user", user="fired") == "not_saved", "it was confirmed")
    root.close()
    server.stop()
    expect("nobody knows whether the last change" in server.log(), "it stopped as if all was well")
    server.start()


def confirmed_means_saved(server):
    """Each change is there after a crash that comes as soon as it's confirmed."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("create_role", role="old")
    root.manage("grant", role="r", permissions=[permission("add:1")])
    for name in ("keep", "gone"):
        root.manage("create_user", user=name)
    root.manage("create_user", user="has", roles=["r"])
    for m in ("m", "m2"):
        root.manage("create_user", user=m, kind="manager")
    root.manage("allow_handing_out", user="m2", role="r")
    for action, fields in try_changes(root, 1):
        before = everything(root)
        got = root.manage(action, **fields)
        server.crash()
        root = server.client()
        after = everything(root)
        expect(after != before or action == "replace_password", f"{action} was confirmed and is lost")
        password = got.get("password") or fields.get("password")
        if password:
            expect(works(server, fields["user"], password), f"the password from {action} doesn't work after a crash")


class Saving:
    """A change that's stuck in the middle of being saved, until `finish`."""

    def __init__(self, server, action, **fields):
        self.server, self.root, self.answers = server, server.client(), []
        self.root.ask("disk h")
        self.thread = threading.Thread(target=lambda: self.answers.append(server.client().manage(action, **fields)))
        self.thread.start()
        until = time.monotonic() + 20
        while self.root.value("letters"):
            expect(time.monotonic() < until and self.thread.is_alive(), f"{action} never got to saving")
            time.sleep(0.002)

    def finish(self):
        expect(not self.answers, "it was confirmed before it was saved")
        self.root.ask("disk y")
        self.thread.join()
        expect(self.answers, "it failed")


def nothing_early(server):
    """While a change is being saved, everyone still sees the old state. Once it's confirmed, nobody does."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("grant", role="r", permissions=[permission("add:1")])
    good = "a password that is long enough"
    root.manage("create_user", user="old", password=good)
    root.manage("create_user", user="other", password=good)
    before = everything(root)
    for action, fields, name, password, then in [
        ("create_user", {"user": "new", "password": good}, "new", good, True), ("remove_user", {"user": "old"}, "old", good, False),
        ("replace_password", {"user": "other", "password": good + "!"}, "other", good, False), ("give_role", {"user": "new", "role": "r"}, None, None, None),
        ("create_database", {"database": "third"}, None, None, None), ("remove_database", {"database": "vault"}, None, None, None),
    ]:
        saving = Saving(server, action, **fields)
        during = everything(root)
        could = works(server, name, password) if name else None
        saving.finish()
        expect(during == before, f"{action} showed before it was saved")
        expect(could is None or could != then, f"{action} worked before it was saved")
        after = everything(root)
        expect(after != before or action == "replace_password", f"{action} was confirmed, and doesn't show")
        expect(name is None or works(server, name, password) == then, f"{action} was confirmed, and doesn't work")
        before = after


# --- At the same moment -----------------------------------------------------------------------------------


def two_at_once(server):
    """Changes from many clients at once are all there afterwards, and after a crash."""
    root = server.client()
    root.manage("create_role", role="all")
    root.manage("create_user", user="shared")
    server.passwords["mgr"] = root.manage("create_user", user="mgr", kind="manager")["password"]
    root.manage("allow_handing_out", user="mgr", role="all")
    passwords = {}

    def one(i):
        c = server.client("mgr" if i % 4 == 3 else "root")

        def change(action, **fields):
            # On a slow disk some wait too long. Those did nothing, so sending them again can't clash.
            for _ in range(20):
                got = tried(c, action, **fields)
                if got != "management_busy":
                    expect(isinstance(got, dict), f"{action} {fields} got {got}")
                    return got
            raise Wrong(f"{action} never got its turn")

        for k in range(6):
            passwords[f"u{i}_{k}"] = change("create_user", user=f"u{i}_{k}", roles=["all"])["password"]
            if i % 4 != 3:
                change("create_role", role=f"r{i}_{k}")
                change("give_role", user="shared", role=f"r{i}_{k}")
                change("grant", role="all", permissions=[permission(f"{['read', 'add', 'change', 'delete'][k % 4]}:{1 + i % 2}")])
                if k < 2:
                    change("create_database", database=f"d{i}_{k}")
        c.close()

    side_by_side([lambda i=i: one(i) for i in range(16)], 16)
    for go in ("before", "after"):
        users, roles, databases = everything(server.client())
        by_name = {u["name"]: u for u in users["users"]}
        expect({f"u{i}_{k}" for i in range(16) for k in range(6)} <= set(by_name), f"{go} a crash, a user is lost")
        given = {f"r{i}_{k}" for i in range(16) if i % 4 != 3 for k in range(6)}
        expect(given <= {r["name"] for r in roles["roles"]} and given == set(by_name["shared"]["roles"]), f"{go} a crash, a role is lost")
        expect(len(next(r for r in roles["roles"] if r["name"] == "all")["permissions"]) == 8, f"{go} a crash, a permission is lost")
        expect(len(databases["databases"]) == 2 + 24, f"{go} a crash, a database is lost")
        if go == "before":
            server.crash()
    side_by_side([lambda n=n, p=p: expect(works(server, n, p), f"{n}'s password doesn't work") for n, p in passwords.items()], 16)
    # Only one of many can have a name.
    for action, field, more in (("create_user", "user", {}), ("create_role", "role", {}), ("create_database", "database", {})):
        clients = [server.client() for _ in range(12)]
        got = side_by_side([lambda c=c: tried(c, action, **{field: "the one"}, **more) for c in clients], 12)
        expect(sum(isinstance(g, dict) for g in got) == 1 and got.count("name_taken") == 11, f"{action} twelve times at once got {got}")
        if field == "user":
            expect(works(server, "the one", next(g for g in got if isinstance(g, dict))["password"]), "the password that was given out doesn't work")
    if not server.is_stand_in:
        return
    following, numbers = number_in(server)
    expect(len(set(numbers.values())) == len(numbers) and following > max(numbers.values()), f"two databases share a number: {numbers}")


def nothing_works_after(server):
    """A login that's taken away never works for a request that starts once that's confirmed."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("grant", role="r", permissions=[permission("add:1")])
    late, tries = [], 0
    for go in range(24):
        name, how = f"u{go}", ["remove_user", "replace_password", "take_role", "revoke"][go % 4]
        old = root.manage("create_user", user=name, roles=["r"])["password"]
        root.manage("grant", role="r", permissions=[permission("add:1")])
        confirmed, stop = [], time.monotonic() + 5

        def hammer():
            nonlocal tries
            c = server.log_in(name, old)
            after = 0
            while after < 5 and time.monotonic() < stop:
                started = time.monotonic()
                after += bool(confirmed)
                tries += 1
                ok = c.send(json.dumps({"database": "shop", "query": server.write}))[0] == 200
                if ok and confirmed and started > confirmed[0]:
                    late.append((how, started - confirmed[0]))
            c.close()

        threads = [threading.Thread(target=hammer) for _ in range(6)]
        for t in threads:
            t.start()
        time.sleep(0.02)
        fields = {"remove_user": {"user": name}, "replace_password": {"user": name}, "take_role": {"user": name, "role": "r"}, "revoke": {"role": "r", "permissions": [permission("add:1")]}}[how]
        root.manage(how, **fields)
        confirmed.append(time.monotonic())
        for t in threads:
            t.join()
    expect(not late, f"{len(late)} requests got in after it was confirmed: {late[:3]}")
    print(f"      {tries} requests beside 24 changes")


def to_manage(name, password, body, path="/manage"):
    return f"POST {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: {basic(name, password)}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body


def raw(server, name, password, body, path="/manage", more=b""):
    """A connection with one request on it that has been sent whole, and anything after it."""
    s = socket.create_connection(server.address, 30)
    s.sendall(to_manage(name, password, body, path) + more)
    return s


def waiting_with_an_old_password(server):
    """The same, for a request that was waiting for its turn when the password was replaced."""
    root = server.client()
    before = everything(root)
    for what, field in (("create_user", "user"), ("create_database", "database")):
        old = root.manage("create_user", user="boss", kind="admin")["password"]
        saving = Saving(server, "replace_password", user="boss")
        with raw(server, "boss", old, json.dumps({"action": what, field: "sneaked_in"}).encode()) as s:
            time.sleep(0.3)
            saving.finish()
            got = s.recv(65536)
        expect(b" 401 " in got.split(b"\r\n")[0] and b"bad_login" in got, f"{what} got {got}")
        root.manage("remove_user", user="boss")
        expect(everything(root) == before, f"{what} happened")


def lists_with_an_old_password(server):
    """The same, for a list. It only waits for a turn while the server isn't sure what's on its disk."""
    root = server.client()
    # So that it's always the change that has the turn.
    keep_upkeep_busy(root)
    for how in ("replace_password", "remove_user"):
        for what in ("list_users", "list_roles", "list_databases"):
            old = root.manage("create_user", user="boss", kind="admin")["password"]
            root.ask("disk wN")
            expect(tried(root, "create_role", role="unsure") == "not_saved", "it was sure")
            saving = Saving(server, how, user="boss")
            with raw(server, "boss", old, json.dumps({"action": what}).encode()) as s:
                time.sleep(0.3)
                saving.finish()
                got = s.recv(65536)
            expect(b" 401 " in got.split(b"\r\n")[0] and b"bad_login" in got, f"after {how}, {what} got {got}")
            if how == "replace_password":
                root.manage("remove_user", user="boss")


def in_pieces(server):
    """A request can come in chunks of any size, as the README says."""
    root = server.client()
    login = basic(server.names[0], server.passwords[server.names[0]])
    for n, size in enumerate((1, 7, 1000)):
        body = json.dumps({"action": "create_role", "role": f"r{n}"}).encode()
        chunks = b"".join(b"%x\r\n%s\r\n" % (len(body[i: i + size]), body[i: i + size]) for i in range(0, len(body), size)) + b"0\r\n\r\n"
        with socket.create_connection(server.address, 30) as s:
            s.sendall(f"POST /manage HTTP/1.1\r\nHost: localhost\r\nAuthorization: {login}\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n".encode() + chunks)
            got = s.recv(65536)
        expect(got.startswith(b"HTTP/1.1 200 ") and got.endswith(b'{"complete":true}'), f"chunks of {size} got {got}")
        expect(f"r{n}" in [r["name"] for r in root.manage("list_roles")["roles"]], f"chunks of {size} made nothing")


def a_clean_end(server):
    """A client that goes on sending after its last request still gets the answer, and then an ordinary end."""
    login = basic("root", server.passwords["root"])
    for go in range(3):
        saving = Saving(server, "create_role", role=f"slow{go}")
        body = json.dumps({"action": "create_role", "role": f"last{go}"}).encode()
        with socket.create_connection(server.address, 30) as s:
            s.sendall(f"POST /manage HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nAuthorization: {login}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            saving.finish()
            got = s.recv(65536)
            # The server has nothing more to say now, and hasn't read this.
            try:
                for _ in range(20):
                    s.sendall(b"x" * 1000)
                    time.sleep(0.005)
                s.shutdown(socket.SHUT_WR)
                rest = s.recv(65536)
            except OSError as e:
                raise Wrong(f"the connection was cut: {e}") from None
        expect(got.endswith(b'{"complete":true}') and not rest, f"it got {got} and {rest}")


def someone_else_with_the_same_login(server):
    """A manager's request never goes on as someone new who was given the same name and password."""
    root = server.client()
    good = "a password that is long enough"
    root.manage("create_user", user="same", kind="manager", password=good)
    body = b'{"action":"create_role","role":"sneaked_in"}'
    with socket.create_connection(server.address, 10) as s:
        s.sendall(f"POST /manage HTTP/1.1\r\nHost: localhost\r\nAuthorization: {basic('same', good)}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body[:5])
        time.sleep(0.2)
        root.manage("remove_user", user="same")
        root.manage("create_user", user="same", kind="admin", password=good)
        s.sendall(body[5:])
        got = s.recv(65536)
    expect(b" 401 " in got.split(b"\r\n")[0], f"it got {got}")
    expect(root.manage("list_roles") == {"roles": []}, "it made a role")


def slow_body_with_an_old_password(server):
    """A request that was let in with a password can't change anything once that password has been replaced."""
    root, old = server.client(), "the-same-password-as-before"

    def there_and_back(user):
        root.manage("replace_password", user=user)
        root.manage("replace_password", user=user, password=old)

    for how in ("replace_password", "remove_user", "there_and_back"):
        root.manage("create_user", user="mgr", kind="manager", password=old)
        body = json.dumps({"action": "create_user", "user": f"sneaked_in_{how}"}).encode()
        with socket.create_connection(server.address, 10) as s:
            s.sendall(f"POST /manage HTTP/1.1\r\nHost: localhost\r\nAuthorization: {basic('mgr', old)}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body[:5])
            time.sleep(0.1)
            there_and_back("mgr") if how == "there_and_back" else root.manage(how, user="mgr")
            s.sendall(body[5:])
            got = s.recv(65536)
        expect(b" 401 " in got.split(b"\r\n")[0] and b"bad_login" in got, f"after {how} it got {got}")
        expect(tried(root, "remove_user", user=f"sneaked_in_{how}") == "unknown_user", "it made a user")
        tried(root, "remove_user", user="mgr")


def begun(server, path, name, password, body):
    """A request whose head and first few bytes have gone out, so that the server has let the login in and waits for the rest."""
    s = socket.create_connection(server.address, 10)
    s.sendall(f"POST {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: {basic(name, password)}\r\nContent-Type: application/json\r\n"
              f"Expect: 100-continue\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body[:5])
    # The server only says this once the login has worked.
    got = b""
    while not got.endswith(b"\r\n\r\n"):
        piece = s.recv(1)
        expect(piece, f"it closed after {got}")
        got += piece
    expect(got.startswith(b"HTTP/1.1 100 "), f"it wasn't let in: {got}")
    return s


def one_answer(s):
    """The status, the headers without their date, and the body of the next answer."""
    got = b""
    while b"\r\n\r\n" not in got or len(got.partition(b"\r\n\r\n")[2]) < int(re.search(rb"Content-Length: (\d+)", got)[1]):
        piece = s.recv(65536)
        expect(piece, f"it closed after {got}")
        got += piece
    head, _, body = got.partition(b"\r\n\r\n")
    return int(got.split()[1]), re.sub(rb"\r\nDate: [^\r]*", b"", head), body


def slow_query_with_an_old_password(server):
    """The same, for a request to run a query. Its body also has 30 seconds to arrive. The refusal is the one that any wrong password
    gets, whatever the request names, or an old password could still find out which databases there are."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("grant", role="r", permissions=[permission("add:1"), permission("structure:1")])
    before = root.value("total") if server.is_stand_in else None

    def make(password=None):
        root.manage("create_user", user="app", roles=["r"], password=password)

    def replaced():
        root.manage("replace_password", user="app")

    def removed():
        root.manage("remove_user", user="app")

    def someone_else():
        # The same name and the same password, and still not the same user.
        removed()
        make("the-same-password-as-before")

    def there_and_back():
        replaced()
        root.manage("replace_password", user="app", password="the-same-password-as-before")

    problems = []
    for how in (replaced, removed, someone_else, there_and_back):
        for path in ("/query", "/structure"):
            for database in ("shop", "missing"):
                for more in ({}, {"write_id": v7()}):
                    make("the-same-password-as-before")
                    body = json.dumps({"database": database, "query": server.write, **more}).encode()
                    with begun(server, path, "app", "the-same-password-as-before", body) as s, begun(server, path, "app", "the-same-password-as-before", body) as late:
                        how()
                        s.sendall(body[5:])
                        status, head, said = one_answer(s)
                        # On a connection of its own, and wrong from the start.
                        late.sendall(body[5:])
                        with raw(server, "app", "x" * 20, body, path) as wrong:
                            want = one_answer(wrong)
                    if status != 401 or json.loads(said)["error"]["code"] != "bad_login" or said != want[2]:
                        problems.append(f"{path} in {database} after {how.__name__} got {status} {said.decode()}")
                    tried(root, "remove_user", user="app")
    expect(not problems, "\n".join(problems))
    # Sending the password that's there already isn't a new one. An app that didn't hear back does that, and its requests go on.
    make("the-same-password-as-before")
    body = json.dumps({"database": "shop", "query": server.write}).encode()
    with begun(server, "/query", "app", "the-same-password-as-before", body) as s:
        root.manage("replace_password", user="app", password="the-same-password-as-before")
        s.sendall(body[5:])
        got = one_answer(s)
        expect(got[0] == 200, f"with the same password again, got {got}")
    # A role that's taken away meanwhile doesn't count any more either.
    with begun(server, "/query", "app", "the-same-password-as-before", body) as s:
        root.manage("take_role", user="app", role="r")
        s.sendall(body[5:])
        got = one_answer(s)
        expect(got[0] == 404 and b"unknown_database" in got[2], f"with no role left, got {got}")
    if server.is_stand_in:
        expect(int(root.value("total")) == int(before) + 1, f"the total went from {before} to {root.value('total')}, for one write that was allowed")


def query_waits_with_an_old_password(server):
    """The same, for a query that waits for memory or for its turn when the password is replaced. One that's running by then goes on.
    If the client has left as well, the log says that, and nothing is saved."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("grant", role="r", permissions=[permission("add:1"), permission("read:1")])
    for how, code, leaves in (("replace_password", "bad_login", False), ("remove_user", "bad_login", False), (None, None, False), ("replace_password", "client_left", True), (None, "client_left", True)):
        old = root.manage("create_user", user="app", roles=["r"])["password"]
        got = []
        holder = threading.Thread(target=lambda: got.append(server.log_in("app", old).value("read 1500 " + "x" * 5_000)))
        holder.start()
        until = time.monotonic() + 10
        while server.held()["running"] == 0:
            expect(time.monotonic() < until, "the holder never began")
            time.sleep(0.01)
        bodies = server.held()["bodies"]
        with raw(server, "app", old, json.dumps({"database": "shop", "query": "add 1 " + "x" * 10_000}).encode(), "/query") as s:
            while server.held()["bodies"] <= bodies + 27_000:
                expect(time.monotonic() < until, "the one that waits never came")
                time.sleep(0.01)
            time.sleep(0.2)
            if how:
                root.manage(how, user="app")
            before = [server.log().count(f" code={c} ") for c in ("client_left", "bad_login")]
            if leaves:
                s.close()
            expect(holder.is_alive() and not got, "it was over too soon to say anything")
            status, _, said = (None, None, None) if leaves else one_answer(s)
        holder.join()
        expect(got and got[0].startswith("query "), f"the one that was running already got {got}")
        if leaves:
            until = time.monotonic() + 10
            while (after := [server.log().count(f" code={c} ") for c in ("client_left", "bad_login")]) == before:
                expect(time.monotonic() < until, "the log never said what became of the one that left")
                time.sleep(0.01)
            expect(after == [before[0] + 1, before[1]], f"after {how} and leaving, the log went from {before} to {after} for client_left and bad_login")
        elif code:
            expect(status == 401 and json.loads(said)["error"]["code"] == code, f"after {how} the one that waited got {status} {said}")
        else:
            expect(status == 200, f"with nothing replaced, the one that waited got {status} {said}")
        tried(root, "remove_user", user="app")
    expect(root.value("total") == "1", f"{root.value('total')} writes happened, and only one was allowed")


# --- Sending it again -------------------------------------------------------------------------------------


def sent_again(server):
    """What each change says when it's sent a second time, as the README has it, and that nothing more happens."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("grant", role="r", permissions=[permission("add:1"), permission("read:1")])
    root.manage("create_user", user="m", kind="manager")
    root.manage("allow_handing_out", user="m", role="r")
    root.manage("create_user", user="u", roles=["r"])
    good = "a password that is long enough"
    p = [permission("read:1.1")]
    for action, fields, first, second in [
        ("create_user", {"user": "a", "password": good}, {}, "name_taken"), ("create_role", {"role": "s"}, {}, "name_taken"), ("create_database", {"database": "d"}, {}, "name_taken"),
        ("replace_password", {"user": "a", "password": good + "!"}, {}, {}), ("give_role", {"user": "a", "role": "s"}, {}, {}), ("take_role", {"user": "a", "role": "s"}, {}, {}),
        ("allow_handing_out", {"user": "m", "role": "s"}, {}, {}), ("grant", {"role": "s", "permissions": p}, {}, {}), ("revoke", {"role": "s", "permissions": p}, {"still_allowed_by": []}, {"still_allowed_by": []}),
        ("stop_handing_out", {"user": "m", "role": "s"}, {"taken_from": []}, {"taken_from": []}), ("remove_user", {"user": "a"}, {"removed": ["a"]}, "unknown_user"),
        ("remove_role", {"role": "s"}, {}, "unknown_role"), ("remove_database", {"database": "d"}, {}, "unknown_database"),
    ]:
        expect(tried(root, action, **fields) == first, f"{action} didn't answer {first}")
        after = everything(root)
        got = tried(root, action, **fields)
        expect(got == second, f"{action} again got {got}, not {second}")
        expect(everything(root) == after, f"{action} again changed something")
    # A made-up password is only ever in one answer, and the second try says what to do.
    one = root.manage("create_user", user="b")["password"]
    try:
        root.manage("create_user", user="b")
        raise Wrong("the same user was made twice")
    except Refused as e:
        expect(e.code == "name_taken" and "replace it" in str(e), f"got {e}")
    expect(works(server, "b", one), "the only password that was given out doesn't work")
    two, three = (root.manage("replace_password", user="b")["password"] for _ in range(2))
    expect(len({one, two, three}) == 3 and [works(server, "b", x) for x in (one, two, three)] == [False, False, True], "the last password isn't the one that works")
    # It goes by the name, and undoes what someone else did since. That's why the README says to look first.
    root.manage("create_user", user="c", roles=["r"])
    root.manage("remove_user", user="c")
    root.manage("create_user", user="c")
    expect(root.manage("remove_user", user="c") == {"removed": ["c"]}, "removing c again didn't remove the new one")
    for action in ("give_role", "take_role", "give_role"):
        root.manage(action, user="b", role="r")
    expect([u["roles"] for u in root.manage("list_users")["users"] if u["name"] == "b"] == [["r"]], "giving the role again didn't give it back")


def cut_off(server, name, old, then, **fields):
    """Sends `replace_password` for whoever sends it, and cuts the connection while that's being saved. `then` is how the save goes on."""
    helper = server.client("helper")
    helper.ask("disk h")
    s = raw(server, name, old, json.dumps({"action": "replace_password", "user": name, **fields}).encode())
    until = time.monotonic() + 20
    while helper.value("letters"):
        expect(time.monotonic() < until, "it never got to saving")
        time.sleep(0.002)
    # A reset, so nothing that the server sends can arrive any more.
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    s.close()
    expect(works(server, name, old) and not ("password" in fields and works(server, name, fields["password"])), "the change showed before it was saved")
    then(helper)
    # This one can only have its turn once that one has ended, however it went.
    got = tried(helper, "create_role", role="the next change")
    expect(got in ({}, "name_taken", "not_saved"), f"the next change got {got}")


def own_password_and_no_answer(server):
    """What the README says an admin should do when no answer comes to replacing its own password. The connection is really cut, and
    the save goes every way it can."""
    root, good = server.client(), "a password that is long enough"
    for user in ("me", "helper"):
        server.passwords[user] = root.manage("create_user", user=user, kind="admin")["password"]
    keep_upkeep_busy(root)
    old, n = server.passwords["me"], 0

    def again():
        """Sends the change again with the old password."""
        return tried(server.log_in("me", old), "replace_password", user="me", password=new)

    def which():
        return "new" if works(server, "me", new) else "", "old" if works(server, "me", old) else ""

    disk = lambda letters: lambda helper: helper.ask(f"disk {letters}")
    for how in ("y", "n", "f", "o", "w", "wN", "wN crash", "wN crash late"):
        n += 1
        new = f"{good} {n}"
        cut_off(server, "me", old, disk(how.split()[0]), password=new)
        if how == "y":
            until = time.monotonic() + 10
            while not re.search(r"status=200 code=saved_but_client_left .*action=replace_password", server.log()):
                expect(time.monotonic() < until, "the log doesn't say that the change was saved after its client had left")
                time.sleep(0.01)
            # It was saved, so there's nothing to send again.
            expect(which() == ("new", "") and again() == "bad_login", f"after a save that worked, it's {which()}")
        elif how in ("n", "f", "o", "w"):
            # It wasn't, or the old one was put back. Then sending it again works.
            expect(which() == ("", "old"), f"after {how}, it's {which()}")
            expect(again() == {} and which() == ("new", ""), f"after {how}, sending it again left {which()}")
        else:
            # Nobody knows, and the server says so for as long as its disk fails.
            expect(which() == ("", "old") and again() == "not_saved", f"after {how}, it's {which()}")
            if how == "wN":
                server.client("helper").ask("disk y")
                expect(which() == ("", "old") and again() == {}, "once the disk worked, it couldn't be sent again")
            else:
                # The new one was on the disk after all, so a restart brings it. Someone may have tried it just before.
                server.crash()
                if how == "wN crash late":
                    expect(again() == "bad_login", "the old one still works")
                keep_upkeep_busy(server.client())
            expect(which() == ("new", ""), f"after {how}, it's {which()} in the end")
        old = new
    # Sending it again while the first is still being saved: that one waits, and then the old password is no good any more.
    new, got = good + " while it's being saved", []
    second = threading.Thread(target=lambda: got.append(again()))

    def meanwhile(helper):
        second.start()
        time.sleep(0.2)
        helper.ask("disk y")

    cut_off(server, "me", old, meanwhile, password=new)
    second.join()
    expect(got == ["bad_login"] and which() == ("new", ""), f"sending it again too soon got {got}, and it's {which()}")
    # The same three steps, as the README has them, get there in the end while all of that is going on.
    old, new = new, good + " by the steps"
    cut_off(server, "me", old, disk("wN"), password=new)
    for go in range(20):
        if works(server, "me", new) or again() == {}:
            break
        expect(go < 19, "the README's steps never end")
        if go == 1:
            server.client("helper").ask("disk y")
        time.sleep(0.05)
    expect(which() == ("new", ""), f"after the README's steps it's {which()}")
    # Without a password of its own choosing, there's no way back in without another admin.
    old = new
    cut_off(server, "me", old, disk("y"))
    expect(which() == ("", ""), f"after a made-up password got lost, it's {which()}")
    expect(works(server, "me", server.client("helper").manage("replace_password", user="me")["password"]), "another admin couldn't help")


def given_up(server):
    """A client gives up on a new password while the server is busy, and asks for another. The one it gets has to be
    the one that works. The first must not come after it."""
    root = server.client()
    root.manage("create_user", user="u")
    for go in range(6):
        busy = Saving(server, "create_role", role=f"slow{go}")
        body = b'{"action":"replace_password","user":"u"}'
        # Some have sent more by then: a little, or more than fits anywhere.
        s = raw(server, "root", server.passwords["root"], body, more=b"GET /health HTTP/1.1\r\n" * [0, 1, 9000][go % 3])
        time.sleep(0.1)
        s.close()
        mine = []
        second = threading.Thread(target=lambda: mine.append(server.client().manage("replace_password", user="u")["password"]))
        second.start()
        time.sleep(0.1)
        busy.finish()
        second.join()
        until = time.monotonic() + 10
        while server.log().count("action=replace_password") < 2 * (go + 1):
            expect(time.monotonic() < until, "one of the two was never answered")
            time.sleep(0.01)
        expect(works(server, "u", mine[0]), "the password that was given out stopped working")
    # One that only closes its own side gets nothing either, as with a query.
    with raw(server, "root", server.passwords["root"], b'{"action":"create_role","role":"half"}') as s:
        s.shutdown(socket.SHUT_WR)
        got = s.recv(65536)
    made = "half" in [r["name"] for r in root.manage("list_roles")["roles"]]
    expect((b'"complete":true' in got) if made else not got, f"with its side closed it got {got}, and the role {'was' if made else 'was not'} made")
    until = time.monotonic() + 10
    while (left := server.log().count("status=- code=client_left")) != 7 - made:
        expect(time.monotonic() < until, f"the server noticed {left} times that the client had left, and not {7 - made}")
        time.sleep(0.01)


def sent_with_it(server):
    """Up to 64 KB after a request to `/manage` are kept for later. A client that sends more than fits counts as gone, as the README
    says."""
    root = server.client()
    for more in (0, 65_535, 65_536, 70_000):
        # The bytes all have time to arrive while it waits for its turn.
        busy = Saving(server, "create_role", role=f"slow {more}")
        with raw(server, "root", server.passwords["root"], json.dumps({"action": "create_role", "role": f"with {more}"}).encode(), more=b"x" * more) as s:
            time.sleep(0.3)
            busy.finish()
            try:
                got = s.recv(65536)
            except ConnectionResetError:
                got = b""
        made = f"with {more}" in [r["name"] for r in root.manage("list_roles")["roles"]]
        expect((b'{"complete":true}' in got, made) == ((True, True) if more < 65_536 else (False, False)), f"with {more} bytes after it, it got {got}, and the role {'was' if made else 'was not'} made")


def other_limits(server):
    """Managing shares the limit on how many requests run at once."""
    root = server.client()
    busy = threading.Thread(target=lambda: server.client().value("add_after 900 7"))
    busy.start()
    until = time.monotonic() + 10
    while server.held()["running"] == 0:
        expect(time.monotonic() < until, "the query never began")
    got = tried(root, "create_role", role="r")
    expect(got == "too_busy" and busy.is_alive(), f"it got {got}")
    busy.join()
    expect(root.manage("list_roles") == {"roles": []}, "it happened anyway")


def tried_query(server):
    """How a query that runs for a minute ended."""
    try:
        return server.client(timeout=90).ask("wait 60000")
    except (Refused, Incomplete, OSError, http.client.HTTPException) as e:
        return repr(e)


def stopping(server):
    """A change that's still waiting when the server is told to stop now does nothing, and says so. The one that's being
    saved is finished."""
    root = server.client()
    root.ask("disk s")
    got = {}

    def change(role):
        with raw(server, "root", server.passwords["root"], json.dumps({"action": "create_role", "role": role}).encode()) as s:
            got[role] = s.recv(65536)

    first = threading.Thread(target=change, args=("first",))
    first.start()
    while root.value("letters"):
        time.sleep(0.002)
    second = threading.Thread(target=change, args=("second",))
    second.start()
    # This one ends when the server cuts requests short, which it does when it's told a second time.
    query = threading.Thread(target=lambda: got.update(query=tried_query(server)))
    query.start()
    time.sleep(0.2)
    server.process.send_signal(signal.SIGTERM)
    until = time.monotonic() + 20
    while "\nStopping\n" not in server.log():
        expect(time.monotonic() < until, "it never began to stop")
        time.sleep(0.01)
    server.process.send_signal(signal.SIGTERM)
    query.join()
    expect(list(got) == ["query"], f"the first was saved too soon to say anything: {got}")
    (server.folder / "users.go").touch()
    server.stopped = True
    expect(server.process.wait(20) == 0, "it didn't stop well")
    for t in (first, second):
        t.join()
    server.start()
    server.stopped = False
    expect(server.client().manage("list_roles")["roles"] == [{"name": "first", "permissions": []}], "the wrong roles are there")
    expect(b'"stopping"' in got["second"] or not got["second"], f"the one that waited got {got['second']}")


def stopping_slowly(server):
    """When the server is told to stop once, it takes no more requests, and finishes what it has. That includes a change that's still
    waiting for its turn."""
    root = server.client()
    root.ask("disk s")
    got = {}

    def change(role):
        with raw(server, "root", server.passwords["root"], json.dumps({"action": "create_role", "role": role}).encode()) as s:
            got[role] = s.recv(65536)

    first, second = (threading.Thread(target=change, args=(role,)) for role in ("first", "second"))
    first.start()
    until = time.monotonic() + 20
    while root.value("letters"):
        expect(time.monotonic() < until, "it never got to saving")
        time.sleep(0.002)
    second.start()
    # Until it's really running, and not still on its way.
    while (held := server.held())["running"] != 2:
        expect(time.monotonic() < until, f"the second never ran: {held}")
        time.sleep(0.01)
    server.process.send_signal(signal.SIGTERM)
    while "\nStopping\n" not in server.log():
        expect(time.monotonic() < until, "it never began to stop")
        time.sleep(0.01)
    time.sleep(0.2)
    expect(not got, f"one was answered too soon: {got}")
    (server.folder / "users.go").touch()
    server.stopped = True
    expect(server.process.wait(20) == 0, "it didn't stop well")
    for t in (first, second):
        t.join()
    expect(all(b'{"complete":true}' in got[role] for role in ("first", "second")), f"they got {got}")
    server.start()
    server.stopped = False
    expect([r["name"] for r in server.client().manage("list_roles")["roles"]] == ["first", "second"], "the wrong roles are there")


def waiting_ends(server):
    """A change that can't get its turn is told so, and does nothing."""
    root = server.client()
    server.passwords["ann"] = root.manage("create_user", user="ann")["password"]
    server.passwords["mgr"] = root.manage("create_user", user="mgr", kind="manager")["password"]
    slow = Saving(server, "create_role", role="slow")
    try:
        server.client().manage("create_role", role="quick")
        raise Wrong("it didn't have to wait")
    except Refused as e:
        expect((e.status, e.code, e.maybe_done) == (503, "management_busy", False), str(e))
    # Someone who may not do this doesn't wait, and so can't make others wait either.
    for name in ("ann", "mgr"):
        for action, fields in (("create_role", {"role": "quick"}), ("create_database", {"database": "quick"}), ("create_user", {"user": "quick", "kind": "manager"})):
            got = tried(server.client(name), action, **fields)
            expect(got == "not_allowed", f"{name} got {got} for {action}")
    for action, fields in (("create_user", {"user": "quick"}), ("remove_user", {"user": "mgr"}), ("replace_password", {"user": "ann"}), ("give_role", {"user": "ann", "role": "slow"}), ("take_role", {"user": "ann", "role": "slow"})):
        got = tried(server.client("ann"), action, **fields)
        expect(got == "not_allowed", f"ann got {got} for {action}")
    # Looking doesn't wait, or this would never come back.
    try:
        everything(root)
    except Refused as e:
        raise Wrong(f"looking had to wait for a change: {e}") from None
    slow.finish()
    expect([r["name"] for r in root.manage("list_roles")["roles"]] == ["slow"], "it still happened")


# --- Databases --------------------------------------------------------------------------------------------


def databases_come_and_go(server):
    """A new database with an old name has nothing from the old one, and lets nobody in who had a place there."""
    root = server.client()
    root.manage("create_role", role="r")
    root.manage("grant", role="r", permissions=[permission(x) for x in ("add:1", "structure:1", "export:1", "read:1.1", "read:2")])
    server.passwords["ann"] = root.manage("create_user", user="ann", roles=["r"])["password"]
    ann = server.client("ann")
    expect(sees(ann, "shop") and sees(root, "shop"), "nobody could use it from the start")
    root.manage("remove_database", database="shop")
    expect(not sees(ann, "shop") and not sees(root, "shop"), "a removed database still works")
    expect(root.manage("list_databases") == {"databases": ["vault"]}, "it's still on the list")
    root.manage("create_database", database="shop")
    expect(sees(root, "shop") and not sees(ann, "shop"), "ann can use the new one, or root can't")
    seen = root.manage("list_roles")["roles"][0]["permissions"]
    expect(seen == [permission("read:2")], f"the role shows {seen}")
    got = tried(root, "grant", role="r", permissions=[permission("read:1.1")])
    expect(got == "unknown_table", f"the new one has a table from the old one: {got}")
    # However many come and go, even just before a crash, no number comes back.
    used = {1, 2}

    def is_new(name):
        if server.is_stand_in:
            number = number_in(server)[1][name]
            expect(number not in used, f"the number {number} was used before")
            used.add(number)

    for go in range(12):
        name = f"again{go % 2}"
        root.manage("create_database", database=name)
        is_new(name)
        root.manage("grant", role="r", permissions=[{"allow": "read", "database": name, "all_tables": True}])
        expect(sees(ann, name), f"ann can't use {name}")
        root.manage("remove_database", database=name)
        if go % 3 == 2:
            server.crash()
            root, ann = server.client(), server.client("ann")
        root.manage("create_database", database=name)
        is_new(name)
        expect(not sees(ann, name) and not sees(ann, "shop") and sees(ann, "vault"), f"ann can use the new {name} or shop, or can't use vault")
        root.manage("remove_database", database=name)


def removed_while_in_use(server):
    """Removing a database doesn't wait for the request that's using it. That one ends as if it came first."""
    root = server.client()
    root.ask("add 5")
    got = []
    busy = threading.Thread(target=lambda: got.append(server.client().value("add_after 900 7")))
    busy.start()
    time.sleep(0.2)
    started = time.monotonic()
    root.manage("remove_database", database="shop")
    expect(time.monotonic() - started < 0.4 and busy.is_alive(), "removing waited for the request that's using it")
    expect(not sees(root, "shop"), "a new request can still use it")
    root.manage("create_database", database="shop")
    expect(root.value("total") == "0", "the new one has something from the old one")
    busy.join()
    expect(got == ["12"], f"the request that was running got {got}")
    expect(root.value("total") == "0", "the request that was running changed the new one")


def files_come_first(server):
    """The files of a new database are made before it has its turn, so nobody else waits for them. Only an admin can cause it, and
    everything is checked again afterwards."""
    root = server.client()
    good = "a password that is long enough"
    for user, kind in (("m", "manager"), ("o", "ordinary"), ("boss", "admin")):
        root.manage("create_user", user=user, kind=kind, password=good)
    server.passwords.update(m=good, o=good, boss=good)
    before = everything(root)
    # None of these gets as far as making files.
    for who, name, code in (("m", "new", "not_allowed"), ("o", "new", "not_allowed"), ("m", "shop", "not_allowed"), ("root", "shop", "name_taken"), ("root", "", "name_empty"), ("root", "n" * 129, "name_too_long")):
        got = tried(server.client(who), "create_database", database=name)
        expect(got == code, f"{who} making {name!r} got {got}")
    expect(tried(server.log_in("root", good), "create_database", database="new") == "bad_login", "a wrong password worked")
    expect(root.value("files") == "0", "files were made for someone who couldn't have a database")
    # Failing means that nothing was made, whatever the layer says.
    root.ask("files fail")
    try:
        raise Wrong(f"it worked with no files: {root.manage('create_database', database='new')}")
    except Refused as e:
        expect((e.status, e.code, e.maybe_done) == (503, "not_saved", False), f"with no files it got {e.status} {e.error}")
    expect(everything(root) == before, "something changed")

    root.ask("files work")
    asked = root.value("files")
    # While nobody knows what's saved, nobody hears anything about a name, and no files are made.
    keep_upkeep_busy(root)
    root.ask("disk wN")
    expect(tried(root, "remove_user", user="o") == "not_saved", "it was sure")
    for name in ("shop", "", "new"):
        try:
            raise Wrong(f"making {name!r} got {root.manage('create_database', database=name)}")
        except Refused as e:
            expect((e.status, e.code, e.maybe_done) == (503, "not_saved", False), f"making {name!r} got {e.status} {e.error}")
    expect(root.value("files") == asked, "files were made while nobody knew what's saved")
    root.ask("disk y")
    expect(everything(root) == before, "something changed")
    # Someone who leaves while their files are being made gets nothing, whatever becomes of the files.
    root.ask("files hold")
    with raw(server, "root", server.passwords["root"], b'{"action":"create_database","database":"left"}') as s:
        until = time.monotonic() + 20
        while root.value("files") == asked:
            expect(time.monotonic() < until, "no files were made")
            time.sleep(0.002)
        s.shutdown(socket.SHUT_WR)
        root.ask("files fail")
        left = s.recv(65536)
    expect(not left, f"someone who had left got {left}")
    expect(everything(root) == before, "something changed")

    got, making = [], []

    def make(name, who):
        """Asks for a database, and comes back once its files are being made."""
        n = int(root.value("files hold"))
        c = server.client(who, timeout=60)
        making.append(threading.Thread(target=lambda: got.append((name, who, tried(c, "create_database", database=name)))))
        making[-1].start()
        until = time.monotonic() + 20
        while int(root.value("files")) == n:
            expect(time.monotonic() < until and making[-1].is_alive(), f"no files were made for {name}")
            time.sleep(0.002)

    make("one", "root")
    make("one", "root")
    make("two", "boss")
    # Every other change goes ahead meanwhile.
    root.manage("create_role", role="r")
    root.manage("remove_database", database="vault")
    root.manage("replace_password", user="boss")
    expect(not got, f"they didn't wait for their files: {got}")
    root.ask("files work")
    for t in making:
        t.join()
    expect(sorted(got, key=str) == [("one", "root", "name_taken"), ("one", "root", {}), ("two", "boss", "bad_login")], f"they got {got}")
    expect(root.manage("list_databases")["databases"] == ["shop", "one"], "the wrong databases are there")


def files_behind_another_change(server):
    """If making the files has to wait for another change, that ends in time too. That change can be waiting for a disk that hangs."""
    root = server.client()
    before = everything(root)
    root.ask("files busy")
    began = time.monotonic()
    try:
        raise Wrong(f"it worked: {root.manage('create_database', database='new')}")
    except Refused as e:
        expect((e.status, e.code, e.maybe_done) == (503, "management_busy", False), f"it got {e.status} {e.error}")
    # It waits for a while first, because most changes are quick.
    expect(0.4 < time.monotonic() - began < 15, f"it took {time.monotonic() - began:.1f} s")
    expect(everything(root) == before, "something changed")
    root.ask("files work")
    root.manage("create_database", database="new")


def files_for_nobody(server):
    """Someone who has left by the time there's a place to run in has no files made. There's only one place here."""
    root = server.client()
    query = threading.Thread(target=lambda: server.client().value("wait 500"))
    query.start()
    until = time.monotonic() + 20
    while server.held()["running"] == 0:
        expect(time.monotonic() < until, "the query never began")
    with raw(server, "root", server.passwords["root"], b'{"action":"create_database","database":"left"}') as s:
        s.shutdown(socket.SHUT_WR)
        got = s.recv(65536)
    query.join()
    expect(not got, f"someone who had left got {got}")
    expect(root.value("files") == "0", "files were made for someone who had left")


def between_looking_and_running(server):
    """A database is removed after the server looked at a login's permissions and before the request runs. Another
    already has its name. Nothing may happen in that one."""
    root = server.client()
    holder = threading.Thread(target=lambda: server.client().value("read 1500 " + "x" * 5_000))
    holder.start()
    until = time.monotonic() + 10
    while server.held()["reading"] == 0:
        expect(time.monotonic() < until, "the holder never began")
        time.sleep(0.01)
    before, got = server.held()["bodies"], []

    def add():
        try:
            got.append(server.client().value("add 1 " + "x" * 10_000))
        except Refused as e:
            got.append(e.code)

    waits = threading.Thread(target=add)
    waits.start()
    while server.held()["bodies"] <= before + 27_000:
        expect(time.monotonic() < until, "the one that waits never came")
        time.sleep(0.01)
    time.sleep(0.2)
    root.manage("remove_database", database="shop")
    root.manage("create_database", database="shop")
    expect(holder.is_alive() and not got, "it was over too soon to say anything")
    waits.join()
    holder.join()
    expect(got == ["missing_permission"], f"it got {got}")
    expect(root.value("total") == "0", "it changed the new database")


def tables_by_name(server):
    """Permissions go by the table that has the name now. One that's dropped takes its permissions with it."""
    root = server.client()
    root.manage("create_role", role="r")
    for sent, code in [({"allow": "read", "database": "shop", "table": "Missing"}, "unknown_table"), ({"allow": "read", "database": "shop", "table": "order"}, "unknown_table"),
                       ({"allow": "read", "database": "missing", "table": "Order"}, "unknown_database"), ({"allow": "export", "database": "Shop"}, "unknown_database"), ({"allow": "structure", "database": ""}, "unknown_database")]:
        for action in ("grant", "revoke"):
            got = tried(root, action, role="r", permissions=[permission("read:1"), sent])
            expect(got == code, f"{action} {sent} got {got}")
    expect(root.manage("list_roles")["roles"][0]["permissions"] == [], "part of a refused grant happened")
    all_of_them = [permission(x) for x in ("read:1.1", "add:1.9", "delete:1", "structure:2", "export:1", "export:*", "change:2.2")]
    root.manage("grant", role="r", permissions=all_of_them)
    order = lambda ps: sorted(json.dumps(p, sort_keys=True) for p in ps)
    expect(order(root.manage("list_roles")["roles"][0]["permissions"]) == order(all_of_them), "the list isn't what was granted")
    root.ask(server.drop_old)
    root.ask(server.make_old)
    expect(order(root.manage("list_roles")["roles"][0]["permissions"]) == order(p for p in all_of_them if p.get("table") != "Old"), "a dropped table is still on the list")
    # What still allows something is worked out after all of them have gone.
    root.manage("create_role", role="s")
    root.manage("grant", role="s", permissions=[permission(x) for x in ("read:1.1", "change:1.1", "delete:1")])
    left = root.manage("revoke", role="s", permissions=[permission("read:1.1"), permission("change:1.1")])
    expect(left == {"still_allowed_by": [permission("delete:1")]}, f"still allowed by {left}")
    # One that still allows two of them is only there once.
    root.manage("grant", role="s", permissions=[permission(x) for x in ("add:1.1", "add:1.9", "add:1")])
    left = root.manage("revoke", role="s", permissions=[permission("add:1.1"), permission("add:1.9")])
    expect(left == {"still_allowed_by": [permission("add:1")]}, f"still allowed by {left}")
    if not server.is_stand_in:
        return
    # When tables can't be read, a list without them would look right and be wrong.
    before = root.manage("list_roles")
    root.ask("shut yes")
    for what, more in [("list_roles", {}), ("grant", {"role": "s", "permissions": [permission("read:1.1")]}), ("revoke", {"role": "r", "permissions": [permission("read:1.1")]})]:
        got = tried(root, what, **more)
        expect(got == "database_unavailable", f"with no tables to go by, {what} got {got}")
    root.ask("shut maybe")
    for what, more in [("list_roles", {}), ("grant", {"role": "s", "permissions": [permission("read:1.1")]})]:
        got = tried(root, what, **more)
        expect(got == "not_saved", f"{what} got {got}")
    root.ask("shut no")
    expect(root.manage("list_roles") == before, "a role changed")


# --- What changes while a list is being made ---------------------------------------------------------------


class Held:
    """A request to `/manage` that waits for the answer to a question of its own, about `tables` or `databases`. Whatever a check does
    now comes in the middle of it."""

    def __init__(self, server, question, action, client=None, **fields):
        # The queries for this go to a database that no check removes.
        self.root, self.question, self.got = server.client(), question, []
        self.held = int(self.root.value(f"hold {question}", database="kept"))
        client = client or server.client()
        self.thread = threading.Thread(target=lambda: self.got.append(tried(client, action, **fields)))
        self.thread.start()
        expect(self.waits_again(), f"{action} never asked for {question}")

    def waits_again(self):
        """Whether it has come to a question that has to wait, and not to its end."""
        until = time.monotonic() + 20
        while int(self.root.value("hold", database="kept")) == self.held:
            expect(time.monotonic() < until, "it neither waits nor ends")
            if not self.thread.is_alive():
                return False
            time.sleep(0.002)
        self.held += 1
        return True

    def go_on(self, then="nothing"):
        """Lets it have its answer. With `then`, the next question of that kind has to wait too."""
        self.root.ask(f"hold {then}", database="kept")

    def answer(self):
        self.go_on()
        self.thread.join()
        expect(self.got, "it broke")
        return self.got[0]


def in_any_order(permissions):
    return sorted(json.dumps(p, sort_keys=True) for p in permissions)


def allows(answer, role):
    """What a list of roles says that this one allows."""
    expect(isinstance(answer, dict), f"the list was refused: {answer}")
    [found] = [r["permissions"] for r in answer["roles"] if r["name"] == role]
    return in_any_order(found)


def a_database_goes_during_a_list(server):
    """A list of roles needs the names of databases and of their tables, and those are two questions. If a database is removed
    in between, its permissions are all there or all gone. Some of them would look like the whole answer."""
    root = server.client()
    root.manage("create_role", role="both")
    everything_in = {d: [{"allow": "read", "database": d, "table": t} for t in ts] + [{"allow": "structure", "database": d}, {"allow": "export", "database": d}]
                     for d, ts in (("shop", ("Order", "Customer")), ("vault", ("Secret", "Audit")))}
    for d, given in everything_in.items():
        root.manage("grant", role="both", permissions=given)
    root.manage("create_database", database="kept")
    for gone, left in (("shop", "vault"), ("vault", None)):
        listing = Held(server, "tables", "list_roles")
        root.manage("remove_database", database=gone)
        shown = [json.loads(p) for p in allows(listing.answer(), "both")]
        expect(in_any_order(p for p in shown if p["database"] == gone) in ([], in_any_order(everything_in[gone])), f"with {gone} removed halfway, the list has {shown}")
        if left:
            expect(in_any_order(p for p in shown if p["database"] == left) == in_any_order(everything_in[left]), f"it left out some of {left}: {shown}")


def a_list_is_from_one_moment(server):
    """A role moves from one database to another while it's being listed. It can always do something, so no list may say that it can
    do nothing. That would be the role from before, with the databases from after."""
    root = server.client()
    root.manage("create_database", database="kept")
    old, new = permission("read:1.1"), permission("structure:2")
    for question in ("tables", "databases"):
        root.manage("create_role", role=question)
        root.manage("grant", role=question, permissions=[old])
        listing = Held(server, question, "list_roles")
        root.manage("grant", role=question, permissions=[new])
        root.manage("remove_database", database="shop")
        shown = allows(listing.answer(), question)
        expect(shown in [in_any_order(x) for x in ([old], [old, new], [new])], f"with {question} asked for halfway, the role could do {shown}")
        expect(allows(root.manage("list_roles"), question) == in_any_order([new]), "the next list is wrong")
        # The next round needs a table again.
        root.manage("create_database", database="shop")
        root.ask("table Order")


def a_list_that_keeps_changing(server):
    """A role moves on to another database every time that it's being listed. The list still ends, and is never a mix: in the end it takes
    a turn, as a change does. When it can't have one either, it says so."""
    root = server.client()
    root.manage("create_database", database="kept")
    root.manage("create_role", role="r")
    can_read = lambda n: {"allow": "read", "database": f"d{n}", "table": "Old"}
    n, moments = 0, []

    def move_on():
        """Whether this could have its turn."""
        nonlocal n
        got = tried(root, "create_database", database=f"d{n + 1}")
        expect(got in ({}, "management_busy"), f"a new database got {got}")
        if got == "management_busy":
            return False
        root.ask(server.make_old, database=f"d{n + 1}")
        root.manage("grant", role="r", permissions=[can_read(n + 1)])
        if n:
            root.manage("remove_database", database=f"d{n}")
        n += 1
        moments.extend(in_any_order(map(can_read, x)) for x in ([n - 1, n], [n]))
        return True

    move_on()
    listing = Held(server, "tables", "list_roles")
    while move_on():
        expect(n < 20, "the list goes on for ever")
        listing.go_on("tables")
        if not listing.waits_again():
            break
    shown = allows(listing.answer(), "r")
    expect(shown in moments, f"after {n} moves the role could do {shown}")
    # The same, but now someone else has the turn by the time that the list needs one.
    listing = Held(server, "tables", "list_roles")
    for go in range(20):
        expect(move_on(), "nobody else should have a turn")
        saving = Saving(server, "create_role", role=f"slow{go}")
        listing.go_on("tables")
        again = listing.waits_again()
        saving.finish()
        if not again:
            break
    expect(listing.answer() == "management_busy", f"the list got {listing.got}")


def asked_before_they_left(server):
    """An admin who's removed halfway doesn't hear about anything that was made after that."""
    root = server.client()
    root.manage("create_database", database="kept")
    good = "a password that is long enough"
    for how in ("remove_user", "replace_password"):
        for action, fields in (("list_databases", {}), ("create_database", {"database": f"secret {how}"}), ("list_roles", {})):
            tried(root, "remove_user", user="boss")
            tried(root, "remove_database", database=f"secret {how}")
            root.manage("create_user", user="boss", kind="admin", password=good)
            request = Held(server, "databases", action, server.log_in("boss", good), **fields)
            root.manage(how, user="boss")
            root.manage("create_database", database=f"secret {how}")
            got = request.answer()
            expect(got == "bad_login", f"after {how}, {action} got {got}")


def lists_beside_changes(server):
    """Lists from four connections while an admin goes on changing things. Each one has to be what there was at one moment while it was
    being made, and Python knows every moment."""
    root = server.client()
    rng = random.Random(16)
    # The databases in the order they were made, with what the role can do in each. `None` is for every database.
    there, may = ["shop", "vault"], {"shop": [], "vault": [], None: []}
    moments, begun, over, seen = [], 0, [], []

    def note():
        moments.append((list(there), in_any_order(p for ps in may.values() for p in ps)))

    root.manage("create_role", role="r")
    note()

    def ask():
        c = server.client()
        while not over:
            for action in ("list_roles", "list_databases"):
                first = len(moments) - 1
                got = c.manage(action)
                # The change that's being made now can show already.
                seen.append((action, first, begun, got["databases"] if action == "list_databases" else allows(got, "r")))
        c.close()

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        until = time.monotonic() + 6
        n = 0
        while time.monotonic() < until:
            n += 1
            given = [d for d in there if may[d]]
            # Mostly a role that moves on to a new database, because that's when old and new could get mixed up.
            name = f"d{n}"
            steps = [("create_database", {"database": name}), "table", ("grant", name), ("remove_database", {"database": rng.choice(given)}) if len(given) > 2 else None]
            if rng.random() < 0.2 and given:
                steps.append(("revoke", rng.choice(given)))
            for step in steps:
                if step is None:
                    continue
                if step == "table":
                    root.ask(server.make_old, database=name)
                    continue
                action, what = step
                if action in ("grant", "revoke"):
                    if what not in there:
                        continue
                    all_of_it = [{"allow": "read", "database": what, "table": "Old"}, {"allow": "structure", "database": what}, {"allow": "add", "database": what, "all_tables": True}]
                    fields = {"role": "r", "permissions": all_of_it}
                    then = lambda: may.update({what: all_of_it if action == "grant" else []})
                elif action == "create_database":
                    fields, then = what, lambda: (there.append(name), may.update({name: []}))
                else:
                    fields, then = what, lambda: (there.remove(what["database"]), may.pop(what["database"]))
                begun = len(moments)
                root.manage(action, **fields)
                then()
                note()
    finally:
        over.append(True)
        for t in threads:
            t.join()
    for action, first, last, got in seen:
        part = 0 if action == "list_databases" else 1
        expect(any(got == m[part] for m in moments[first: last + 1]), f"{action} between moments {first} and {last} got {got}, and there was {[m[part] for m in moments[first: last + 1]]}")
    mixed = sum(last > first for _, first, last, _ in seen)
    expect(mixed > 20, f"only {mixed} lists met a change")
    print(f"      {len(seen)} lists beside {len(moments)} changes, and {mixed} of them met one")


# --- Secrets ----------------------------------------------------------------------------------------------


def whole_log(server, least):
    """The log, once it has a line for every request. There were at least this many. Lines come a little later than answers."""
    if server.log() is None:
        return ""
    until = time.monotonic() + 10
    while True:
        log = server.log()
        numbers = sorted(int(n) for n in re.findall(r" request=(\d+) ", log))
        if len(numbers) >= least and numbers == list(range(1, len(numbers) + 1)):
            return log
        expect(time.monotonic() < until, f"the log has {len(numbers)} requests of at least {least}")
        time.sleep(0.01)


def passwords_stay_secret(server):
    """A password is only ever in the one answer that made it, and one that's supplied is in none."""
    root = server.client()
    root.manage("create_role", role="r")
    made, supplied, others = [], [], []

    def send(body, client=root):
        others.append(client.post("/manage", body if isinstance(body, (bytes, str)) else json.dumps(body))[1])

    for i in range(30):
        made.append(root.manage("create_user", user=f"made{i}", kind=["ordinary", "manager", "admin"][i % 3])["password"])
        made.append(root.manage("replace_password", user=f"made{i}")["password"])
        word = f"supplied-{random.getrandbits(80):020x}"
        supplied.append(word)
        whole = {"action": "create_user", "user": f"given{i}", "password": word}
        send(whole)
        send(whole)
        send({"action": "replace_password", "user": f"given{i}", "password": word})
        # Every way of getting it wrong that still has the password in it.
        text = json.dumps(whole)
        for bad in (text[:-1], text[:-3], text + "x", text.replace('"password"', '"passwort"'), text.replace('"action"', '"actoin"'), text.replace("create_user", "create_usr"), text.replace("create_user", "list_users"),
                    text.replace(f'"{word}"', f'["{word}"]'), text.replace(f'"{word}"', f'{{"a":"{word}"}}'), text.replace(word, word + "\\ud800"), text.replace(word, word + "\\x"), text[:-1] + f',"password":"{word}"}}'):
            send(bad)
        send({"action": "create_user", "user": f"x{i}", "password": word, "roles": ["nope"]})
        send({"action": "create_user", "user": "", "password": word})
        send({"action": "create_user", "user": f"x{i}", "password": word * 60})
        send({"action": "create_user", "user": f"x{i}", "password": word[-19:]})
        if server.is_stand_in:
            root.ask("disk n" if i % 2 else "disk ww")
        send({"action": "create_user", "user": f"y{i}", "password": word})
        send({"action": "create_user", "user": f"y{i}"})
        if server.is_stand_in:
            root.ask("disk y")
    for action in ("list_users", "list_roles", "list_databases"):
        send({"action": action})
        send({"action": action}, server.client("root"))
    got = b"\n".join(others).decode()
    names = [f"y{i}" for i in range(30)]
    log = whole_log(server, len(made) + len(others))
    expect(len(set(made)) == len(made) and all(re.fullmatch("[A-Za-z0-9]{32}", p) for p in made), "made-up passwords repeat, or look odd")
    hashes = [__import__("hashlib").sha256(p.encode()) for p in made + supplied]
    for word in made + [w[-19:] for w in supplied] + [h.hexdigest() for h in hashes] + [base64.b64encode(h.digest()).decode() for h in hashes]:
        expect(word not in got, f"an answer has the password {word}")
        expect(word not in log, f"the log has the password {word}")
    expect(server.passwords["root"] not in got + log, "root's password came back")
    if not log:
        return
    # These could be saved after all, and their answers have the only copy.
    known = re.findall(r'\{"password":"([^"]*)","complete":true\}', got)
    expect(all(p not in log for p in known), "the log has a password")
    shape = r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z request=\d+ status=\d{3} code=[a-z_]+ ms=\d+\.\d{3} rows=\d+ bytes=\d+( action=[a-z_]+)? user="root"'
    for line in log.splitlines():
        expect(line.startswith("Listening on ") or re.fullmatch(shape, line), f"an odd line in the log: {line!r}")
    expect("action=create_user user=" in log and "code=ok" in log and names[0] not in log, "the log doesn't say what was done, or says too much")


# --- Anything someone sends -------------------------------------------------------------------------------


ODD_NAMES = ["\0", "a\nb", "\r\n\r\nHTTP/1.1 200 OK", "\x1b[31m", "\u202eevil", "../../etc/passwd", "a/b", ".", "..", " ", "'; drop", '"', "\\", "%", "%3A", ":", "é" * 64, "n" * 128, "\U0010ffff", "null", "🚢" * 32]


def odd_names(server):
    """Any text of up to 128 bytes is a name like any other."""
    root = server.client()
    good = "a password that is long enough"
    for name in ODD_NAMES:
        for action, field in (("create_user", "user"), ("create_role", "role"), ("create_database", "database")):
            more = {"password": good} if field == "user" else {}
            expect(tried(root, action, **{field: name}, **more) == {}, f"{action} {name!r} didn't work")
        root.manage("grant", role=name, permissions=[{"allow": "read", "database": name, "all_tables": True}])
        root.manage("give_role", user=name, role=name)
        c = server.log_in(name, good)
        expect(sees(c, name) and not sees(c, "shop"), f"{name!r} can't use {name!r}, or can use another one")
        expect(not server.is_stand_in or c.value("who", database=name) == name, f"{name!r} got to another database")
        c.close()
    server.crash()
    root = server.client()
    users, roles, databases = everything(root)
    expect([u["name"] for u in users["users"]][1:] == ODD_NAMES and [r["name"] for r in roles["roles"]] == ODD_NAMES, "a name came back as another one")
    expect(databases["databases"][2:] == ODD_NAMES, "a database's name came back as another one")
    expect(all(r["permissions"] == [{"allow": "read", "database": r["name"], "all_tables": True}] for r in roles["roles"]), "a permission has another name in it")
    for name in ("", "é" * 65, "n" * 129, "x" * 900_000):
        for action, field in (("create_user", "user"), ("create_role", "role"), ("create_database", "database")):
            got = tried(root, action, **{field: name})
            expect(got == ("name_too_long" if name else "name_empty"), f"{action} with {len(name)} characters got {got}")
        for action, field, code in (("remove_user", "user", "unknown_user"), ("remove_role", "role", "unknown_role"), ("remove_database", "database", "unknown_database")):
            status, body = root.post("/manage", json.dumps({"action": action, field: name}))
            expect(json.loads(body)["error"]["code"] == code and len(body) < 1000, f"{action} with {len(name)} characters got {body[:200]}")
    for name in ODD_NAMES:
        for action, field in (("remove_user", "user"), ("remove_role", "role"), ("remove_database", "database")):
            root.manage(action, **{field: name})
    expect([len(x[k]) for x, k in zip(everything(root), ("users", "roles", "databases"))] == [1, 0, 2], "something wasn't removed")


def nothing_stops_it(server):
    """Broken, huge and random requests are all refused as the client's fault, and change nothing."""
    root = server.client()
    root.manage("create_role", role="r")
    before = everything(root)
    grant = {"action": "grant", "role": "r", "permissions": [permission("read:1.1")]}

    def code(body):
        status, got = root.post("/manage", body if isinstance(body, bytes) else json.dumps(body))
        return status, json.loads(got).get("error", {}).get("code", "ok")

    many = lambda n: [permission("read:1.1")] * n
    for body, want in [
        ({**grant, "permissions": []}, (400, "bad_request_field")), ({**grant, "permissions": many(1001)}, (422, "too_many_listed")), ({**grant, "permissions": [[]]}, (400, "bad_permission")),
        ({"action": "create_user", "user": "a", "roles": ["r"] * 1001}, (422, "too_many_listed")), ({"action": "create_user", "user": "a", "roles": "r"}, (400, "bad_request_field")),
        ({"action": "create_user", "user": "a", "roles": [1]}, (400, "bad_request_field")), ({"action": "create_user", "user": "a", "roles": [None]}, (400, "bad_request_field")),
        ({"action": "create_user", "user": "a", "kind": "root"}, (400, "bad_request_field")), ({"action": "create_user", "user": "a", "password": None}, (400, "bad_request_field")),
        ({"action": "create_user", "user": "a", "password": ""}, (400, "password_too_short")), ({"action": "create_user", "user": "a", "password": "x" * 1025}, (400, "password_too_long")),
        ({"action": "create_user", "user": "a", "password": "é" * 513}, (400, "password_too_long")), ({"action": "replace_password", "user": "root", "password": "x" * 1025}, (400, "password_too_long")), ({"action": "create_user"}, (400, "missing_request_field")), ({"user": "a"}, (400, "missing_request_field")),
        ({"action": "Create_User", "user": "a"}, (400, "unknown_action")), ({"action": 1, "user": "a"}, (400, "bad_request_field")), ({"action": "list_users", "user": "a"}, (400, "unknown_request_field")),
        ({"action": "remove_user", "user": "a", "role": "r"}, (400, "unknown_request_field")), ({"action": "create_role", "role": "a", "permissions": many(1)}, (400, "unknown_request_field")),
        ([], (400, "bad_request_field")), (b"", (400, "bad_json")), (b'{"action":"\xff"}', (400, "bad_utf8")), (b"{" * 100_000, (400, "bad_json")), (b'{"action":' + b"[" * 100 + b"]" * 100 + b"}", (400, "bad_request_field")), (b'{"action":' + b"[" * 200 + b"]" * 200 + b"}", (400, "json_too_deep")),
        (b'{"action":"list_users"' + b" " * 1_048_576 + b"}", (413, "body_too_big")), (b'{"action":"list_users","action":"list_users"}', (400, "repeated_request_field")),
    ]:
        got = code(body)
        expect(got == want, f"{str(body)[:120]} got {got}, not {want}")
    # The longest password that the README allows works, whichever way it comes.
    longest = ["x" * 1024, "é" * 512]
    root.manage("create_user", user="long", password=longest[0])
    expect(works(server, "long", longest[0]), "a password of 1,024 bytes doesn't work")
    root.manage("replace_password", user="long", password=longest[1])
    expect(works(server, "long", longest[1]), "a new password of 1,024 bytes doesn't work")
    root.manage("remove_user", user="long")
    # What isn't JSON is told so, wherever it is. Python's own reader says which is which.
    for field, whole in (("roles", {"action": "create_user", "user": "a"}), ("permissions", {"action": "grant", "role": "r"})):
        start = json.dumps(whole)[:-1]
        for value in ("nope", "tru", "true", "1 2", "1", "-", '"r', '"r"', "{", '{"a" 1}', '{"a": 1}', "null", "[" * 100 + "]" * 100, "[" * 200 + "]" * 200):
            bodies = [f'{start}, "{field}": {value}}}', f'{start}, "{field}": [{value}]}}', f'{start}, "{field}": [{value}']
            # The end is missing from the last one. In an object, the server meets the unknown field before that.
            for body in bodies[:2] if value == '{"a": 1}' else bodies:
                try:
                    json.loads(body)
                    if json.loads(body)[field] == ["r"] and field == "roles":
                        continue
                    want = ["bad_request_field", "bad_permission"]
                except json.JSONDecodeError:
                    want = ["bad_json"]
                # The server meets this first, even if the end is missing as well.
                if "[" * 200 in body:
                    want = ["json_too_deep"]
                got = code(body.encode())
                expect(got[0] == 400 and got[1] in want, f"{body[:120]} got {got}, not {want}")
    # A permission always has to say how far it goes. Leaving something out by mistake never means more.
    for p in [{"allow": "read", "database": "shop"}, {"allow": "read", "database": "shop", "all_tables": False}, {"allow": "read", "database": "shop", "table": "Order", "all_tables": True}, {"allow": "read", "all_tables": True},
              {"allow": "read", "all_databases": True, "all_tables": True}, {"allow": "read", "database": "shop", "tabel": "Order"}, {"allow": "read", "table": "Order"}, {"allow": "structure"}, {"allow": "structure", "all_databases": True},
              {"allow": "structure", "database": "shop", "all_tables": True}, {"allow": "export"}, {"allow": "export", "all_databases": False}, {"allow": "export", "database": "shop", "all_databases": True},
              {"allow": "export", "database": "shop", "table": "Order"}, {"allow": "everything", "database": "shop"}, {"database": "shop", "all_tables": True}, {}]:
        got = code({**grant, "permissions": [p]})
        expect(got == (400, "bad_permission"), f"the permission {p} got {got}")
    expect(everything(root) == before, "a refused request changed something")
    # Every start of a request, and thousands with something odd in them.
    rng = random.Random(16)
    bodies = [json.dumps({"action": a, **f}).encode() for a, f in try_changes(root, 0)]
    bodies += [json.dumps({**grant, "permissions": [permission(x) for x in ("read:1.1", "structure:1", "export:*")]}).encode()]
    for body in bodies:
        for cut in range(len(body)):
            expect(code(body[:cut]) == (400, "bad_json"), f"{body[:cut]} got {code(body[:cut])}")
    expect(everything(root) == before, "the start of a request changed something")
    pieces = [b'"', b"{", b"}", b"[", b"]", b",", b":", b"\\", b"\\u0000", b"\\ud800", b"\xff", b"\0", b"null", b"-1e999", b"true", b'"role"', b'"r"', b"\xe2\x80\xae", b" "]
    for _ in range(4000):
        body = bytearray(rng.choice(bodies))
        for _ in range(rng.randint(1, 4)):
            at = rng.randrange(len(body) + 1)
            body[at: at + rng.choice([0, 1, 1, 3, 20])] = rng.choice(pieces)
        status, _ = root.post("/manage", bytes(body))
        expect(status in (200, 400, 404, 409), f"{bytes(body)} got {status}")
    for path, status, want in [("/manage/", 404, "unknown_path"), ("/Manage", 404, "unknown_path"), ("/manage?x=1", 404, "unknown_path")]:
        got = root.post(path, json.dumps({"action": "list_users"}))
        expect(got[0] == status and want.encode() in got[1], f"{path} got {got}")


def from_a_web_page(server):
    """The same checks come before this path as before the others."""
    root = server.client()
    body = json.dumps({"action": "create_role", "role": "r"})
    for headers, want in [({"Origin": "http://evil.example"}, (403, "web_page")), ({"Host": "evil.example"}, (403, "unknown_host")), ({"Content_Type": "text/plain"}, (415, "wrong_content_type")), ({"Authorization": "Basic"}, (401, None))]:
        status, got = root.post("/manage", body, **headers)
        expect(status == want[0] and (want[1] is None or json.loads(got)["error"]["code"] == want[1]), f"{headers} got {status} {got}")
    root.http.request("GET", "/manage", headers={"Authorization": root.login})
    answer = root.http.getresponse()
    expect(answer.status == 405 and answer.getheader("Allow") == "POST" and answer.read(), "GET /manage worked")
    expect(root.manage("list_roles") == {"roles": []}, "one of them worked")


def many_users(server):
    """Hundreds of users, made from eight connections at once."""
    root = server.client()
    names = [f"user number {i}" for i in range(400)]
    side_by_side([lambda part=names[i::8]: [server.client().manage("create_user", user=n) for n in part] for i in range(8)], 8)
    expect({u["name"] for u in root.manage("list_users")["users"]} == {"root", *names}, "some are missing")


MB = 1 << 20
ONE_AT_A_TIME = {"reading_bytes_per_byte": 4096, "query_reading_bytes": 16 * MB, "structure_reading_bytes": 16 * MB, "max_reading_bytes": 16 * MB, "small_reading_bytes": MB, "turn_wait_ms": 5000}
def lists_for_nobody(server):
    """The log mustn't say that something was saved when a client left before it got a list. The server is held still while the client
    sends and goes, so it surely finds the request, and nobody to answer."""
    for action, more in (("list_users", {}), ("list_roles", {}), ("list_databases", {}), ("create_role", {"role": "for nobody"})):
        with socket.create_connection(server.address, 30) as s:
            # After an answer, the connection's thread waits for the next request.
            s.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            expect(s.recv(65536).startswith(b"HTTP/1.1 200 "), "there's no answer to /health")
            server.process.send_signal(signal.SIGSTOP)
            try:
                os.waitpid(server.process.pid, os.WUNTRACED)
                s.sendall(to_manage("root", server.passwords["root"], json.dumps({"action": action, **more}).encode()))
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                s.close()
            finally:
                server.process.send_signal(signal.SIGCONT)
        until = time.monotonic() + 10
        while not (found := re.findall(rf" code=(\S+) .* action={action}\b", server.log())):
            expect(time.monotonic() < until, f"the log has no {action}")
            time.sleep(0.01)
        # The server looks for the client before it begins on a change, so that one isn't made either.
        expect(found == ["client_left"], f"for {action}, the log says {found}")
    expect(server.client().manage("list_roles") == {"roles": []}, "a role was made for nobody")


PATIENT = {"turn_wait_ms": 20_000}
CHECKS = [(one_history(seed, 420), ["ada"], {}) for seed in range(8)] + [
    (refusals_hide_names, ["root"], {}), (saving_fails, ["root"], {}), (unsure_databases, ["root"], {}), (unsure_settles_itself, ["root"], {}), (confirmed_means_saved, ["root"], {}), (nothing_early, ["root"], {}), (two_at_once, ["root"], PATIENT),
    (nothing_works_after, ["root"], {}), (slow_body_with_an_old_password, ["root"], {}), (slow_query_with_an_old_password, ["root"], {}), (query_waits_with_an_old_password, ["root"], ONE_AT_A_TIME), (waiting_with_an_old_password, ["root"], PATIENT), (lists_with_an_old_password, ["root"], PATIENT), (in_pieces, ["root"], {}), (a_clean_end, ["root"], PATIENT), (someone_else_with_the_same_login, ["root"], {}), (sent_again, ["root"], {}), (own_password_and_no_answer, ["root"], PATIENT), (given_up, ["root"], PATIENT), (lists_for_nobody, ["root"], {}), (waiting_ends, ["root"], {"turn_wait_ms": 50}), (other_limits, ["root"], {"running": 1, "turn_wait_ms": 50}), (stopping, ["root"], PATIENT),
    (databases_come_and_go, ["root"], {}), (sent_with_it, ["root"], PATIENT), (stopping_slowly, ["root"], PATIENT), (files_come_first, ["root"], PATIENT), (files_for_nobody, ["root"], {"running": 1, **PATIENT}), (files_behind_another_change, ["root"], {"turn_wait_ms": 500}), (removed_while_in_use, ["root"], {}), (between_looking_and_running, ["root"], ONE_AT_A_TIME), (tables_by_name, ["root"], {}), (a_database_goes_during_a_list, ["root"], PATIENT), (a_list_is_from_one_moment, ["root"], PATIENT), (a_list_that_keeps_changing, ["root"], {"turn_wait_ms": 50}), (asked_before_they_left, ["root"], PATIENT), (lists_beside_changes, ["root"], PATIENT), (passwords_stay_secret, ["root"], {}),
    (odd_names, ["root"], {}), (nothing_stops_it, ["root"], {}), (from_a_web_page, ["root"], {}), (many_users, ["root"], PATIENT),
]

# These need the stand-in's bad or slow disk, its slow queries, or its log.
STAND_IN_ONLY = [query_waits_with_an_old_password, own_password_and_no_answer, a_database_goes_during_a_list, a_list_is_from_one_moment, a_list_that_keeps_changing, asked_before_they_left, saving_fails, files_for_nobody, files_come_first, files_behind_another_change, unsure_databases, lists_with_an_old_password, a_clean_end, unsure_settles_itself, nothing_early, given_up, lists_for_nobody, waiting_ends, waiting_with_an_old_password, other_limits, stopping, removed_while_in_use, between_looking_and_running, stopping_slowly, sent_with_it]


def check_given(a, chosen):
    password = os.environ.get("HEMOLITH_PASSWORD")
    if not a.user or not password:
        raise SystemExit("Say who the admin is with --user, and put the password in HEMOLITH_PASSWORD.")
    server = Given(a.server, a.user, password, a.restart)
    if not a.restart:
        print("Nothing is killed, because there's no --restart.")
    failed = 0
    for check, users, _ in chosen:
        if check in STAND_IN_ONLY or check is confirmed_means_saved and not a.restart:
            print(f"LEFT OUT {check.__name__.replace('_', ' ')}")
            continue
        failed += run_on(lambda: server.fresh(users), check)
    server.put_back()
    print(f"{failed} problems")
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--program")
    parser.add_argument("--server")
    parser.add_argument("--user")
    parser.add_argument("--restart")
    parser.add_argument("--only", default="")
    a = parser.parse_args()
    signal.alarm(900 if a.server else 200)
    chosen = [x for x in CHECKS if a.only in x[0].__name__.replace("_", " ")]
    if not chosen:
        raise SystemExit("There's no such check")
    if a.server:
        return check_given(a, chosen)
    program = a.program or build()
    failed = sum(side_by_side([lambda x=x: run(program, x[0], x[1], **x[2]) for x in chosen], 8))
    print(f"{failed} problems")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
