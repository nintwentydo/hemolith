"""Talks to the Blood program, one JSON line each way."""
import json
import subprocess


class Crashed(Exception):
    """The program stopped, which is always wrong: nothing that's sent can be allowed to stop it."""


UNITS = {"Close", "Start", "End", "Tidy", "Check", "Undo", "Settle"}


class Program:
    def __init__(self, command, layer, seed, log=None):
        self.process = subprocess.Popen([command, layer, str(seed)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
        self.log = log

    def ask(self, what, **said):
        line = json.dumps(what if what in UNITS else {what: said})
        if self.log:
            self.log.write(line + "\n")
        try:
            self.process.stdin.write(line.encode() + b"\n")
            self.process.stdin.flush()
            raw = self.process.stdout.readline()
        except BrokenPipeError:
            raw = b""
        if not raw:
            self.process.stdin.close()
            raise Crashed(f"{line[:300]} stopped the program: {self.process.stderr.read().decode()[-600:]}")
        answer = json.loads(raw)
        if isinstance(answer, str):
            return answer, {}
        (kind, found), = answer.items()
        return kind, found

    def close(self):
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        self.process.stdout.close()
        self.process.stderr.close()
        self.process.wait(20)
