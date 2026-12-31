"""The real server, for the checks in this folder. The client comes from the server's own checks."""

import http.client
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
sys.dont_write_bytecode = True
sys.path.insert(0, str(WORKSPACE / "hemolith/server/checks"))

import plug as plug_c  # noqa: E402
from client import Client, Digits, Incomplete, Refused  # noqa: E402  (this is where they live)

__all__ = ["BadEnd", "Client", "Incomplete", "NOT_CLOSED", "Refused", "Real", "TROUBLE", "build", "uuid7", "WORKSPACE"]

# How the server's log says that something's wrong with a database, before what it is.
TROUBLE = re.compile(r"^Upkeep failed( \(and \d+ more since the last line\))?: ")
# How the last line begins if a database couldn't be closed properly.
NOT_CLOSED = "Not closed properly after trouble with the disk: "
# Lines the server writes when nothing is wrong. Anything else is worth a look. On a machine this busy with checks, the log can fall
# behind, and then it says how much is missing.
USUAL = re.compile(r"^(\d+ lines were left out of the log, because it couldn't be written fast enough|Listening on .*|Stopping|Stopped|Held: .*|\d{4}-\d\d-\d\dT\S+ request=.*|)$")
# What a disk loses here comes from a pretend one, so these folders can be in memory. Hemolith only makes a database there if it's told to,
# and then it warns.
ANY_DISK = "allow_unproven_disk=1"
UNTESTED = re.compile(r"^Warning: The folder .*, where Hemolith hasn't been tested\.")
TESTED = {"ext2/ext3", "xfs"}   # as `stat` calls them. The first is ext4 too.
BTRFS = "0x9123683e"            # for PLUG_KIND, see plug.c


def kind_of(folder):
    """What file system a folder is on, as `stat` calls it."""
    return subprocess.run(["stat", "--file-system", "--format=%T", folder], capture_output=True, text=True).stdout.strip()


def need_tested_disk():
    """For a check that runs a page's own commands. Those don't say `allow_unproven_disk`, so they only make a database where people would."""
    folder = os.environ.get("CHECK_FOLDER") or tempfile.gettempdir()
    if kind_of(folder) not in TESTED:
        raise SystemExit(f"{folder} is on {kind_of(folder)}, and there the page's own commands refuse to make a database. Set CHECK_FOLDER to a folder on ext4 or XFS.")


def uuid7(ms=None):
    ms = int(time.time() * 1000) if ms is None else ms
    n = ms << 80 | 7 << 76 | random.getrandbits(12) << 64 | 2 << 62 | random.getrandbits(62)
    text = f"{n:032x}"
    return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))


def threads(pid):
    """What each thread of a process is doing: its state, how long it has run, and what in Linux it waits for."""
    found = {}
    for task in Path(f"/proc/{pid}/task").iterdir():
        try:
            after_name = (task / "stat").read_text().rpartition(")")[2].split()
            found[task.name] = (after_name[0], int(after_name[11]) + int(after_name[12]), (task / "wchan").read_text())
        except OSError:
            pass  # It has just ended.
    return found


class Patient(Client):
    """When a request runs out of time, this looks at what the server is doing before anyone stops it. On a busy machine it may only be
    waiting for a processor. If every thread is asleep, it really hangs."""

    server = None

    def post(self, *given, **headers):
        try:
            return super().post(*given, **headers)
        except TimeoutError:
            raise TimeoutError(f"no answer after {self.http.timeout} s. {self.server.look()}") from None


def build(source=WORKSPACE, into=None, entry="hemolith.program.main"):
    into = Path(into or tempfile.mkdtemp(prefix="hemolith-built-", dir=os.environ.get("CHECK_FOLDER"))) / "server"
    made = subprocess.run(["blood", "--db", str(into.parent / "db"), "build", entry, "--release", "-o", str(into)],
                          cwd=source, capture_output=True, text=True, timeout=600)
    if made.returncode:
        raise SystemExit(f"The server didn't build:\n{made.stdout}{made.stderr}")
    return into


class BadEnd(Exception):
    """A server's log doesn't end the way it always should."""


