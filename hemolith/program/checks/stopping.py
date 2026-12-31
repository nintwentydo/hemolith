#!/usr/bin/env python3
"""Stops real queries that would take hours: first because their client leaves, then because the server is told to stop.

    python3 hemolith/program/checks/stopping.py [--program HEMOLITH]

  client left    A read, a write and a write with an ID each end within a second of their client leaving. So does a write that waits
                 for its turn.
  told to stop   The same ones end within a second of the time that a stopping server gives them, and within a second of a second signal.
                 Each client hears that the server is stopping, and that nothing was changed. Only a write with an ID that still waits for
                 its turn hears that nobody knows, because nobody has looked yet whether an earlier copy of it was saved.

Nothing may have changed after any of them, and the ID of a write that was stopped can still be used.
"""

import argparse
import json
import re
import signal
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

from real import Real, build, uuid7

ROWS = 1500
# This looks at every three rows of a table together. That's 3 billion, and none of them can match, because one side is always odd.
NEVER = "not exists(Other as a where exists(Other as b where exists(Other as c where c.m * 2 = a.m * 2 + b.m * 2 + 1)))"
READ = f"select count(*) as c from Slow where {NEVER}"
WRITE = f"insert into Marks set n = 1; update Slow set n = n + 1 where {NEVER}"
# This machine can keep any program waiting for a while, so the best of a few tries has to be within the limit, and all of them within this.
TRIES, WITHIN, AT_MOST = 3, 1.0, 20.0


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def start(server, query, **more):
    """Sends a request, and gives back its connection without waiting for the answer."""
    c = server.client()
    sent = json.dumps({"database": "shop", "query": query, "time_limit_ms": 600_000, **more}).encode()
    s = socket.create_connection(("127.0.0.1", server.port), 60)
    s.sendall(b"POST /query HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: " + c.login.encode() + f"\r\nContent-Length: {len(sent)}\r\n\r\n".encode() + sent)
    return s


def wait_until(is_so, what, seconds=30):
    until = time.monotonic() + seconds
    while not is_so():
        need(time.monotonic() < until, what)
        time.sleep(0.005)


def running(server):
    """How many requests are running, from the line that SIGUSR1 asks for."""
    before = server.log().count("\nHeld: ")
    server.process.send_signal(signal.SIGUSR1)
    wait_until(lambda: server.log().count("\nHeld: ") > before, "the server didn't say what it holds")
    return int(re.findall(r"^Held: .* running=(\d+)$", server.log(), re.M)[-1])


def unchanged(server):
    c = server.client()
    ((low, high),) = c.ask("select min(n), max(n) from Slow")["rows"]
    marks = c.value("select count(*) as c from Marks")
    need((low, high, marks) == ("0", "0", "0") or (low, high, marks) == (0, 0, 0), f"something was changed: n is from {low} to {high}, and there are {marks} marks")


def runs_out_of_time(server, query, **more):
    status, got = server.client().send(json.dumps({"database": "shop", "query": query, "time_limit_ms": 300, **more}))
    error = json.loads(got).get("error")
    need(error and error["code"] == "out_of_time" and not error["settled"] and not error["maybe_done"], f"with 300 ms, {query[:20]!r} got {status} {got[:300]}")


def can_be_sent_again(server, id):
    """Its ID isn't used up. This one has no time to work, so it can't be told yes, but it mustn't be told a final no."""
    runs_out_of_time(server, WRITE, write_id=id)


def client_left(server):
    said = []
    for what, query, queued in (("a read", READ, False), ("a write", WRITE, False), ("a write with an ID", WRITE, False), ("a write in the queue", WRITE, True)):
        took = []
        for _ in range(TRIES):
            id = {"write_id": uuid7()} if "ID" in what else {}
            first = start(server, WRITE) if queued else None
            if queued:
                wait_until(lambda: running(server) == 1, "the first write never ran")
                time.sleep(0.2)
            s = start(server, query, **id)
            wait_until(lambda: running(server) == 1 + queued, f"{what} never ran")
            time.sleep(0.3)
            gone = server.log().count("code=client_left")
            began = time.monotonic()
            s.close()
            wait_until(lambda: server.log().count("code=client_left") > gone, f"{what} was still running {AT_MOST:.0f} s after its client left", AT_MOST)
            took.append(time.monotonic() - began)
            if queued:
                need(running(server) == 1, "the first write ended too")
                first.close()
                wait_until(lambda: running(server) == 0, "the first write went on")
            unchanged(server)
            if id:
                can_be_sent_again(server, id["write_id"])
        need(min(took) < WITHIN, f"{what} went on for {min(took):.2f} s at best after its client left")
        said.append(f"{what} {min(took) * 1000:.0f} ms")
    return ", ".join(said)


