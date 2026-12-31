"""One bash for one page, with a home folder of its own. Its blocks run in it one after the other, as someone would paste them."""

import errno
import os
import random
import re
import select
import shlex
import signal
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

BUILD = re.compile(r"^blood build hemolith\.program\.main --release -o (\S+)(?= &&$|$)", re.M)
BUILD_TOOL = re.compile(r"^blood build --release hemolith/cli -o (\S+)(?= &&$|$)", re.M)
SERVE = re.compile(r"\bserve +(?!.*\bport=)([^\s&;|>]+)")
PORT = re.compile(r"(?<=\bport=)\d+|(?<=127\.0\.0\.1:)\d+|(?<=localhost:)\d+")
USUAL_PORT = "7654"
GIVEN = set()  # the ports that other pages have
PATIENCE = 120  # seconds for one block
TO_FAIL = 0.5  # seconds that something in the background gets to fail, if no server answers before that
# All that a page gets of whoever runs the check. With their other variables, an `rm -r "$TRIAL"` could find a folder of theirs.
FROM_CALLER = re.compile(r"PATH|TERM|LANG|LC_\w+")
# What a block can't have in it, apart from in quotes, and why. Each one would hide a failure or leave something running.
REFUSED = [
    (r"\bset\s+(?:-\w+\s+)*-\w*m|\bset\s+-o\s+monitor|\b(?:setsid|disown)\b", "what it starts could go on after the check, because of set -m, setsid or disown"),
    (r"(?:^|[;&|({]|\bthen\b|\bdo\b)\s*wait\s*(?=$|[;&|)}])", "`wait` by itself hides it when something in the background fails. Write wait $!"),
    (r"\btrap\b[^\n;]*\b(?:ERR|DEBUG)\b", "the check needs the ERR and DEBUG traps itself"),
]

# What the shell says on file 9 while a block runs. Everything ends in a zero byte, because a command can have any other in it.
#   failed CODE CODES COMMAND   a command failed. CODES has one for each part of its pipe.
#   next                        a statement is over. A chain such as `a && b && c` fails without a word, so its code is looked at here.
#   done
# With -u, a variable that nothing has set stops everything, so `rm -r "$TRIAL"/*` never becomes `rm -r /*`.
LISTEN = r"""
set -E -T -u -o pipefail
__last=
trap '[ "${FUNCNAME[0]-}" = __after ] || case $BASH_COMMAND in *__after*) ;; *) __last=$BASH_COMMAND ;; esac' DEBUG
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
    refused: str = ""  # why none of it ran


def runs_a_server(blocks):
    """Whether a page's blocks start a server, so that its requests go there and not to the check's own."""
    return any(re.search(r"\bhemolith serve\b", block) for block in blocks)


def free_port():
    """A port that nobody has, and that Linux doesn't give out by itself. Otherwise another server can get it before the page's own one
    starts, and then that one answers the page."""
    while True:
        port = random.randrange(20000, 32768)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError as e:
                if e.errno != errno.EADDRINUSE:
                    raise
                continue
        if port not in GIVEN:
            GIVEN.add(port)
            return str(port)


def is_open(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return port is not None and s.connect_ex(("127.0.0.1", int(port))) == 0


def is_meant(code, codes, command, block):
    """Whether a failure is what the block is after: it stopped something itself, or read only the start of what a command prints."""
    if re.search(r"\bkill\b", block) and command.startswith("wait") and int(code) in (128 + signal.SIGKILL, 128 + signal.SIGTERM):
        return True
    return " " in codes and set(codes.split()) <= {"0", str(128 + signal.SIGPIPE)}


def environment(**ours):
    return {name: value for name, value in os.environ.items() if FROM_CALLER.fullmatch(name)} | ours


def statements(block):
    """The statements of a block, each with the end of its last line, and why bash can't read them."""
    found, part, wrong = [], "", ""
    for line in block.splitlines():
        part += line + "\n"
        if re.search(r"(\\|&&|\|)\s*$", line):
            continue  # It goes on, and bash only minds that sometimes.
        read = subprocess.run(["bash", "-n"], input=part, capture_output=True, text=True, env=environment())
        wrong = read.stderr
        if not read.returncode and not wrong:
            found.append(part)
            part = ""
    return found, (wrong or "the last line goes on, and there's nothing after it") if part.strip() else ""


def without_text(statement):
    """A statement with nothing in its quotes, its `<<END` texts or its comments, and each command on one line."""
    text = re.sub(r"(?<!<)<<(?!<)-?\s*(['\"]?)(\w+)\1([^\n]*)\n(?:.*\n)*?\s*\2$", r"\3", statement, flags=re.M)
    text = re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"|(?<!\S)#[^\n]*", lambda m: "" if m[0][0] == "#" else "''", text)
    return re.sub(r"\\\n|(?<=[&|])\s*\n", " ", text)


def why_refused(parts):
    """Why a block can't be run, or None. Nothing here is wrong in bash, but a page can always say it in a way that the check can follow."""
    for text in map(without_text, parts):
        for pattern, why in REFUSED:
            if re.search(pattern, text, re.M):
                return why
        commands = [command.strip() for command in re.split(r"[;\n]", text) if command.strip()]
        for command, after in zip(commands, commands[1:]):
            # If the first part of `a && b; c` fails, bash goes on to c and nobody hears of it.
            if re.search(r"&&(?!.*\|\|)", command) and not re.match(r"(then|do|fi)\b|[})]", after):
                return f"it hides it when the first part of this fails: {command}; {after}. Put them on lines of their own, outside anything else"
    return None


