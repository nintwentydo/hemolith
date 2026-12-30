"""The real server, for the checks in this folder. The client comes from the server's own checks."""

import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
sys.dont_write_bytecode = True
sys.path.insert(0, str(WORKSPACE / "hemolith/server/checks"))

import plug as plug_c  # noqa: E402
from client import Client, Incomplete, Refused  # noqa: E402  (this is where they live)

__all__ = ["Client", "Incomplete", "Refused", "Real", "build", "uuid7", "WORKSPACE"]

# Lines the server writes when nothing is wrong. Anything else is worth a look.
USUAL = re.compile(r"^(Listening on .*|Stopping|Stopped|Held: .*|\d{4}-\d\d-\d\dT\S+ request=.*|)$")


def uuid7(ms=None):
    ms = int(time.time() * 1000) if ms is None else ms
    n = ms << 80 | 7 << 76 | random.getrandbits(12) << 64 | 2 << 62 | random.getrandbits(62)
    text = f"{n:032x}"
    return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))


def build(source=WORKSPACE, into=None):
    into = Path(into or tempfile.mkdtemp(prefix="hemolith-built-", dir=os.environ.get("CHECK_FOLDER"))) / "server"
    made = subprocess.run(["blood", "--db", str(into.parent / "db"), "build", "hemolith.program.main", "--release", "-o", str(into)],
                          cwd=source, capture_output=True, text=True, timeout=600)
    if made.returncode:
        raise SystemExit(f"The server didn't build:\n{made.stdout}{made.stderr}")
    return into


class Real:
    """A server with a folder of its own, that can be stopped, killed and started again. Use it in a `with`."""

    def __init__(self, program, databases=("shop",), plug=False, slow=None, **settings):
        self.program, self.settings = Path(program).resolve(), settings
        self.folder = Path(tempfile.mkdtemp(prefix="hemolith-real-", dir=os.environ.get("CHECK_FOLDER")))
        self.data, self.process, self.starts = self.folder / "data", None, 0
        # With this, a kill can also take away what wasn't flushed, and `fail_flush` works. See plug.c.
        self.plug, self.sectors_lost = plug_c.build(self.folder) if plug or slow else None, 0
        self.slow = slow  # such as (2000, "databases/"), and then each flush in there takes 2 seconds longer
        made = self.command("setup", self.data, "ann")
        self.passwords = {"ann": made.stdout.strip()}
        for name in databases:
            self.command("create-database", self.data, name)

    def command(self, *words, works=True):
        ran = subprocess.run([self.program, *map(str, words)], capture_output=True, text=True, timeout=60)
        if works and ran.returncode:
            raise SystemExit(f"hemolith {' '.join(map(str, words))} failed: {ran.stderr}")
        return ran

    def begin(self):
        """Starts the process, and doesn't wait for it."""
        self.starts += 1
        self.log_path = self.folder / f"log{self.starts}"
        env = dict(os.environ)
        if self.slow:
            env.update(LD_PRELOAD=str(self.plug), PLUG_SLOW=f"{self.slow[0]} {self.data}/{self.slow[1]}")
        elif self.plug:
            env.update(LD_PRELOAD=str(self.plug), PLUG_JOURNAL=str(self.folder / "journal"), PLUG_FAIL=str(self.folder / "fail"))
        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen([self.program, "serve", self.data, "port=0", *(f"{k}={v}" for k, v in self.settings.items())],
                                            stdout=log, stderr=log, env=env)

    def start(self, timeout=60):
        self.begin()
        until = time.monotonic() + timeout
        while time.monotonic() < until and self.process.poll() is None:
            found = re.search(r"^Listening on .*:(\d+)$", self.log(), re.M)
            if found:
                self.port = int(found[1])
                return self
            time.sleep(0.005)
        raise SystemExit(f"The server didn't start:\n{self.log()}")

    def stop(self, how=signal.SIGTERM, timeout=60):
        self.process.send_signal(how)
        return self.process.wait(timeout)

    def pull_plug(self, rng):
        """Ends it as a power cut would: at once, and with any part of what it hadn't flushed gone."""
        self.stop(signal.SIGKILL)
        if self.plug:
            self.sectors_lost += plug_c.pull(self.folder / "journal", rng)

    def fail_flush(self, path, lose=False):
        """Makes the next flush of a file with this in its path fail, once."""
        ready = self.folder / "fail.new"
        ready.write_text(f"{path}\n{'lose' if lose else 'keep'}\n")
        ready.rename(self.folder / "fail")

    def flush_failed(self):
        return not (self.folder / "fail").exists()

    def log(self):
        return self.log_path.read_text(errors="replace")

    def odd_lines(self):
        """What the server said that it doesn't say on a good day."""
        return [line for line in self.log().split("\n")[:-1] if not USUAL.match(line)]

    def alive(self):
        return self.process.poll() is None

    def client(self, name="ann", timeout=30):
        return Client(self.port, name, self.passwords[name], timeout)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        shutil.rmtree(self.folder, ignore_errors=True)
