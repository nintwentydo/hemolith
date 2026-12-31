"""One bash for one page, with a home folder of its own. Its blocks run in it one after the other, as someone would paste them."""

import os
import re
import select
import shlex
import signal
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

BUILD = re.compile(r"^blood build hemolith\.program\.main --release -o (\S+)$", re.M)
SERVE = re.compile(r"\bserve +(?!.*\bport=)([^\s&;|>]+)")
PORT = re.compile(r"(?<=\bport=)\d+|(?<=127\.0\.0\.1:)\d+|(?<=localhost:)\d+")
USUAL_PORT = "7654"
PATIENCE = 120  # seconds for one block


@dataclass
class Ran:
    printed: str
    complained: str
    failed: list  # (exit code, command) of each command that failed, apart from what the block stopped itself


def runs_a_server(blocks):
    """Whether a page's blocks start a server, so that its requests go there and not to the check's own."""
    return any(re.search(r"\bhemolith serve\b", block) for block in blocks)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return str(s.getsockname()[1])


class Shell:
    def __init__(self, folder, program, port):
        """`port` is the one that 7654 stands for."""
        self.folder, self.program, self.ports, self.count = Path(folder), Path(program).resolve(), {USUAL_PORT: port}, 0
        home, tools = self.folder / "home", self.folder / "bin"
        home.mkdir()
        tools.mkdir()
        (tools / "hemolith").symlink_to(self.program)
        self.control, theirs = os.pipe()
        env = {k: v for k, v in os.environ.items() if k not in ("PRIVATE_WORDS", "PASSWORD")}
        self.process = subprocess.Popen(["bash", "--norc", "--noprofile"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=home,
                                        env={**env, "HOME": str(home), "PATH": f"{tools}:{env['PATH']}"}, pass_fds=[theirs], start_new_session=True, text=True)
        # A command that fails says so on a line of its own, wherever in the block it is.
        self.say(f"exec 9>&{theirs}; trap 'printf \"failed %s %q\\n\" \"$?\" \"$BASH_COMMAND\" >&9' ERR")
        os.close(theirs)

    def say(self, line):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def fill_in(self, block):
        """The block with the check's own program and ports in it."""
        block = BUILD.sub(lambda m: f"cp {shlex.quote(str(self.program))} {m[1]}", block)
        block = SERVE.sub(rf"serve \1 port={USUAL_PORT}", block)
        for port in PORT.findall(block):
            self.ports.setdefault(port, None)
            self.ports[port] = self.ports[port] or free_port()
        return PORT.sub(lambda m: self.ports[m[0]], block)

    def run(self, block):
        self.count += 1
        script, out, err = (self.folder / f"{self.count}.{end}" for end in ("sh", "out", "err"))
        script.write_text(block)
        self.say(f". {shlex.quote(str(script))} > {shlex.quote(str(out))} 2> {shlex.quote(str(err))} < /dev/null; echo done >&9")
        lines = self.read_until_done()
        failed = [(int(code), shlex.split(said)[0]) for code, said in re.findall(r"^failed (\d+) (.*)$", lines, re.M)]
        # The whole block fails if its last command does, and that has been said already.
        failed = [(code, said) for code, said in failed if not said.startswith(f". {script}")]
        if re.search(r"\bkill\b", block):
            failed = [(code, said) for code, said in failed if code not in (128 + signal.SIGKILL, 128 + signal.SIGTERM)]
        return Ran(out.read_text(errors="replace"), err.read_text(errors="replace"), failed)

    def read_until_done(self):
        heard, until = b"", time.monotonic() + PATIENCE
        while not re.search(rb"^done$", heard, re.M):
            left = until - time.monotonic()
            if left <= 0 or not select.select([self.control], [], [], left)[0]:
                raise TimeoutError(f"a sh block didn't finish within {PATIENCE} seconds")
            got = os.read(self.control, 65536)
            if not got:
                raise RuntimeError("the shell ended before its block did")
            heard += got
        return heard.decode(errors="replace")

    def close(self):
        """Stops the shell and everything it started."""
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()
        os.close(self.control)
