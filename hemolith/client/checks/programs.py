"""Builds the stand-in and the Blood driver, and talks to a driver. The other checks use this."""

import json
import os
import queue
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import typed
from client import build as build_stand_in_from

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[2]
STUB = [sys.executable, str(HERE / "stub_driver.py")]

# The client only sends something as a read if it starts with `select`, and the stand-in doesn't know that word yet.
# Delete this and `patched` once `stand_in.blood` skips it by itself.
SKIPS_SELECT = ('let words = request.query.split(" ")',
                'let from: u64 = if request.query.starts_with("select ") { 7 } else { 0 }\n        let asked = request.query[from..request.query.len()].clone()\n        let words = asked.split(" ")')


def patched(into):
    """The workspace to build the stand-in from: this one, or a copy with the change above."""
    source = Path("hemolith/server/stand_in/stand_in.blood")
    text = (WORKSPACE / source).read_text()
    if "select " in text:
        return WORKSPACE
    before, after = SKIPS_SELECT
    if text.count(before) != 1:
        raise SystemExit("The stand-in has changed, so SKIPS_SELECT in programs.py has to change too")
    copy = into / "workspace"
    shutil.copytree(WORKSPACE, copy, ignore=shutil.ignore_patterns(".git", ".blood"))
    (copy / source).write_text(text.replace(before, after))
    return copy


def build_stand_in(into):
    into = Path(into)
    return build_stand_in_from(patched(into), into)


def build_driver(into):
    if not (WORKSPACE / "hemolith/client/driver").is_dir():
        raise SystemExit("hemolith/client/driver isn't here yet. Use --driver stub to try the checks without it.")
    program = Path(into) / "driver"
    made = subprocess.run(["blood", "--db", str(Path(into) / "driver-db"), "build", "--release", "hemolith/client/driver", "-o", str(program)],
                          cwd=WORKSPACE, capture_output=True, text=True, timeout=600)
    if made.returncode:
        raise SystemExit(f"The driver didn't build:\n{made.stdout}{made.stderr}")
    return program


def add_arguments(parser):
    parser.add_argument("--stand-in", metavar="PROGRAM", help="a stand-in that's already built")
    parser.add_argument("--driver", metavar="COMMAND", help="a driver that's already built, or `stub` for the one written in Python")


@contextmanager
def ready(options):
    """The stand-in, the command for the driver, and a folder to run them in, which is in /tmp.

    On a busy disk, a program can wait seconds for its own code to load, or to write a line to its log. That would
    look like a slow client. Building needs more room, so that happens in CHECK_FOLDER.
    """
    with tempfile.TemporaryDirectory(prefix="hemolith-client-check-") as folder:
        with tempfile.TemporaryDirectory(prefix="hemolith-client-build-", dir=os.environ.pop("CHECK_FOLDER", None)) as built:
            stand_in = shutil.copy(options.stand_in or build_stand_in(built), Path(folder) / "stand_in")
            command = STUB
            if options.driver != "stub":
                command = shlex.split(options.driver) if options.driver else [str(build_driver(built))]
                command = [shutil.copy(command[0], Path(folder) / "driver"), *command[1:]]
        yield stand_in, command, folder


class Stopped(Exception):
    """The driver ended, or stopped answering."""


class Said:
    """One line from the driver, with how long it took."""

    def __init__(self, line, seconds):
        self.line, self.seconds = line, seconds
        parts = typed.members_of(line)
        self.answer_text = parts.pop("answer", None)
        for name in ("outcome", "code", "message", "write_id", "tries", "rows_before", "id"):
            setattr(self, name, json.loads(parts[name]) if name in parts else None)

    @property
    def answer(self):
        return typed.read_answer(self.answer_text) if self.answer_text is not None else None

    def __repr__(self):
        return self.line if len(self.line) < 400 else self.line[:400] + "…"


class Driver:
    """A driver that's running. Several threads can `ask` at once, up to its `threads` setting."""

    def __init__(self, command, address, user, password, folder, **settings):
        self.password_file = Path(folder) / f"password-{os.getpid()}-{id(self)}"
        self.password_file.touch(mode=0o600)
        self.password_file.write_text(password)
        self.errors = open(Path(folder) / f"errors-{os.getpid()}-{id(self)}", "w+b")
        self.command = [*command, address, user, str(self.password_file), *(f"{k}={v}" for k, v in settings.items())]
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors)
        self.lock, self.waiting, self.last = threading.Lock(), {}, 0
        threading.Thread(target=self.listen, daemon=True).start()

    def listen(self):
        for line in self.process.stdout:
            now = time.monotonic()
            try:
                said = json.loads(line)["id"]
            except (ValueError, KeyError, TypeError):
                said = None
            with self.lock:
                found = self.waiting.pop(said, None)
            if found:
                found.put((line, now))
        with self.lock:
            left, self.waiting = self.waiting, {}
        for one in left.values():
            one.put(None)

    def ask(self, do, request, timeout=60):
        """Sends a request, given as JSON text, and waits for what became of it."""
        answer = queue.Queue()
        with self.lock:
            self.last += 1
            number = self.last
            self.waiting[number] = answer
            started = time.monotonic()
            try:
                self.process.stdin.write(f'{{"id":{number},"do":"{do}","request":{request}}}\n'.encode())
                self.process.stdin.flush()
            except OSError:
                raise Stopped(self.why()) from None
        try:
            found = answer.get(timeout=timeout)
        except queue.Empty:
            raise Stopped(f"The driver said nothing for {timeout} seconds about {request[:200]}") from None
        if found is None:
            raise Stopped(self.why())
        try:
            return Said(found[0].decode(), found[1] - started)
        except ValueError as e:
            raise Stopped(f"The driver's line can't be read, because {e}: {found[0][:300]!r}") from None

    def why(self):
        time.sleep(0.05)
        self.errors.seek(0)
        return f"The driver stopped with {self.process.poll()}: {self.errors.read()[-1000:].decode(errors='replace')}"

    def close(self):
        """Lets it finish, and gives its exit code."""
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            code = self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            code = self.process.wait()
        self.password_file.unlink(missing_ok=True)
        self.errors.close()
        return code
