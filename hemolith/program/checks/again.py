#!/usr/bin/env python3
"""Sends writes with IDs that are cut short, then sends them again. A cut must never be the write's final answer.

    python3 hemolith/program/checks/again.py [--program HEMOLITH]

  out of time   A write runs out of time while it works. Sent again with more time, it happens, once.
  before it ran The same for a write that ran out of time before it began, and whose first copy was saved. It gets its first answer or
                hears that nobody knows. It never hears that nothing was changed, because then someone could make it twice.
  client left   The client goes while it works, so it isn't saved. Sent again, it happens, once.
  in the queue  A write runs out of time while it waits for another one, so it never began. Sent again, it happens, once.
  a mistake that waits
                The same for a write with a mistake in it, whose refusal waits to be kept. It ends in time and says that its time is up. By
                then it isn't a mistake any more, so sent again it happens, once.
  stopped       The server is told to stop while it works, and starts again. Sent again, it has happened once, whether or not the
                first one got to its end.
  cut short     The same, with a server that doesn't give it the time to end.
  refused       A refusal that's the write's own fault is kept. It gets the same bytes again, even when it would work by then.
  never ran     A write that's refused before it runs changes nothing, whatever it's refused for. Its ID belongs to it from then on if
                the refusal is final.
  too old       An ID from long ago is refused with its own code, and nothing changes.
"""

import argparse
import json
import re
import socket
import sys
import threading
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


def before_it_ran(server):
    c, cut = server.client(timeout=120), 0
    for n in range(1, 7):
        # Reading this takes longer than the time that the copy gets.
        query, id = "; ".join([f"insert into Many set n = {n}"] * 3000), uuid7()
        first = c.send(body(query, id, time_limit_ms=100_000))
        need(first[0] == 200, f"the first copy got {first[0]} {first[1][:300]}")
        got = c.send(body(query, id, time_limit_ms=1))
        if got != first:
            error = json.loads(got[1])["error"]
            need(error["code"] == "out_of_time" and not error["maybe_done"] and not error["settled"], f"a copy of a saved write got {got[0]} {error}")
            need("If you sent this write before, that one may have worked" in error["message"], f"it says nothing about the first copy: {error}")
            cut += 1
        need(c.send(body(query, id, time_limit_ms=100_000)) == first, "with more time, it got another answer than the first copy")
        need(c.value(f"select count(*) as n from Many where n = {n}") == 3000, "it didn't happen exactly once")
    need(cut >= 3, f"only {cut} of 6 ran out of time, so this shows nothing")
    return f"{cut} of 6 ran out of time"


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


def in_the_queue(server):
    c, other, cut = server.client(timeout=120), server.client(timeout=120), 0
    for ms in (30, 60, 90):
        before, id, long, got = times(c), uuid7(), uuid7(), []
        slow = threading.Thread(target=lambda: got.append(other.send(body(SLOW, long))))
        slow.start()
        time.sleep(0.05)
        status, answer = c.send(body(f"insert into Queue set n = {ms}", id, time_limit_ms=ms))
        was_going = slow.is_alive()
        slow.join()
        need(got[0][0] == 200 and times(c) == before + 1, f"the slow write got {got[0]}")
        if status != 200 and was_going:
            error = json.loads(answer)["error"]
            need(error["code"] == "out_of_time" and not error["settled"], f"waiting for {ms} ms, it got {status} {error}")
            cut += 1
        need(c.value(f"select count(*) as n from Queue where n = {ms}") == (status == 200), f"after {status} {answer[:200]}, the row is there or not, and it should be the other way")
        for _ in range(2):
            status, answer = c.send(body(f"insert into Queue set n = {ms}", id))
            need(status == 200, f"sent again, it got {status} {answer[:300]}")
        need(c.value(f"select count(*) as n from Queue where n = {ms}") == 1, "it didn't happen once")
    need(cut, "none ran out of time in the queue, so this shows nothing")
    return f"{cut} ran out of time before they began"


