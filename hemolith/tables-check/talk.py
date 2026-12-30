"""Talks to the Blood program, one JSON line each way."""
import json
import select
import subprocess


class Crashed(Exception):
    """The program stopped, or never answered. Both are always wrong: nothing that's sent can be allowed to do that."""


# A layer can say it can't do something yet. That's honest, but `check.py` doesn't pass until it's gone, unless it's told to.
NOT_BUILT = {"change_needs_every_row"}
UNITS = {"Close", "Start", "End", "Tidy", "Check", "Undo", "Settle", "Structure"}


class Program:
    def __init__(self, command, layer, seed, log=None, patience=120):
        """`patience` is how many seconds to wait for one answer."""
        self.command, self.layer, self.seed, self.patience, self.log = command, layer, seed, patience, log
        self.starts = 0
        self.start()

    def start(self):
        # Each start gets randomness of its own, as it would from a real machine.
        self.starts += 1
        self.process = subprocess.Popen([self.command, self.layer, str(self.seed * 1000 + self.starts)], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def restart(self):
        self.process.kill()
        self.close()
        self.start()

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