def told_to_stop(server):
    said = []
    server.stop()
    try:
        for how, limit_ms, signals in (("once its time was up", 500, 1), ("after a second signal", 60_000, 2)):
            took = []
            server.settings["stop_time_ms"] = limit_ms
            for _ in range(TRIES):
                server.start()
                id, late, got = uuid7(), uuid7(), {}
                # The writes change the same table, so the first one keeps the others waiting.
                asked = {
                    "a write with an ID": (WRITE, {"write_id": id}),
                    "a read": (READ, {}),
                    "a write that waits": (WRITE, {}),
                    "a write with an ID that waits": (WRITE, {"write_id": late}),
                }

                def listen(what, s):
                    try:
                        whole = b""
                        while piece := s.recv(65536):
                            whole += piece
                        got[what] = whole
                    except OSError as e:
                        got[what] = repr(e).encode()

                threads = []
                for what, (query, more) in asked.items():
                    threads.append(threading.Thread(target=listen, args=(what, start(server, query, **more))))
                    threads[-1].start()
                    wait_until(lambda: running(server) == len(threads), f"{what} never ran")
                    time.sleep(0.3)
                server.process.terminate()
                if signals == 2:
                    wait_until(lambda: "\nStopping\n" in server.log(), "it never began to stop")
                    time.sleep(0.2)
                    need(server.alive(), "it stopped at the first signal, with requests still running")
                    server.process.send_signal(signal.SIGINT)
                    began = time.monotonic()
                else:
                    began = time.monotonic() + limit_ms / 1000
                need(server.process.wait(AT_MOST) == 0, "the server didn't stop properly")
                took.append(time.monotonic() - began)
                for t in threads:
                    t.join(10)
                for what in asked:
                    # An answer that says that nobody knows is always a 500.
                    unsure = what == "a write with an ID that waits"
                    head, _, body = got.get(what, b"").partition(b"\r\n\r\n")
                    need(head.startswith(b"HTTP/1.1 500 " if unsure else b"HTTP/1.1 503 ") and body, f"{what} got {got.get(what)}")
                    error = json.loads(body)["error"]
                    need((error["code"], error["maybe_done"], error["settled"]) == ("stopping", unsure, False), f"{what} got {error}")
                server.start()
                unchanged(server)
                can_be_sent_again(server, id)
                can_be_sent_again(server, late)
                server.stop()
            need(min(took) < WITHIN, f"the server went on for {min(took):.2f} s at best, {how}")
            said.append(f"{min(took) * 1000:.0f} ms {how}")
    finally:
        del server.settings["stop_time_ms"]
        if server.alive():
            server.stop()
        server.start()
    return ", ".join(said)


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    given = options.parse_args()
    problems = 0
    # Without the limit on work, so that only a stop can end these.
    with Real(Path(given.program or build()), work=10**15) as server:
        server.start()
        c = server.client(timeout=120)
        c.ask("create table Slow (k int, n int); create table Other (m int); create table Marks (n int)")
        c.ask(";".join(f"insert into Slow set k = {k}, n = 0; insert into Other set m = {k}" for k in range(ROWS)))
        # Without this, a query that's refused or quick would look like one that was stopped.
        for query in (READ, WRITE):
            runs_out_of_time(server, query)
        for name, check in (("client left", client_left), ("told to stop", told_to_stop)):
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
    print("Every query that nobody waited for any more ended, and none of them changed anything.")


if __name__ == "__main__":
    main()
