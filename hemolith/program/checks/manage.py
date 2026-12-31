#!/usr/bin/env python3
"""Runs the checks of managing users, roles and databases against the real server, killing it whenever they ask for a restart.

    python3 hemolith/program/checks/manage.py [--program HEMOLITH] [--only WORDS]

The checks themselves are hemolith/server/checks/manage.py. That says what each one does.
"""

import argparse
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
from pathlib import Path

from real import WORKSPACE, Real, build

RESTART = """
import fcntl, os, signal, subprocess, sys, time, urllib.request
program, data, port, folder = sys.argv[1:]
pid = os.path.join(folder, "pid")
if os.path.exists(pid):
    old = int(open(pid).read())
    os.kill(old, signal.SIGKILL)
    # Its last thread still has the lock for a moment after the process looks dead.
    with open(os.path.join(data, "lock")) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
log = open(os.path.join(folder, "log"), "ab")
# As patient as the stand-in is for its slow checks. On a busy disk each change takes a while, and they come many at once.
new = subprocess.Popen([program, "serve", data, f"port={port}", "turn_wait_ms=20000"], stdout=log, stderr=log, start_new_session=True)
open(pid, "w").write(str(new.pid))
for _ in range(6000):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).read()
        sys.exit(0)
    except OSError:
        if new.poll() is not None:
            break
        time.sleep(0.005)
sys.exit("The server didn't start again: " + open(os.path.join(folder, "log")).read()[-500:])
"""


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--only", default="")
    given = options.parse_args()
    program = Path(given.program or build()).resolve()
    # Otherwise `timeout` or a plain `kill` would skip the `finally`, and leave the server running.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with Real(program, ()) as server:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        script = server.folder / "restart.py"
        script.write_text(RESTART)
        restart = [sys.executable, str(script), str(program), str(server.data), str(port), str(server.folder)]
        subprocess.run(restart, check=True)
        try:
            ran = subprocess.run([sys.executable, WORKSPACE / "hemolith/server/checks/manage.py", "--server", f"127.0.0.1:{port}", "--user", "ann",
                                  "--restart", shlex.join(restart), *(["--only", given.only] if given.only else [])],
                                 env={**os.environ, "HEMOLITH_PASSWORD": server.passwords["ann"]})
            try:
                os.kill(int((server.folder / "pid").read_text()), 0)
            except ProcessLookupError:
                sys.exit("PROBLEM  the server ended by itself. Its log ends with:\n" + (server.folder / "log").read_text(errors="replace")[-3000:])
        finally:
            subprocess.run(["pkill", "-9", "-f", f"^{re.escape(str(program))} serve {re.escape(str(server.data))} "])
        sys.exit(ran.returncode)


if __name__ == "__main__":
    main()