class Real:
    """A server with a folder of its own, that can be stopped, killed and started again. Use it in a `with`."""

    # Set `pipe` before a start, and what the server says comes through a pipe. Nobody reads it any more once `is_stuck` is set.
    pipe, is_stuck = None, False

    def __init__(self, program, databases=("shop",), plug=False, slow=None, there=None, pretend_mb=None, disk_mb=None, **settings):
        """`there` is a folder that a server has been set up in already, as (the folder it's in, everyone's passwords).

        With `pretend_mb`, the server is told that the computer has that much memory. It can still use more. With `disk_mb`, each start
        gets a disk of that size with a copy of the folder on it. It's in memory, and it's gone when the server stops."""
        self.program, self.settings = Path(program).resolve(), settings
        self.folder = there[0] if there else Path(tempfile.mkdtemp(prefix="hemolith-real-", dir=os.environ.get("CHECK_FOLDER"))).resolve()
        self.data, self.process, self.starts = self.folder / "data", None, 0
        # With this, a kill can also take away what wasn't flushed, and `fail_flush` works. See plug.c.
        self.plug, self.sectors_lost = plug_c.build(self.folder) if plug or slow else None, 0
        self.saves, self.badly_closed = {}, 0  # `badly_closed` is how often a stop said that it couldn't close a database properly
        self.slow = slow  # such as (2000, "databases/"), and then each flush in there takes 2 seconds longer
        self.env, self.is_mine, self.pretend_mb, self.disk_mb = {}, not there, pretend_mb, disk_mb
        if there:
            self.passwords = dict(there[1])
            return
        made = self.command("setup", self.data, "ann")
        self.passwords = {"ann": made.stdout.strip()}
        for name in databases:
            self.command("create-database", self.data, name)

    def command(self, *words, works=True):
        if (words[0], len(words)) in (("setup", 3), ("create-database", 3), ("load", 4), ("load-users", 3)):
            words += (ANY_DISK,)
        ran = subprocess.run([self.program, *map(str, words)], capture_output=True, text=True, timeout=60)
        if works and ran.returncode:
            raise SystemExit(f"hemolith {' '.join(map(str, words))} failed: {ran.stderr}")
        return ran

    def begin(self):
        """Starts the process, and doesn't wait for it."""
        self.starts += 1
        self.saves = {}
        self.log_path = self.folder / f"log{self.starts}"
        env = dict(self.env)
        if self.slow:
            env.update(LD_PRELOAD=str(self.plug), PLUG_ROOT=str(self.folder), PLUG_SLOW=f"{self.slow[0]} {self.data}/{self.slow[1]}")
        elif self.plug:
            env.update(LD_PRELOAD=str(self.plug), PLUG_ROOT=str(self.folder), PLUG_JOURNAL=str(self.folder / "journal"), PLUG_FAIL=str(self.folder / "fail"))
        with open(self.log_path, "wb") as log:
            out = log
            if self.pipe is not None:
                self.pipe, out = os.pipe()
                threading.Thread(target=self.follow, args=(self.pipe, self.log_path), daemon=True).start()
            before = []
            if self.pretend_mb is not None:
                (self.folder / "meminfo").write_text(f"MemTotal: {self.pretend_mb * 1024} kB\n")
                # Only this server sees it, because it gets its own view of what's mounted where.
                before = ["unshare", "--map-root-user", "--mount", "sh", "-c", 'mount --bind "$0" /proc/meminfo && exec "$@"', str(self.folder / "meminfo")]
            if self.disk_mb is not None:
                before = ["unshare", "--map-root-user", "--mount", "sh", "-c", f'mkdir -p "$0.disk" && mount -t tmpfs -o size={self.disk_mb}m none "$0.disk" && cp -a "$0/." "$0.disk" && mount --bind "$0.disk" "$0" && exec "$@"', str(self.data)]
            # If this script is killed, its server goes too. Only the server gets these variables, because `setpriv` can't run with the plug.
            self.process = subprocess.Popen([*before, "setpriv", "--pdeathsig", "KILL", "env", *(f"{k}={v}" for k, v in env.items()), self.program, "serve", self.data, "port=0",
                                             *(f"{k}={v}" for k, v in {"allow_unproven_disk": 1, **self.settings}.items() if v is not None)], stdout=out, stderr=out)
            if out is not log:
                os.close(out)

    def follow(self, pipe, path):
        with open(path, "ab", 0) as log:
            while not self.is_stuck and (got := os.read(pipe, 4096)):
                log.write(got)

    def start(self, timeout=60, waits=True):
        """The server waits five seconds for its databases, and then it listens without the ones that aren't open yet. That's only for a disk
        that doesn't answer, but a very busy machine can be as slow. So this waits for them too, unless `waits` is False."""
        began = time.monotonic()
        self.begin()
        while time.monotonic() < began + timeout and self.process.poll() is None:
            if self.find_port():
                while waits and time.monotonic() - began > 4.5 and self.is_opening() and time.monotonic() < began + timeout:
                    time.sleep(0.05)
                return self
            time.sleep(0.005)
        raise SystemExit(f"The server didn't start:\n{self.log()}")

    def is_opening(self):
        """Whether some database isn't open yet, as far as ann can tell."""
        c = self.client()
        try:
            for name in c.manage("list_databases")["databases"]:
                try:
                    c.ask("select 1 as one", database=name)
                except Refused as e:
                    if "is being opened" in e.error["message"]:
                        return True
        except (Refused, ConnectionError, Incomplete, http.client.HTTPException):
            pass  # The check itself finds out what's wrong.
        finally:
            c.close()
        return False

    def find_port(self):
        found = re.search(r"^Listening on .*:(\d+)$", self.log(), re.M)
        self.port = int(found[1]) if found else None
        return self.port

    def stop(self, how=signal.SIGTERM, timeout=60):
        self.process.send_signal(how)
        code = self.process.wait(timeout)
        # People and scripts tell from the last line how it ended. With a pipe, this could still be reading.
        if how == signal.SIGTERM and code == 0 and self.pipe is None and self.log().split("\n")[-2:] != ["Stopped", ""]:
            raise BadEnd(f"it ended with 0, and the last line of its log isn't 'Stopped': {self.log()[-700:]}")
        return code

    def journal_size(self):
        """How far the plug's journal has got. Take it before a save, for `saved`."""
        return (self.folder / "journal").stat().st_size if self.plug else 0

    def saved(self, folder, began):
        """A save was answered that began when the journal was this long. So the database in this folder was open then, or opened later."""
        self.saves.setdefault(folder, []).append(began)

    def wait_for_save(self, folder, seconds=8):
        """Waits until this database has saved something since its disk failed. False if it never failed, or doesn't get that far in time."""
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            failed = plug_c.failed_flushes(self.folder / "journal")
            where = [at for path, (at, _) in failed.items() if os.path.relpath(path, self.data) == folder]
            if not where or max(self.saves.get(folder, ()), default=0) > where[0]:
                return bool(where)
            time.sleep(0.1)
        return False

    def stop_after_trouble(self, lasting):
        """Stops it the normal way when flushes may have failed. Gives what's wrong with how it ended, or None.

        It has to end with 0, or with 1 and a last line that names each database that couldn't be closed properly. The plug knows which ones
        those can be. `lasting` are the folders of the databases that are there all the time."""
        code, log = self.stop(), self.log()
        if not log.endswith("\n"):
            return f"it ended with {code}, and its log ends in the middle of a line: {log[-700:]}"
        lines = log.split("\n")[:-1]
        said = [line for line in lines if not line.startswith("plug: failed a flush")]
        last, before, named = said[-1] if said else "", said[:-1], set()
        ended = f"it ended with {code}: {self.log()[-700:]}"
        if code == 1 and last.startswith(NOT_CLOSED):
            named = set(last[len(NOT_CLOSED):].partition(". ")[0].split(", "))
        elif code != 0 or last != "Stopped":
            return ended
        if any(line == "Stopped" or line.startswith(NOT_CLOSED) for line in before):
            return f"it said something after the last line, and {ended}"
        failed = {os.path.relpath(folder, self.data): how for folder, how in plug_c.failed_flushes(self.folder / "journal").items()} if self.plug else {}
        for folder in sorted(named):
            if folder not in failed:
                return f"its last line names {folder}, where no flush failed, and {ended}"
            if max(self.saves.get(folder, ()), default=0) > failed[folder][0]:
                return f"its last line names {folder}, which has saved something since its disk failed, and {ended}"
        for folder, (_, has_worked) in sorted(failed.items()):
            if folder in lasting and folder not in named and not has_worked:
                return f"{folder} hadn't been opened again after its disk failed, nobody heard of it, and {ended}"
        self.badly_closed += bool(named)
        return None

    def wait_for_log(self, folder, write_id, is_over):
        """Waits until the write with this ID is in the log of the database in this folder. False if `is_over` comes first. Its flush comes next, and
        with PLUG_SLOW that lasts long enough to end the server in the middle."""
        want, at = bytes.fromhex(write_id.replace("-", "")), 0
        while not is_over():
            with open(self.folder / "journal", "rb") as f:
                for at, kind, path, offset, *_ in plug_c.records(f, at):
                    if kind in (plug_c.WRITE, plug_c.ZEROS) and f"/{folder}/log" in path:
                        with open(path, "rb") as log:
                            if want in os.pread(log.fileno(), 1 << 20, offset):
                                return True
            time.sleep(0.005)
        return False

    def pull_plug(self, rng, how=None):
        """Ends it as a power cut would: at once, and with any part of what it hadn't flushed gone, or `all` or `none` of it."""
        self.stop(signal.SIGKILL)
        if self.plug:
            self.sectors_lost += plug_c.pull(self.folder / "journal", rng, how)

    def fail_flush(self, path, lose=False, always=None, after=0):
        """Makes the next flush of a file with this in its path fail, once. With `always`, that many in 100 fail, until `mend`. The first
        `after` still work."""
        ready = self.folder / "fail.new"
        ready.write_text(f"{path}\n{'lose' if lose else 'keep'}{f' always {always}' if always else ''}{f' after {after}' if after else ''}\n")
        ready.rename(self.folder / "fail")

    def mend(self):
        (self.folder / "fail").unlink(missing_ok=True)

    def flush_failed(self):
        return not (self.folder / "fail").exists()

    def log(self):
        return self.log_path.read_text(errors="replace")

    def odd_lines(self):
        """What the server said that it doesn't say on a good day."""
        # With `disk_mb`, only the server sees what it's really on.
        warns = self.disk_mb is not None or kind_of(self.data) not in TESTED
        return [line for line in self.log().split("\n")[:-1] if not USUAL.match(line) and not (warns and UNTESTED.match(line))]

    def alive(self):
        return self.process.poll() is None

    def memory(self):
        """The most memory it has used, in bytes."""
        return int(re.search(r"VmHWM:\s+(\d+) kB", Path(f"/proc/{self.process.pid}/status").read_text())[1]) * 1024

    def client(self, name="ann", timeout=30):
        client = Patient(self.port, name, self.passwords[name], timeout)
        client.server = self
        return client

    def look(self):
        """Whether the server is doing anything, going by three looks at its threads. They're kept in a file."""
        if not self.alive():
            return f"The server has ended with {self.process.returncode}."
        looks = []
        for _ in range(3):
            looks.append(threads(self.process.pid))
            time.sleep(0.5)
        kept = self.folder.parent / f"threads-{self.process.pid}.txt"
        kept.write_text("\n\n".join("\n".join(f"{task} {state} {ran} {wait}" for task, (state, ran, wait) in look.items()) for look in looks) + f"\n\n{self.log()[-3000:]}")
        # The threads that look after the databases wake up now and then, for no time at all. One that waits for a disk or a processor
        # is the same in every look.
        busy_ones = [task for task in looks[0] if all(look.get(task, "S")[0] != "S" for look in looks)]
        is_asleep = not busy_ones and sum(ran for _, ran, _ in looks[2].values()) - sum(ran for _, ran, _ in looks[0].values()) <= 2
        busy = os.getloadavg()[0] / os.cpu_count()
        return f"{'EVERY THREAD IS ASLEEP, so it hangs' if is_asleep else 'Some of its threads are doing something'}. See {kept}. The machine has {busy:.1f} times the work it can do."

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        if self.is_mine:
            shutil.rmtree(self.folder, ignore_errors=True)
