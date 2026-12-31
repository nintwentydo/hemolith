"""How the runner talks to a program. Comparing answers happens somewhere else.

Another way to talk, such as HTTP, needs a class with the same open, ask, dump and close. `process` is None
while nothing is running, which is also how the runner knows a reply went wrong.
"""
import atexit
import json
import os
import select
import shlex
import signal
import subprocess
import tempfile
import threading
import time

from conformance.compare import read_json


LATE = ("didn't reply within", "kept running for")      # what Trouble says if time ran out


class Trouble(Exception):
    """The program didn't reply properly."""


class Program:
    """A program that reads and writes JSON lines, as format.md describes."""

    def __init__(self, command, timeout=20):
        self.command, self.timeout, self.process = shlex.split(command), timeout, None
        atexit.register(self.stop)      # Ctrl-C only reaches the runner.

    def start(self):
        self.errors = tempfile.TemporaryFile()
        try:
            # In a session of its own, so stopping it also stops anything it started.
            self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.errors, start_new_session=True)
        except OSError as error:
            raise Trouble(f"Couldn't start the program. {error}") from None
        self.heard = b""        # what the program wrote after its last reply
        self.speaker = None

    # A pipe can wait for ever, both ways. So `say` runs beside the runner, and `hear` only waits as long as it's told.

    @staticmethod
    def say(pipe, line):
        try:
            pipe.write(line)
            pipe.flush()
        except (OSError, ValueError):
            pass    # It has stopped. The missing reply says so.

    def hear(self, seconds):
        """The next bytes from the program. None means it wrote nothing in time, and b"" that nothing more can come."""
        pipe = self.process.stdout
        return os.read(pipe.fileno(), 2**16) if select.select([pipe], [], [], seconds)[0] else None

    def line(self):
        """The next line, or None if the program's output ended first."""
        parts, end = [b""], time.monotonic() + self.timeout
        while b"\n" not in parts[-1]:
            left = end - time.monotonic()
            more = self.hear(left) if left > 0 else None
            if more is None:
                self.fail(f"The program didn't reply within {self.timeout:g} seconds.")
            if not more:
                return None
            parts.append(more)
        line, _, self.heard = b"".join(parts).partition(b"\n")
        return line

    def unasked(self):
        """What's wrong if the program wrote more than its replies, whole line or not. Once it has stopped, everything it
        wrote is waiting to be read, even if something it started still holds its output open."""
        extra = self.heard or self.hear(0)
        return f"The program wrote something nobody asked for: {extra[:200]!r}." if extra else None

    def send(self, message):
        return self.read(self.exchange(message))

    def exchange(self, message):
        """Writes one line and gives the line that comes back, as it is."""
        if self.process is None:
            self.start()
        extra = self.unasked()
        if extra:
            self.fail(extra)
        self.speaker = threading.Thread(target=self.say, args=(self.process.stdin, json.dumps(message).encode() + b"\n"), daemon=True)
        self.speaker.start()
        line = self.line()
        if line is None:
            try:
                code = self.process.wait(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self.fail("The program closed its output and kept running.")
            self.fail(f"The program stopped, with exit code {code}.")
        return line

    def read(self, line):
        """A reply that format.md allows. Anything else stops the program."""
        try:
            reply = read_json(line.decode())
        except (ValueError, RecursionError) as error:
            self.fail(f"Can't read the reply as JSON in UTF-8, because {error}. It was {line[:200]!r}.")
        if not isinstance(reply, dict):
            self.fail(f"The reply isn't a JSON object: {line[:200]!r}.")
        if "error" in reply:
            error = reply["error"]
            if (len(reply) > 1 or not isinstance(error, dict) or not isinstance(error.get("code"), str)
                    or not isinstance(error.get("message", ""), str)):
                self.fail("A refusal is an error with a code, perhaps a message in words, and nothing beside it. "
                          f"This isn't: {line[:200]!r}.")
        return reply

    def fail(self, why):
        """Stops the program, so the next question starts a fresh one."""
        said = self.stop()
        raise Trouble(why + (f"\nIt said this on standard error:\n{said}" if said else ""))

    def stop(self):
        if self.process is None:
            return ""
        self.end()
        self.errors.seek(max(self.errors.seek(0, os.SEEK_END) - 8000, 0))      # A program can write gigabytes here.
        said = self.errors.read(8000).decode(errors="replace").strip()
        self.errors.close()
        return said[-2000:]

    def end(self):
        process, self.process = self.process, None
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass    # Nothing is left of it.
        process.wait()
        self.shut(process.stdout)
        # Something it started in yet another session can still hold its input open. Closing a pipe that's in use waits as
        # well, so that one stays with its thread, and both go when the runner does.
        if self.finished(self.speaker, 1):
            self.shut(process.stdin)

    @staticmethod
    def finished(thread, seconds):
        if thread:
            thread.join(timeout=seconds)
        return not (thread and thread.is_alive())

    @staticmethod
    def shut(pipe):
        try:
            pipe.close()
        except OSError:
            pass    # It stopped with a line still on its way.

    def open(self, schema, rows):
        reply = self.send({"open": {"schema": schema, "rows": rows}})
        if set(reply) != {"ok"} or reply["ok"] is not True:
            return reply if "error" in reply else {"error": {"code": "bad_reply", "message": json.dumps(reply)[:300]}}
        return None

    def ask(self, text, params):
        reply = self.send({"ask": text, "params": params})
        self.only(reply, "columns", "rows", "changed", "error")
        return reply

    def only(self, reply, *names):
        extra = sorted(set(reply) - set(names))
        if extra:
            self.fail(f"The reply has something format.md doesn't mention: {', '.join(extra)}.")

    def dump(self):
        reply = self.send({"dump": True})
        if not isinstance(reply.get("tables"), dict):
            self.fail(f"The dump has no tables: {json.dumps(reply)[:300]}.")
        self.only(reply, "tables")
        return reply["tables"]

    def close(self):
        """Lets the program finish. It has to stop by itself, with exit code 0 and nothing more to say."""
        if self.process is None:
            return
        why, process = None, self.process
        if self.finished(self.speaker, self.timeout):
            self.shut(process.stdin)
        try:
            code = process.wait(timeout=self.timeout)
            if code:
                why = f"The program stopped with exit code {code} after its last reply."
        except subprocess.TimeoutExpired:
            why = f"The program kept running for {self.timeout:g} seconds after its input closed."
        why = self.unasked() or why
        said = self.stop()
        if why:
            raise Trouble(why + (f"\nIt said this on standard error:\n{said}" if said else ""))
