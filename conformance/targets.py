"""How the runner talks to a program. Comparing answers happens somewhere else.

Another way to talk, such as HTTP, needs a class with the same open, ask, dump and close. `process` is None
while nothing is running, which is also how the runner knows a reply went wrong.
"""
import json
import queue
import shlex
import subprocess
import tempfile
import threading


class Trouble(Exception):
    """The program didn't reply properly."""


class Program:
    """A program that reads and writes JSON lines, as format.md describes."""

    def __init__(self, command, timeout=20):
        self.command, self.timeout, self.process = shlex.split(command), timeout, None

    def start(self):
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.errors)
        except OSError as error:
            raise Trouble(f"Couldn't start the program. {error}") from None
        self.lines = queue.Queue()
        self.listener = threading.Thread(target=self.listen, args=(self.process.stdout, self.lines), daemon=True)
        self.listener.start()

    @staticmethod
    def listen(pipe, lines):
        for line in pipe:
            lines.put(line)
        lines.put(None)

    def send(self, message):
        if self.process is None:
            self.start()
        if not self.lines.empty() and self.lines.queue[0] is not None:
            self.fail(f"The program wrote a line nobody asked for: {self.lines.get()[:200]!r}.")
        try:
            self.process.stdin.write(json.dumps(message).encode() + b"\n")
            self.process.stdin.flush()
        except OSError:
            pass    # It has stopped. The missing reply says so.
        try:
            line = self.lines.get(timeout=self.timeout)
        except queue.Empty:
            self.fail(f"The program didn't reply within {self.timeout:g} seconds.")
        if line is None:
            self.fail(f"The program stopped, with exit code {self.process.wait()}.")
        try:
            reply = json.loads(line, parse_constant=self.not_json, object_pairs_hook=self.once)
        except (ValueError, RecursionError):
            self.fail(f"The reply isn't JSON: {line[:200]!r}.")
        if not isinstance(reply, dict):
            self.fail(f"The reply isn't a JSON object: {line[:200]!r}.")
        error = reply.get("error")
        if error is not None and (len(reply) > 1 or not isinstance(error, dict) or not isinstance(error.get("code"), str)):
            self.fail(f"A refusal is an error with a code, and nothing beside it. This isn't: {line[:200]!r}.")
        return reply

    @staticmethod
    def once(pairs):
        if len(dict(pairs)) < len(pairs):
            raise ValueError("The same name is there twice.")
        return dict(pairs)

    @staticmethod
    def not_json(word):
        raise ValueError(word)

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
        process.kill()
        process.wait()
        self.listener.join()
        process.stdout.close()
        try:
            process.stdin.close()
        except OSError:
            pass    # It stopped with a line still on its way.

    def open(self, schema, rows):
        reply = self.send({"open": {"schema": schema, "rows": rows}})
        if reply != {"ok": True}:
            return reply if reply.get("error") else {"error": {"code": "bad_reply", "message": json.dumps(reply)[:300]}}
        return None

    def ask(self, text, params):
        return self.send({"ask": text, "params": params})

    def dump(self):
        reply = self.send({"dump": True})
        if not isinstance(reply.get("tables"), dict):
            self.fail(f"The dump has no tables: {json.dumps(reply)[:300]}.")
        return reply["tables"]

    def close(self):
        """Lets the program finish. Anything it still has to say is one line too many."""
        if self.process is None:
            return
        try:
            self.process.stdin.close()
            self.process.wait(timeout=self.timeout)
            extra = self.lines.get(timeout=self.timeout)
        except (OSError, subprocess.TimeoutExpired, queue.Empty):
            extra = None
        self.end()
        self.errors.close()
        if extra is not None:
            raise Trouble(f"The program wrote a line nobody asked for: {extra[:200]!r}.")