def a_mistake_that_waits(server):
    c, other, cut = server.client(timeout=120), server.client(timeout=120), 0
    # The second one can't even be read, so the engine keeps its refusal. The first is refused by whoever runs it.
    for ms, table in ((30, "Soon30"), (60, "Soon60"), (90, None)):
        before, id, got = times(c), uuid7(), []
        query = f"insert into {table} set n = 1" if table else "insert into Queue sett n = 1"
        slow = threading.Thread(target=lambda: got.append(other.send(body(SLOW, uuid7()))))
        slow.start()
        time.sleep(0.05)
        began = time.monotonic()
        status, answer = c.send(body(query, id, time_limit_ms=ms))
        took, was_going = time.monotonic() - began, slow.is_alive()
        slow.join()
        need(got[0][0] == 200 and times(c) == before + 1, f"the slow write got {got[0]}")
        error = json.loads(answer)["error"]
        need(error["code"] == "out_of_time" or took * 1000 < ms + 50, f"it had {ms} ms, and heard {error['code']} after {took * 1000:.0f} ms")
        if error["code"] == "out_of_time":
            need(not error["settled"] and not error["maybe_done"] and "If you sent this write before, that one may have worked" in error["message"], f"waiting for {ms} ms, it got {status} {error}")
            cut += was_going
        if table:
            c.ask(f"create table {table} (n int)")
        for _ in range(2):
            status, answer = c.send(body(query, id, time_limit_ms=100_000))
            if table and error["code"] == "out_of_time":
                need(status == 200, f"its refusal wasn't kept, and sent again it got {status} {answer[:300]}")
            else:
                need(status != 200 and json.loads(answer)["error"]["settled"], f"sent again, it got {status} {answer[:300]}")
        need(not table or c.value(f"select count(*) as n from {table}") == (error["code"] == "out_of_time"), "it didn't happen once")
    need(cut, "none ran out of time while it waited, so this shows nothing")
    return f"{cut} ran out of time before they were kept"


def cut_short(server):
    server.settings["stop_time_ms"] = 1
    server.stop()
    cut = 0
    try:
        for seconds in (0.02, 0.06, 0.1):
            server.start()
            before, id = times(server.client(timeout=120)), uuid7()
            s, was_going = start_and_leave(server, id, seconds)
            server.process.terminate()
            s.settimeout(60)
            try:
                got = s.recv(4000) if was_going else b""
            except OSError:
                got = b""
            need(server.process.wait(60) == 0, "the server didn't stop properly")
            s.close()
            if was_going and b" 200 " not in got[:20]:
                need(b'"settled":true' not in got, f"a stop became the write's final answer: {got}")
                cut += 1
            server.start()
            again(server.client(timeout=120), before, id)
            server.stop()
    finally:
        del server.settings["stop_time_ms"]
        server.start()
    need(cut, "none was cut short, so this shows nothing")
    return f"{cut} of 3 were cut short"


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


def never_ran(server):
    c = server.client()
    used = uuid7()
    need(c.send(body("insert into Queue set n = 1000", used))[0] == 200, "a plain write was refused")
    before, seen = c.value("select count(*) as n from Queue"), []
    write = "insert into Queue set n = 1001"
    for query, id, more, code in ((write + " and more", uuid7(), {}, None), (write, uuid7(), {"read_only": True}, "not_read_only"), ("insert into Nothing set n = 1", uuid7(), {}, "unknown_table"),
                                  (write, uuid7(int((time.time() + 3 * 86400) * 1000)), {}, "write_id_too_new"), (write, used, {}, "write_id_reused")):
        first = c.send(body(query, id, **more))
        error = json.loads(first[1])["error"]
        need(code in (None, error["code"]) and not error["maybe_done"], f"{query} {more} got {first}")
        need(c.send(body(query, id, **more)) == first, f"{query} {more} got another answer the second time")
        if error["settled"]:
            need(json.loads(c.send(body(write, id))[1]).get("error", {}).get("code") == "write_id_reused", f"after a final {error['code']}, its ID can be used for another write")
        need(c.value("select count(*) as n from Queue") == before, f"it was refused with {error['code']}, and changed something")
        seen.append(error["code"] + (" (final)" if error["settled"] else ""))
    need(any("final" in s for s in seen), "none was final, so this shows less than it should")
    return ", ".join(seen)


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
        c.ask("create table Slow (k int, n int); create table Other (m int); create table Once (n int unique); create table Queue (n int); create table Many (n int)")
        c.ask(";".join(f"insert into Slow set k = {k}, n = 0; insert into Other set m = {k}" for k in range(ROWS)))
        for name, check in (("out of time", out_of_time), ("before it ran", before_it_ran), ("client left", client_left), ("in the queue", in_the_queue), ("a mistake that waits", a_mistake_that_waits), ("stopped", stopped), ("cut short", cut_short),
                            ("refused", refused), ("never ran", never_ran), ("too old", too_old)):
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
