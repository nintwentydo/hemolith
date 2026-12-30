"""How the runner talks to a program. Comparing answers happens somewhere else.

Another way to talk, such as HTTP, needs a class with the same open, ask, dump and close. `process` is None
while nothing is running, which is also how the runner knows a reply went wrong.
"""
import atexit
import json
import os
import queue
import shlex
import signal
import subprocess
import tempfile
import threading

from conformance.compare import read_json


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
        self.lines = queue.Queue()
        self.listener = threading.Thread(target=self.listen, args=(self.process.stdout, self.lines), daemon=True)
        self.listener.start()
        self.speaker = None

    # A pipe can wait for ever, both ways. So these two run beside the runner, which only waits for its timeout.

    @staticmethod
    def listen(pipe, lines):
        for line in pipe:
            lines.put(line)
        lines.put(None)

    @staticmethod
    def say(pipe, line):
        try:
            pipe.write(line)
            pipe.flush()
        except (OSError, ValueError):
            pass    # It has stopped. The missing reply says so.

    def send(self, message):
        return self.read(self.exchange(message))

    def exchange(self, message):
        """Writes one line and gives the line that comes back, as it is."""
        if self.process is None:
            self.start()
        if not self.lines.empty() and self.lines.queue[0] is not None:
            self.fail(f"The program wrote a line nobody asked for: {self.lines.get()[:200]!r}.")
        self.speaker = threading.Thread(target=self.say, args=(self.process.stdin, json.dumps(message).encode() + b"\n"), daemon=True)
        self.speaker.start()
        try:
            line = self.lines.get(timeout=self.timeout)
        except queue.Empty:
            self.fail(f"The program didn't reply within {self.timeout:g} seconds.")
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
        self.errors.seek(0)
        said = self.errors.read().decode(errors="replace").strip()
        self.errors.close()
        return said[-2000:]

    def end(self):
        process, self.process = self.process, None
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass    # Nothing is left of it.
        process.wait()
        # Something it started in yet another session can still hold a pipe open. Closing a pipe that's in use waits as
        # well, so that one stays with its thread, and both go when the runner does.
        for thread, pipe in ((self.listener, process.stdout), (self.speaker, process.stdin)):
            if self.finished(thread, 1):
                self.shut(pipe)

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
        said = self.stop()
        extra = self.lines.get() if not self.lines.empty() else None
        if extra is not None:
            why = f"The program wrote a line nobody asked for: {extra[:200]!r}."
        if why:
            raise Trouble(why + (f"\nIt said this on standard error:\n{said}" if said else ""))