class Shell:
    tool = None  # hemolith-cli, for a page that shows it

    def __init__(self, folder, program, port):
        """`port` is the one that 7654 stands for."""
        self.folder, self.program, self.ports, self.count = Path(folder), Path(program).resolve(), {USUAL_PORT: port}, 0
        home, tools = self.folder / "home", self.folder / "bin"
        spare = self.folder / "tmp"  # What a page leaves behind goes when the page's folder does.
        for folder in (home, tools, spare):
            folder.mkdir()
        (tools / "hemolith").symlink_to(self.program)
        self.control, theirs = os.pipe()
        self.heard = b""  # what the shell has said, and nobody has read yet
        env = environment(HOME=str(home), TMPDIR=str(spare), PATH=f"{tools}:{os.environ['PATH']}")
        self.process = subprocess.Popen(["bash", "--norc", "--noprofile"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=home,
                                        env=env, pass_fds=[theirs], start_new_session=True, text=True)
        self.say(f"exec 9>&{theirs}{LISTEN}")
        os.close(theirs)

    def say(self, line):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def fill_in(self, block):
        """The block with the check's own programs and ports in it."""
        if BUILD_TOOL.search(block) and not self.tool:
            raise RuntimeError("this block builds the command-line tool, so say --tool with one that's built already")
        block = BUILD_TOOL.sub(lambda m: f"cp {shlex.quote(str(self.tool))} {m[1]}", block)
        block = BUILD.sub(lambda m: f"cp {shlex.quote(str(self.program))} {m[1]}", block)
        block = SERVE.sub(rf"serve \1 port={USUAL_PORT}", block)
        for port in PORT.findall(block):
            if not 0 < int(port) <= 65535:
                raise ValueError(f"there's no port {port}. They go from 1 to 65535")
            self.ports.setdefault(port, None)
            self.ports[port] = self.ports[port] or free_port()
        return PORT.sub(lambda m: self.ports[m[0]], block)

    def run(self, block):
        self.count += 1
        script, out, err = (self.folder / f"{self.count}.{end}" for end in ("sh", "out", "err"))
        parts, wrong = statements(block)
        if wrong or (why := why_refused(parts)):
            return Ran("", wrong, [], "Bash can't read it" if wrong else why)
        script.write_text("".join(part + AFTER for part in parts))
        self.say(f". {shlex.quote(str(script))} > {shlex.quote(str(out))} 2> {shlex.quote(str(err))} < /dev/null; printf 'done\\0' >&9")
        try:
            heard = self.read_until_done()
        except RuntimeError as e:
            raise RuntimeError(f"{e}\n{err.read_text(errors='replace')}") from None
        failed, is_new = [], True
        for word, *rest in heard:
            if word == "failed" and is_new and not is_meant(*rest, block):
                code, codes, command = rest
                failed.append((int(code), command + (f"  (the parts of its pipe gave {codes.replace(' ', ', ')})" if " " in codes else "")))
                is_new = False  # Whatever it's part of fails too, and that says nothing new.
            is_new = is_new or word == "next"
        return Ran(out.read_text(errors="replace"), err.read_text(errors="replace"), failed + self.failed_jobs("kill" in block))

    def failed_jobs(self, has_kill=False):
        """What went wrong in the background since the last look. A server that can't start takes a moment to say so."""
        until, listed, late = time.monotonic() + TO_FAIL, self.folder / "jobs", []
        while True:
            self.say(f"jobs -l > {shlex.quote(str(listed))}; printf 'done\\0' >&9")
            late += [(int(rest[0]), rest[2]) for word, *rest in self.read_until_done() if word == "failed" and not is_meant(*rest, "kill" if has_kill else "")]
            jobs = [re.match(r"\[\d+\][+-]?\s+\d+ (.+?)(?:\s{2,}(.*))?$", line) for line in listed.read_text(errors="replace").split("\n")]
            jobs = [(job[1], job[2] or "") for job in jobs if job]
            failed = [(state, command) for state, command in jobs if not re.match(r"Running|Done|Stopped", state)]
            failed = [(state, command) for state, command in failed if not (has_kill and re.match(r"Killed|Terminated", state))]
            if failed or time.monotonic() > until or not any(state == "Running" for state, _ in jobs) or any(map(is_open, self.ports.values())):
                return [(state.removeprefix("Exit "), f"{command}  (in the background)") for state, command in failed] or late
            time.sleep(0.02)

    def read_until_done(self):
        """What the shell says up to the next `done`, as lists of words. Something in the background can say more after that."""
        until = time.monotonic() + PATIENCE
        while not (end := re.search(rb"(?:^|\0)done\0", self.heard)):
            left = until - time.monotonic()
            if left <= 0 or not select.select([self.control], [], [], left)[0]:
                raise TimeoutError(f"a sh block didn't finish within {PATIENCE} seconds")
            got = os.read(self.control, 65536)
            if not got:
                last = re.findall(r"(?:^|\0)failed\t(\d+)\t[^\t\0]*\t([^\0]*)", self.heard.decode(errors="replace"))
                raise RuntimeError("the shell ended before its block did" + (f", because this failed with {last[-1][0]}: {last[-1][1]}" if last else ""))
            self.heard += got
        said, self.heard = self.heard[: end.start()], self.heard[end.end() :]
        return [words.split("\t", 3) for words in said.decode(errors="replace").split("\0") if words]

    def close(self):
        """Stops the shell and everything it started."""
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait()
        os.close(self.control)
