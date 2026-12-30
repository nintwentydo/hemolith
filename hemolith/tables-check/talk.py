"""Talks to the Blood program, one JSON line each way."""
import json
import select
import subprocess


class Crashed(Exception):
    """The program stopped, or never answered. Both are always wrong: nothing that's sent can be allowed to do that."""


UNITS = {"Close", "Start", "End", "Tidy", "Check", "Undo", "Settle"}


class Program:
    def __init__(self, command, layer, seed, log=None, patience=120):
        """`patience` is how many seconds to wait for one answer."""
        self.patience = patience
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
            if not select.select([self.process.stdout], [], [], self.patience)[0]:
                self.process.kill()
                raise Crashed(f"{line[:300]} got no answer in {self.patience} seconds")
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
