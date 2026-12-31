#!/usr/bin/env python3
"""Checks what a login may do, and that a saved reply only ever goes back to the login that caused it.

Usage: rights.py [--program STAND_IN] [--only WORDS]

Without --program it builds the stand-in first.
"""

import argparse
import json
import random
import re
import signal
import socket
import sys
import threading
import time
import uuid

from answers import Wrong, expect, run, v7
from client import Client, Refused, build, permission, side_by_side

MAYBE = "it may have happened then"


def user(server, name, roles):
    """Makes an ordinary user, and gives back a client that's logged in as it."""
    password = server.client().manage("create_user", user=name, roles=[r for r in roles.split(",") if r])["password"]
    server.passwords[name] = password
    return Client(server.port, name, password)


def role(root, name, may):
    """Makes a role that may do all this."""
    root.manage("create_role", role=name)
    root.manage("grant", role=name, permissions=[permission(p) for p in may.split(",")])


def drop_old_tables(root):
    """Permissions on these are still in the roles afterwards, and mustn't count."""
    for database in ("shop", "vault"):
        root.ask("drop Old", database=database)


def request(query, write_id=None, database="shop", **more):
    return json.dumps({"database": database, "query": query, **({} if write_id is None else {"write_id": write_id}), **more})


def error_of(answer):
    status, body = answer
    error = json.loads(body).get("error", {})
    return status, error.get("code"), error.get("message", "")


def saved_lines(server):
    path = server.folder / "users.saves"
    return path.read_text().splitlines() if path.exists() else []


QUERIES = ["add 1", "fill 1 1000000", "refuse", "pad 1 10", "clash 1", "who", "rows 3", "total", "echo", "nonsense", "", "fail after 1", "may read:1.1 0", "wait 1"]


def readers_save_nothing(server):
    """Whatever a login that can't change anything sends, nothing is saved, and nothing with an ID runs."""
    root = server.client()
    for name, may in [("reads", "read:1"), ("reads_one", "read:1.2"), ("dropped", "change:1.9,add:1.9,delete:1.9"), ("exports", "export:1"), ("elsewhere", "add:2,structure:2"), ("adds", "add:1")]:
        role(root, name, may)
    drop_old_tables(root)
    writer = user(server, "writer", "adds")
    used = v7()
    expect(writer.send(request("add 1", used))[0] == 200, "the writer can't write")
    # Which of them can see the database at all.
    readers = {"a_reader": ("reads", True), "one_table": ("reads_one", True), "with_dropped": ("reads,dropped", True), "exporter": ("exports", True),
               "only_dropped": ("dropped", False), "other_database": ("elsewhere", False), "no_roles": ("", False)}
    seen = {}

    def everything(name, roles, visible):
        c = user(server, name, roles)
        ran = 0
        for query in QUERIES:
            for write_id in (None, v7(), used):
                for path in ("/query", "/structure"):
                    status, code, message = error_of(c.post(path, request(query, write_id)))
                    if not visible:
                        expect((status, code) == (404, "unknown_database"), f"{name} sent {query!r} to {path} and got {status} {code}")
                    elif path == "/structure" or write_id:
                        expect((status, code) == (403, "missing_permission"), f"{name} sent {query!r} to {path} and got {status} {code}")
                    else:
                        ran += 1
                        expect(status == 200 or code in ("missing_permission", "unknown_query", "made_to_fail"), f"{name} sent {query!r} and got {status} {code}")
                        expect(not query.startswith(("add", "fill", "refuse", "pad", "clash")) or code == "missing_permission", f"{name} sent {query!r} and got {status} {code}")
                    if write_id:
                        expect(MAYBE in message and "nothing" not in message.lower().replace("anything", ""), f"with an ID, {name} was told: {message}")
                    if visible and write_id and path == "/query":
                        expect("without a write_id" in message, f"with an ID, {name} was told: {message}")
        for bad in (str(uuid.uuid4()), "", 7, [used], "x" * 1000):
            expect(error_of(c.send(request("add 1", bad)))[:2] == (400, "bad_write_id"), f"{name} sent the ID {bad!r}")
        whole = request("add 1", v7())
        for cut in range(0, len(whole), 7):
            expect(c.send(whole[:cut])[0] == 400, f"{name} sent {whole[:cut]!r}")
        for _ in range(300):
            status = c.send(request("add 1", v7()))[0]
            expect(status == (403 if visible else 404), f"{name} got {status}")
        seen[name] = ran

    before = int(root.value("runs"))
    side_by_side([lambda n=n, x=x: everything(n, *x) for n, x in readers.items()], 7)
    expect(set(seen) == set(readers), f"only {set(seen)} finished")
    # One more for this question.
    ran = int(root.value("runs")) - before - 1
    expect(ran == sum(seen.values()), f"{ran} requests ran, and only {sum(seen.values())} had no ID and a database to run in")
    expect(root.value("saves") == "1" and len(saved_lines(server)) == 1, f"{root.value('saves')} replies were saved, and the file has {len(saved_lines(server))}")
    expect(root.value("total") == "1", "a login that can't write changed something")


