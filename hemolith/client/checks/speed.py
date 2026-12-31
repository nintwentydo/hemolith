#!/usr/bin/env python3
"""Measures how much time each client adds, against the release build of the stand-in.

    speed.py [--rounds N]

A bare socket sends the same bytes and only looks for the end of the reply, so its time is the server's and the
kernel's. What a client takes beyond that is its own. Nothing else can be running on the same processors, or the
numbers mean nothing.
"""

import argparse
import json
import socket
import statistics
import subprocess
import time
from pathlib import Path

import typed
from programs import STUB, add_arguments, ready
from proxy import length_of

from client import Server

SMALL, BIG = "select total", "select rows 100000"
EACH = 500          # Small requests of one kind before it's the next one's turn.


class Bare:
    """Sends bytes, and reads until the reply is whole. It doesn't look at what's in it."""

    def __init__(self, port, login):
        self.port, self.login = port, login
        self.socket = socket.create_connection(("127.0.0.1", port))
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def __call__(self, query):
        body = typed.request("shop", query)
        self.socket.sendall((f"POST /query HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: {self.login}\r\nContent-Type: application/json\r\n"
                             f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
        held = [self.socket.recv(1 << 20)]
        chunked = b"\r\nTransfer-Encoding: chunked" in held[0][:1_000]
        while not (held[-1].endswith(b"\r\n0\r\n\r\n") if chunked else length_of(b"".join(held)) is not None):
            held.append(self.socket.recv(1 << 20))
        return sum(map(len, held))


class Lines:
    """The driver, one line at a time, with nothing between it and the clock."""

    def __init__(self, command, port, password_file, **settings):
        self.process = subprocess.Popen([*command, f"127.0.0.1:{port}", "ann", str(password_file), *(f"{k}={v}" for k, v in settings.items())],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def __call__(self, query, do="read"):
        self.process.stdin.write(f'{{"id":1,"do":"{do}","request":{{"database":"shop","query":"{query}"}}}}\n'.encode())
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if do != "nothing" and b'"outcome":"worked"' not in line[:200]:
            raise SystemExit(f"The driver said {line[:300]}")
        return len(line)

    def close(self):
        self.process.stdin.close()
        self.process.wait(10)


def curl(port, login_file, query, times):
    """Seconds for each request, by curl's own clock, all on one connection. The password goes in a file, not in the process list."""
    one = (f'url = "http://127.0.0.1:{port}/query"\nheader = "Content-Type: application/json"\ndata = {json.dumps(json.dumps({"database": "shop", "query": query}))}\n'
           f'output = "/dev/null"\nwrite-out = "%{{http_code}} %{{num_connects}} %{{time_total}}\\n"\nsilent\n{login_file.read_text()}')
    made = subprocess.run(["curl", "-K", "-"], input="next\n".join([one] * times), capture_output=True, text=True, check=True)
    lines = [line.split() for line in made.stdout.split("\n") if line]
    if len(lines) != times or any(code != "200" for code, _, _ in lines) or sum(int(n) for _, n, _ in lines) != 1:
        raise SystemExit(f"curl didn't do what it should have: {made.stdout[:300]} {made.stderr[:300]}")
    return [float(seconds) for _, _, seconds in lines]


def timed(ask, *arguments):
    start = time.perf_counter()
    ask(*arguments)
    return time.perf_counter() - start


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    parser.add_argument("--rounds", type=int, default=10)
    options = parser.parse_args()
    with ready(options) as (stand_in, command, folder), Server(stand_in) as server:
        password, login_file = server.passwords["ann"], Path(folder) / "login"
        for path, text in ((Path(folder) / "password", password), (login_file, f'user = "ann:{password}"\n')):
            path.touch(mode=0o600)
            path.write_text(text)
        bare, python = Bare(server.port, typed.small.basic("ann", password)), typed.Typed(server.port, "ann", password, timeout=60)
        driver = Lines(command, server.port, Path(folder) / "password")
        name = "Python driver" if command == STUB else "Blood driver"
        small = {"bare socket": lambda q: timed(bare, q), "Python client": lambda q: timed(python.ask, q), name: lambda q: timed(driver, q), "an empty line": lambda q: timed(driver, q, "nothing")}
        took = {who: [] for who in [*small, "curl"]}
        for ask in small.values():
            for _ in range(200):
                ask(SMALL)
        for _ in range(options.rounds):
            for who, ask in small.items():
                took[who] += [ask(SMALL) for _ in range(EACH)]
            took["curl"] += curl(server.port, login_file, SMALL, EACH + 1)[1:]     # Without the first, which connects.
        base, line = statistics.median(took["bare socket"]), statistics.median(took["an empty line"])
        print(f"One small request on an open connection, {options.rounds * EACH:,} times each, in microseconds\n")
        print(f"{'':16}{'median':>9}{'95th':>9}{'added':>9}")
        for who, seconds in took.items():
            if who != "an empty line":
                middle, late = statistics.median(seconds), statistics.quantiles(seconds, n=20)[-1]
                added = middle - base - (line if who == name else 0)
                print(f"{who:16}{middle * 1e6:9.0f}{late * 1e6:9.0f}{added * 1e6:9.0f}")
        print(f"\nA line to the driver and back takes {line * 1e6:.0f} without a request, so that isn't in what it added.")

        def through(query):
            with python.open(query) as rows:
                return sum(1 for _ in rows)

        big = {"bare socket": lambda: timed(bare, BIG), "Python client": lambda: timed(through, BIG), f"{name}, read": lambda: timed(driver, BIG),
               f"{name}, by row": lambda: timed(driver, BIG, "read_each"), "curl": lambda: curl(server.port, login_file, BIG, 1)[0]}
        found = {who: [ask() for _ in range(max(3, options.rounds // 2))] for who, ask in big.items()}
        print(f"\n100,000 rows, {bare(BIG) / 1e6:.1f} MB, in milliseconds\n\n{'':24}{'median':>9}{'worst':>9}")
        for who, seconds in found.items():
            print(f"{who:24}{statistics.median(seconds) * 1e3:9.0f}{max(seconds) * 1e3:9.0f}")
        print("\nThe driver also writes every row out again, so its times are more than the library's own.")
        driver.close()


if __name__ == "__main__":
    main()
