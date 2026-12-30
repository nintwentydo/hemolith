#!/usr/bin/env python3
"""Sends writes with IDs that are cut short, then sends them again. A cut must never be the write's final answer.

    python3 hemolith/program/checks/again.py [--program HEMOLITH]

  out of time   A write runs out of time while it works. Sent again with more time, it happens, once.
  client left   The client goes while it works, so it isn't saved. Sent again, it happens, once.
  stopped       The server is told to stop while it works, and starts again. Sent again, it has happened once, whether or not the
                first one got to its end.
  refused       A refusal that's the write's own fault is kept. It gets the same bytes again, even when it would work by then.
  too old       An ID from long ago is refused with its own code, and nothing changes.
"""

import argparse
import json
import re
import socket
import sys
import time
import traceback
from pathlib import Path

from real import Real, Refused, build, uuid7

ROWS = 1500
# This looks at every row of a table for every row of it, so it takes a while, and that's all in the middle of the write.
SLOW = "update Slow set n = n + 1 where not exists(Other as a where exists(Other as b where b.m * 2 = a.m * 2 + 1))"


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def body(query, id, **more):
    return json.dumps({"database": "shop", "query": query, "write_id": id, **more})


def times(client):
    """How many times the slow write has happened."""
    ((low, high),) = client.ask("select min(n), max(n) from Slow")["rows"]
    need(low == high, f"part of a write is there: {low} to {high}")
    return low


def again(client, before, id):
    """Sends the slow write for good, twice. It has to have happened exactly once by then."""
    first = client.send(body(SLOW, id, time_limit_ms=100_000))
    need(first[0] == 200, f"sent again, it got {first[0]} {first[1][:300]}")
    need(json.loads(first[1])["changed"] == ROWS, f"sent again, it says {first[1][:300]}")
    second = client.send(body(SLOW, id))
    need(second == first, f"the third time it got {second[1][:200]}, not {first[1][:200]}")
    need(times(client) == before + 1, f"it happened {times(client) - before} times")


def out_of_time(server):
    c, cut = server.client(timeout=120), 0
    for ms in (1, 5, 20, 60):
        before, id = times(c), uuid7()
        status, got = c.send(body(SLOW, id, time_limit_ms=ms))
        if status != 200:
            error = json.loads(got)["error"]
            need(error["code"] == "out_of_time" and not error["settled"], f"with {ms} ms it got {status} {error}")
            need(times(c) == before, "it ran out of time, and changed something")
            cut += 1
        again(c, before, id)
    need(cut >= 3, f"only {cut} ran out of time, so this shows nothing")
    return f"{cut} ran out of time"


def start_and_leave(server, id, seconds):
    """Sends the slow write, and closes the connection after this long. Says whether it was still going."""
    c = server.client()
    sent = body(SLOW, id).encode()
    s = socket.create_connection(("127.0.0.1", server.port))
    s.sendall(b"POST /query HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: " + c.login.encode() + f"\r\nContent-Length: {len(sent)}\r\n\r\n".encode() + sent)
    s.settimeout(seconds)
    try:
        got = s.recv(1000)
        need(got.startswith(b"HTTP/1.1 200"), f"the write that was going to be cut got {got}")
        return s, False
    except TimeoutError:
        return s, True


def client_left(server):
    c, cut = server.client(timeout=120), 0
    for seconds in (0.001, 0.02, 0.1):
        before, id = times(c), uuid7()
        ended = len(re.findall("code=client_left", server.log()))
        s, was_going = start_and_leave(server, id, seconds)
        s.close()
        if was_going:
            until = time.monotonic() + 30
            while len(re.findall("code=client_left", server.log())) == ended:
                need(time.monotonic() < until and times(c) == before, "it was saved, and its client had gone long before that")
                time.sleep(0.02)
            need(times(c) == before, "the log says the client left, and it was saved")
        cut += was_going
        again(c, before, id)
    need(cut >= 2, f"only {cut} were still going, so this shows nothing")
    return f"{cut} were still going"


def stopped(server):
    cut = 0
    for seconds in (0.02, 0.1):
        before, id = times(server.client(timeout=120)), uuid7()
        s, was_going = start_and_leave(server, id, seconds)
        server.process.terminate()
        need(server.process.wait(60) == 0, "the server didn't stop properly")
        s.close()
        cut += was_going
        server.start()
        again(server.client(timeout=120), before, id)
    need(cut, "none was still going, so this shows nothing")
    return f"{cut} were still going"


def refused(server):
    c, id = server.client(), uuid7()
    query = "insert into Once set n = 1"
    c.ask(query)
    first = c.send(body(query, id))
    error = json.loads(first[1])["error"]
    need(error["code"] == "unique_clash" and error["settled"], f"it got {error}")
    c.ask("delete from Once where n = 1")
    need(c.send(body(query, id)) == first, "it got another answer the second time")
    need(c.value("select count(*) as n from Once") == 0, "a write that was refused happened later")
    return "the same bytes"


def too_old(server):
    c = server.client()
    for days in (40, 4000):
        status, got = c.send(body("insert into Once set n = 2", uuid7(int((time.time() - days * 86400) * 1000))))
        error = json.loads(got)["error"]
        need((status, error["code"]) == (409, "write_id_too_old"), f"an ID from {days} days ago got {status} {error}")
        need(error["maybe_done"] and "Nothing was changed" not in error["message"], f"it says more than anyone can know: {error}")
    need(c.value("select count(*) as n from Once") == 0, "it happened")
    return "409"


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    given = options.parse_args()
    problems = 0
    with Real(Path(given.program or build())) as server:
        server.start()
        c = server.client(timeout=120)
        c.ask("create table Slow (k int, n int); create table Other (m int); create table Once (n int unique)")
        c.ask(";".join(f"insert into Slow set k = {k}, n = 0; insert into Other set m = {k}" for k in range(ROWS)))
        for name, check in (("out of time", out_of_time), ("client left", client_left), ("stopped", stopped), ("refused", refused), ("too old", too_old)):
            try:
                print(f"{name}: {check(server)}", flush=True)
            except Bad as e:
                problems += 1
                print(f"PROBLEM  {name}: {e}", flush=True)
            except (Exception, SystemExit):
                problems += 1
                print(f"PROBLEM  {name}: {traceback.format_exc()[-900:]}", flush=True)
        if not server.alive() or server.odd_lines():
            problems += 1
            print(f"PROBLEM  the server said {server.odd_lines()}")
    if problems:
        sys.exit(f"{problems} problems")
    print("Every write that was cut short could still be sent again.")


if __name__ == "__main__":
    main()