def replies_stay_with_their_login(server):
    """A write that's sent again gets its own reply. Anything that isn't that write never does."""
    root = server.client()
    role(root, "writes", "add:1,add:2,structure:1")
    ann, bob = user(server, "ann2", "writes"), user(server, "bob2", "writes")
    rng, count = random.Random(7), 0
    for i in range(40):
        write_id, query, parameters = v7(), f"pad 1 {rng.randrange(20, 60)}", {"b": i, "a": {"date": "2026-12-31"}, "c": "x"}
        first = ann.send(request(query, write_id, parameters=parameters, row_limit=5))
        count += 1
        expect(first[0] == 200, f"got {first}")
        same = {
            "the same again": request(query, write_id, parameters=parameters, row_limit=5),
            "more time": request(query, write_id, parameters=parameters, row_limit=5, time_limit_ms=9000),
            "parameters in another order": request(query, write_id, parameters=dict(sorted(parameters.items())), row_limit=5),
            "read_only as it was": request(query, write_id, parameters=parameters, row_limit=5, read_only=False),
            "spaces between fields": json.dumps(json.loads(request(query, write_id, parameters=parameters, row_limit=5)), indent=3),
        }
        for what, body in same.items():
            expect(ann.send(body) == first, f"{what} got another reply")
        other = {
            "another text": request(query + " ", write_id, parameters=parameters, row_limit=5),
            "another parameter": request(query, write_id, parameters={**parameters, "b": i + 1}, row_limit=5),
            "another type": request(query, write_id, parameters={**parameters, "a": "2026-12-31"}, row_limit=5),
            "one parameter more": request(query, write_id, parameters={**parameters, "d": None}, row_limit=5),
            "no parameters": request(query, write_id, row_limit=5),
            "another database": request(query, write_id, "vault", parameters=parameters, row_limit=5),
            "only allowed to read": request(query, write_id, parameters=parameters, row_limit=5, read_only=True),
            "another row limit": request(query, write_id, parameters=parameters, row_limit=6),
        }
        answers = {what: ann.send(body) for what, body in other.items()}
        answers["another path"] = ann.post("/structure", same["the same again"])
        answers["another login"] = bob.send(same["the same again"])
        for what, answer in answers.items():
            status, code, message = error_of(answer)
            expect((status, code) == (409, "write_id_reused"), f"{what} got {status} {code}")
            expect("may have happened" in message and b"xxxx" not in answer[1], f"{what} got {answer}")
        expect(ann.send(same["the same again"]) == first, "a different write with the same ID replaced the reply")
    expect(root.value("total") == str(count), f"{count} writes added {root.value('total')}")
    # Both at once: whoever comes first has the ID.
    for _ in range(10):
        write_id = v7()
        body = request("pad 1 30", write_id)
        clients = [Client(server.port, name, server.passwords[name]) for name in ("ann2", "bob2") * 8]
        got = side_by_side([lambda c=c: c.send(body)[0] for c in clients], 16)
        count += 1
        expect(set(got[0::2]) != set(got[1::2]) and sorted(got) == [200] * 8 + [409] * 8, f"both at once got {got}")
    expect(root.value("total") == str(count), f"{count} writes added {root.value('total')}")


def a_new_user_with_an_old_name(server):
    """Someone new who gets a removed user's name gets none of its replies."""
    root = server.client()
    role(root, "writes", "add:1")
    old = user(server, "sam", "writes")
    body = request("pad 1 40", v7())
    first = old.send(body)
    expect(first[0] == 200 and old.send(body) == first, f"got {first}")
    root.manage("remove_user", user="sam")
    expect(old.send(body)[0] == 401, "a removed user could still log in")
    new = user(server, "sam", "writes")
    expect(error_of(new.send(body))[:2] == (409, "write_id_reused"), f"the new sam got {new.send(body)}")
    expect(root.value("total") == "1", "it happened twice")


def whole_answer(server, name, path, body):
    """Every byte of the answer, but for the date and the database's name."""
    from client import basic
    with socket.create_connection(("127.0.0.1", server.port), 10) as s:
        s.sendall(f"POST {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: {basic(name, server.passwords[name])}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}".encode())
        got = b""
        while more := s.recv(65536):
            got += more
    expect(got.count(b"\r\nDate: ") == 1, f"got {got}")
    return re.sub(rb"\r\nDate: [^\r]*", b"", got).replace(b"vault", b"NAME!").replace(b"vaulx", b"NAME!")


