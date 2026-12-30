#!/usr/bin/env python3
"""How fast the server is, so that a later change can be compared with an earlier one.

    python3 hemolith/server/checks/speed.py [--program STAND_IN]

It prints requests a second, and the processor time that the server used for each one. Compare the processor
time first, because it changes least when the machine is busy or the client is slow. Nothing here can fail for being slow:
run it before and after a change, on the same machine.

The server gets half of the processors this may use, and the clients get the rest.
"""

import argparse
import json
import multiprocessing
import os
import socket
import statistics
import time

from client import Server, basic, build

ROUNDS = 3
SECONDS = 1.0
CONNECTIONS = (1, 8, 32)
ROWS = 100_000


def request(login, query, parameters=None):
    body = json.dumps({"database": "shop", "query": query, "parameters": parameters or {}}).encode()
    return (f"POST /query HTTP/1.1\r\nHost: localhost\r\nAuthorization: {login}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n").encode() + body


def one_answer(s):
    """Reads one whole answer that has a length."""
    got = s.recv(65536)
    while b"\r\n\r\n" not in got:
        got += s.recv(65536)
    head, body = got.split(b"\r\n\r\n", 1)
    length = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
    while len(body) < length:
        body += s.recv(65536)
    if not head.startswith(b"HTTP/1.1 200 ") or not body.endswith(b'"complete":true}'):
        raise SystemExit(f"A bad answer: {head} {body[:200]}")


def ask_for_a_while(port, sent, ready, go, seconds, out):
    """One connection, in a process of its own. Gives back how long each request took."""
    with socket.create_connection(("127.0.0.1", port)) as s:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.sendall(sent)
        one_answer(s)
        ready.release()
        go.wait()
        took, until = [], time.perf_counter() + seconds
        while (started := time.perf_counter()) < until:
            s.sendall(sent)
            one_answer(s)
            took.append(time.perf_counter() - started)
    out.put(took)


def processor_time(server):
    """Seconds of processor time that all of the server's threads have used."""
    fields = open(f"/proc/{server.process.pid}/stat").read().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def small_questions(server, sent, connections):
    """Requests a second, microseconds of processor time each, and the middle and the slowest 1% in microseconds."""
    ready, go, out = multiprocessing.Semaphore(0), multiprocessing.Event(), multiprocessing.Queue()
    clients = [multiprocessing.Process(target=ask_for_a_while, args=(server.port, sent, ready, go, SECONDS, out)) for _ in range(connections)]
    for c in clients:
        c.start()
    for _ in clients:
        if not ready.acquire(timeout=20):
            raise SystemExit("A client didn't start")
    before, started = processor_time(server), time.perf_counter()
    go.set()
    took = sorted(t for _ in clients for t in out.get(timeout=30))
    lasted, used = time.perf_counter() - started, processor_time(server) - before
    for c in clients:
        c.join()
    return len(took) / lasted, used / len(took) * 1e6, took[len(took) // 2] * 1e6, took[len(took) * 99 // 100] * 1e6


def many_rows(server):
    """Rows a second, and microseconds of processor time for each."""
    c = server.client(timeout=60)
    c.ask("who")
    before, started = processor_time(server), time.perf_counter()
    status, body = c.send(json.dumps({"database": "shop", "query": f"rows {ROWS}"}))
    lasted, used = time.perf_counter() - started, processor_time(server) - before
    if status != 200 or not body.endswith(b'"complete":true}'):
        raise SystemExit(f"A bad answer: {status} {body[-200:]}")
    return ROWS / lasted, used / ROWS * 1e6, len(body)


def main():
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--program", help="a stand-in that's already built. Without it, this builds one.")
    program = options.parse_args().program or build()
    allowed = sorted(os.sched_getaffinity(0))
    half = max(1, len(allowed) // 2)
    for_server = ",".join(map(str, allowed[:half]))
    with Server(program, before=["taskset", "-c", for_server]) as server:
        os.sched_setaffinity(0, allowed[half:] or allowed)
        sent = request(basic("ann", server.passwords["ann"]), "echo", {"n": 5})
        # Each round measures everything once, so that a change in the machine's speed reaches all of them.
        rounds = [([small_questions(server, sent, n) for n in CONNECTIONS], many_rows(server)) for _ in range(ROUNDS)]
    print(f"The server had {half} processors. The middle of {ROUNDS} rounds:\n")
    print("| A small question | Requests a second | Processor time each | Middle | Slowest 1% |")
    print("| --- | --- | --- | --- | --- |")
    for i, n in enumerate(CONNECTIONS):
        speed, used, middle, slow = (statistics.median(values) for values in zip(*(r[0][i] for r in rounds)))
        print(f"| {n} connection{'s' if n > 1 else ''} | {speed:,.0f} | {used:.0f} µs | {middle:.0f} µs | {slow:.0f} µs |")
    speed, used, size = (statistics.median(values) for values in zip(*(r[1] for r in rounds)))
    print(f"\n{ROWS:,} rows in one answer of {size / 1e6:.1f} MB: {speed:,.0f} rows a second, {used:.2f} µs of processor time each")


if __name__ == "__main__":
    main()
