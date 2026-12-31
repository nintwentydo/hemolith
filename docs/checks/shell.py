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
TO_FAIL = 0.5  # seconds that something in the background gets to fail, if no server answers before that

# What the shell says on file 9 while a block runs. Everything ends in a zero byte, because a command can have any other in it.
#   failed CODE CODES COMMAND   a command failed. CODES has one for each part of its pipe.
#   next                        a statement is over. A chain such as `a && b && c` fails without a word, so its code is looked at here.
#   done
LISTEN = r"""
set -E -T -o pipefail
__last=
trap '[ "${FUNCNAME[0]}" = __after ] || case $BASH_COMMAND in *__after*) ;; *) __last=$BASH_COMMAND ;; esac' DEBUG
trap '__codes="$? ${PIPESTATUS[*]}"; case $BASH_COMMAND in *__after*|". "*) ;; *) printf "failed\t%s\t%s\t%s\0" "${__codes%% *}" "${__codes#* }" "$BASH_COMMAND" >&9 ;; esac' ERR
__after() {
  __after_code=$1
  [ "$1" = 0 ] || [ -z "$__last" ] || printf 'failed\t%s\t%s\t%s\0' "$1" "$2" "$__last" >&9
  printf 'next\0' >&9
  __last=
  return $__after_code
}
"""
AFTER = '__after "$?" "${PIPESTATUS[*]}"\n'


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


def is_open(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return port is not None and s.connect_ex(("127.0.0.1", int(port))) == 0


def is_meant(code, codes, command, block):
    """Whether a failure is what the block is after: it stopped something itself, or read only the start of what a command prints."""
    if re.search(r"\bkill\b", block) and command.startswith("wait") and int(code) in (128 + signal.SIGKILL, 128 + signal.SIGTERM):
        return True
    return " " in codes and set(codes.split()) <= {"0", str(128 + signal.SIGPIPE)}


def statements(block):
    """The statements of a block, each with the end of its last line, and what bash says if it can't read them."""
    found, part, wrong = [], "", ""
    for line in block.splitlines():
        part += line + "\n"
        if re.search(r"(\\|&&|\|)\s*$", line):
            continue  # It goes on, and bash only minds that sometimes.
        read = subprocess.run(["bash", "-n"], input=part, capture_output=True, text=True)
        wrong = read.stderr
        if not read.returncode and not wrong:
            found.append(part)
            part = ""
    return found, (wrong or "the last line goes on, and there's nothing after it") if part.strip() else ""


class Shell:
    def __init__(self, folder, program, port):
        """`port` is the one that 7654 stands for."""
        self.folder, self.program, self.ports, self.count = Path(folder), Path(program).resolve(), {USUAL_PORT: port}, 0
        home, tools = self.folder / "home", self.folder / "bin"
        spare = self.folder / "tmp"  # What a page leaves behind goes when the page's folder does.
        for folder in (home, tools, spare):
            folder.mkdir()
        (tools / "hemolith").symlink_to(self.program)
        self.control, theirs = os.pipe()
        env = {k: v for k, v in os.environ.items() if k not in ("PRIVATE_WORDS", "PASSWORD")}
        self.process = subprocess.Popen(["bash", "--norc", "--noprofile"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=home,
                                        env={**env, "HOME": str(home), "TMPDIR": str(spare), "PATH": f"{tools}:{env['PATH']}"}, pass_fds=[theirs], start_new_session=True, text=True)
        self.say(f"exec 9>&{theirs}{LISTEN}")
        os.close(theirs)

    def say(self, line):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def fill_in(self, block):
        """The block with the check's own program and ports in it."""
        block = BUILD.sub(lambda m: f"cp {shlex.quote(str(self.program))} {m[1]}", block)
        block = SERVE.sub(rf"serve \1 port={USUAL_PORT}", block)
        for port in PORT.findall(block):
            if int(port) > 65535:
                raise ValueError(f"there's no port {port}. The last one is 65535")
            self.ports.setdefault(port, None)
            self.ports[port] = self.ports[port] or free_port()
        return PORT.sub(lambda m: self.ports[m[0]], block)

    def run(self, block):
        self.count += 1
        script, out, err = (self.folder / f"{self.count}.{end}" for end in ("sh", "out", "err"))
        parts, wrong = statements(block)
        if wrong:
            return Ran("", wrong, [(2, "the whole block. Bash can't read it, so none of it ran")])
        script.write_text("".join(part + AFTER for part in parts))
        self.say(f". {shlex.quote(str(script))} > {shlex.quote(str(out))} 2> {shlex.quote(str(err))} < /dev/null; printf 'done\\0' >&9")
        failed, is_new = [], True
        for word, *rest in self.read_until_done():
            if word == "failed" and is_new and not is_meant(*rest, block):
                code, codes, command = rest
                failed.append((int(code), command + (f"  (the parts of its pipe gave {codes.replace(' ', ', ')})" if " " in codes else "")))
                is_new = False  # Whatever it's part of fails too, and that says nothing new.
            is_new = is_new or word == "next"
        return Ran(out.read_text(errors="replace"), err.read_text(errors="replace"), failed + self.failed_jobs("kill" in block))

    def failed_jobs(self, has_kill=False):
        """What went wrong in the background since the last look. A server that can't start takes a moment to say so."""
        until, listed = time.monotonic() + TO_FAIL, self.folder / "jobs"
        while True:
            self.say(f"jobs -l > {shlex.quote(str(listed))}; printf 'done\\0' >&9")
            self.read_until_done()
            jobs = [re.match(r"\[\d+\][+-]?\s+\d+ (.+?)(?:\s{2,}(.*))?$", line) for line in listed.read_text(errors="replace").split("\n")]
            jobs = [(job[1], job[2] or "") for job in jobs if job]
            failed = [(state, command) for state, command in jobs if not re.match(r"Running|Done|Stopped", state)]
            failed = [(state, command) for state, command in failed if not (has_kill and re.match(r"Killed|Terminated", state))]
            if failed or time.monotonic() > until or not any(state == "Running" for state, _ in jobs) or any(map(is_open, self.ports.values())):
                return [(state.removeprefix("Exit "), f"{command}  (in the background)") for state, command in failed]
            time.sleep(0.02)

    def read_until_done(self):
        """What the shell says up to `done`, as lists of words."""
        heard, until = b"", time.monotonic() + PATIENCE
        while not re.search(rb"(^|\0)done\0$", heard):
            left = until - time.monotonic()
            if left <= 0 or not select.select([self.control], [], [], left)[0]:
                raise TimeoutError(f"a sh block didn't finish within {PATIENCE} seconds")
            got = os.read(self.control, 65536)
            if not got:
                raise RuntimeError("the shell ended before its block did")
            heard += got
        return [said.split("\t", 3) for said in heard.decode(errors="replace").split("\0")[:-2]]

    def close(self):
        """Stops the shell and everything it started."""
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()
        os.close(self.control)