def hidden_looks_missing(server):
    """A database that a login has no permission in looks the same as one that isn't there."""
    root = server.client()
    for name, may in [("reads", "read:1"), ("writes", "add:1,structure:1,export:1"), ("dropped", "change:2.9"), ("exports", "export:2"), ("reads_vault", "read:2.1")]:
        role(root, name, may)
    drop_old_tables(root)
    for name, roles in [("reader", "reads"), ("editor", "writes"), ("late", "dropped"), ("nobody", "")]:
        user(server, name, roles)
        for query in QUERIES + ["x" * 5000]:
            for more in ({}, {"write_id": v7()}, {"parameters": {"a": 1}}, {"row_limit": 1, "time_limit_ms": 1}, {"transaction": "t"}, {"write_id": "bad"}, {"time_limit_ms": 10**9}):
                for path in ("/query", "/structure"):
                    there, missing = (whole_answer(server, name, path, request(query, database=database, **more)) for database in ("vault", "vaulx"))
                    expect(there == missing, f"{name} sent {query[:20]!r} with {more} to {path}. In a hidden database:\n{there.decode()}\nand in a missing one:\n{missing.decode()}")
                    if not more or "parameters" in more or "row_limit" in more:
                        expect(b" 404 " in there and b"unknown_database" in there and MAYBE.encode() not in there, f"got {there}")
                    if len(str(more.get("write_id", ""))) == 36:
                        expect(b" 404 " in there and MAYBE.encode() in there, f"got {there}")
    # One that it may only export from isn't hidden.
    for roles in ("exports", "reads_vault"):
        c = user(server, f"sees_{roles}", roles)
        expect(c.send(request("who", None, "vault"))[0] == 200, f"{roles} can't use the database")
        expect(c.send(request("who", None, "vaulx"))[0] == 404, "a database that isn't there worked")
    expect(root.value("saves") == "0", "something was saved")


def one_look_for_one_request(server):
    """An admin takes a permission away while a request runs. The request goes on as it began, and the next
    one is refused."""
    root = server.client()
    role(root, "reads", "read:1")

    def wait_until(is_so, what):
        until = time.monotonic() + 10
        while not is_so(server.held()):
            expect(time.monotonic() < until, f"it never happened: {what}")
            time.sleep(0.01)

    def taken_away(name, query, started):
        # On a busy machine the request can be over before the permission has gone, which proves nothing.
        for go in range(5):
            adds = f"{name}_{go}"
            role(root, adds, "add:1")
            c, got = user(server, adds, f"{adds},reads"), []
            asking = threading.Thread(target=lambda: got.append(c.value(query)))
            asking.start()
            wait_until(started, f"{name} began")
            root.manage("revoke", role=adds, permissions=[permission("add:1")])
            in_time = not got
            asking.join()
            if in_time:
                break
        expect(in_time, f"{name} was always too quick")
        expect(got == ["yes yes"], f"{name} was told {got}")
        expect(c.value("may add:1.1 0") == "no no", "the next request still could")
        status, code, message = error_of(c.send(request("add 1", v7())))
        expect((status, code) == (403, "missing_permission") and MAYBE in message, f"the next write got {status} {code} {message}")

    taken_away("half_way", "may add:1.1 2000", lambda held: held["running"] == 1)
    # All the memory for reading is in use, so this one can't start yet. The server has already looked.
    holder = threading.Thread(target=lambda: server.client().value("read 2000 " + "x" * 5_000))
    holder.start()
    wait_until(lambda held: held["reading"] > 0 and held["running"] == 1, "the holder began")
    # Only the body of the one that waits is over 9,000 bytes, and each byte counts for three. A body is
    # counted before the look, so this gives it a moment.
    before = server.held()["bodies"]
    taken_away("before_it_starts", "may add:1.1 0 " + "x" * 10_000, lambda held: held["bodies"] > before + 27_000 and not time.sleep(0.2))
    holder.join()


def a_blocked_delete(server):
    status, body = server.client().send(request("blocked"))
    error = json.loads(body)["error"]
    want = {"blockers": [{"table": "Order", "field": "customer", "count": 12, "first": ["019b7e00-0000-7000-8000-000000000001", "019b7e00-0000-7000-8000-000000000002"]}], "hidden_blockers": True}
    expect(status == 409 and error["code"] == "delete_blocked" and error["details"] == want, f"got {status} {error}")


MB = 1 << 20
# Room for one request of 5,000 bytes to be read at a time.
ONE_AT_A_TIME = {"reading_bytes_per_byte": 4096, "query_reading_bytes": 16 * MB, "structure_reading_bytes": 16 * MB, "max_reading_bytes": 16 * MB, "small_reading_bytes": MB, "turn_wait_ms": 5000}
CHECKS = [
    (readers_save_nothing, {}), (replies_stay_with_their_login, {}), (a_new_user_with_an_old_name, {}), (hidden_looks_missing, {}),
    (one_look_for_one_request, ONE_AT_A_TIME), (a_blocked_delete, {}),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--program")
    parser.add_argument("--only", default="")
    a = parser.parse_args()
    signal.alarm(100)
    chosen = [x for x in CHECKS if a.only in x[0].__name__.replace("_", " ")]
    if not chosen:
        raise SystemExit("There's no such check")
    program = a.program or build()
    failed = sum(side_by_side([lambda x=x: run(program, x[0], ["root"], **x[1]) for x in chosen], 6))
    print(f"{failed} problems")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
