#!/usr/bin/env python3
"""Times one commit of Hemolith beside other databases, from an empty folder to one page.

    python3 bench/bench.py COMMIT --out FOLDER --before results.json

It builds that commit, makes the data, loads each database, checks every answer, counts the flushes, and then times them one at a time. With --before, the
page has the figures of an earlier run beside the new ones, and the other databases only do a few things, to show whether the machine is as fast as it was.

One run makes everything itself and uses nothing that an earlier one left. A database that fails a step has no figures. If a run is stopped, start it again.
"""

import argparse
import contextlib
import datetime
import fcntl
import glob
import hashlib
import itertools
import json
import os
import platform
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OURS = "hemolith"
TOOLS = "baselines-tools"  # the image that has a compiler and strace. SQLite runs in it too
MEMORY, LOADING_MEMORY = 3 << 30, 5 << 30  # loading isn't timed, so it may use more
SEED = 20261230
# How often each is measured, for how many seconds, and how long it runs before that to wake things up on the timing cores. A write's repeats are longer,
# because a server that saves its changes now and then can look quick in a short one. Settling stops by itself when requests stop getting cheaper.
PRESETS = {
    "again": {"reads": (3, 5.0, 1.0), "writes": (3, 10.0, 5.0), "settle": 240},
    "final": {"reads": (5, 10.0, 5.0), "writes": (5, 10.0, 5.0), "settle": 240},
    "try": {"reads": (1, 0.5, 0.2), "writes": (1, 0.5, 0.2), "settle": 5},  # only to see that everything works
}
# What the others do when there are figures from before: a read, a write and a question about friends, spread over the run.
A_FEW = ["order_by_id", "insert_order", "friends_of_friends"]
# Two figures that are closer than this say nothing. It's a rule of thumb, and the page says where it comes from.
MEANS_NOTHING = {"reads": 0.20, "writes": 0.50}
MOST_FAILED = 0.001  # if more of its requests failed than that, a figure is void
# If any of these isn't the same before and now, no two figures can be compared.
SAME = {"size": "size of the data", "data": "data", "questions": "questions", "limit": "time limit for a request", "server_cores": "server cores", "client_cores": "client cores"}
LONGEST_TURN = 290  # seconds. The timing lock may be held for five minutes at most
START_SECONDS = 180  # the longest a server may take to start
QUIET_SECONDS = 300  # the longest it may leave every request without an answer, while it's loaded or asked every question
MOST_SECONDS = {"tiny": 1200, "small": 3600, "large": 6 * 3600}  # for one command of the client. It's far more than any has needed
STUCK_SECONDS = 900  # for Docker and the disk, which wait for whatever else is being written
HUNG = 3  # how the client ends when the server has stopped answering


class Stopped(BaseException):
    """Somebody told us to stop. No database has failed, so nothing may take it for that."""


class Trouble(Exception):
    """A database failed. `kind` says how, in words that go on the page."""

    def __init__(self, kind, why="", log=()):
        super().__init__(f"{kind}. {why}")
        self.kind, self.why, self.log = kind, why, list(log)


# ---------------------------------------------------------------- programs, and leaving none behind

# These tools share a machine with other people's programs, containers and files, and a wrong line here could end or delete those. So the three functions
# that do it, `kill_group`, `remove` and `delete`, each check for themselves that it's ours, whatever they're asked. Nothing else may do any of it.

STARTED = {}  # every program we started, with a handle that stays its own, and the name of the container it asked Docker for
RUN = os.urandom(8).hex()  # what our containers are labelled with. Our process number won't do, because Linux gives those out again
MINE = {}  # the working folders that this run made, each with a handle that stays its own, also if somebody puts another folder in its place
STOPS = signal.SIGTERM, signal.SIGINT, signal.SIGHUP
TOLD = []  # the ones that told us to stop
BUSY = []  # while this has something in it, stopping has to wait: a program is being started and we don't know which yet, or results are being saved


def told_to_stop(number, _):
    TOLD.append(number)
    if len(TOLD) == 1 and not BUSY:  # a second signal mustn't cut off the clearing up
        raise Stopped


def begin(command, **kw):
    """Start a program in a group of its own, so that whatever it starts can end with it."""
    BUSY.append(True)
    try:
        p = subprocess.Popen(command, text=True, start_new_session=True, **kw)
        STARTED[p] = os.pidfd_open(p.pid), command[command.index("--name") + 1] if command[:2] == ["docker", "run"] else f"baselines-build-{RUN}-{p.pid}" if command[0].endswith("build.sh") else None
    finally:
        BUSY.pop()
    if TOLD:
        raise Stopped
    return p


def end(p):
    """Stop a program, and remove the container it asked for. Docker goes on making one when nobody waits for it any more, so we wait until it's there."""
    name, until = STARTED[p][1], time.time() + 60
    try:
        while name and p.poll() is None and time.time() < until and not containers(name):
            time.sleep(0.2)
    finally:
        kill_group(p)
    if name:
        remove(containers(name))


def kill_group(p):
    """End a program and whatever it started, also if it has ended itself. Linux soon gives its number to somebody else's program, but never this handle."""
    with contextlib.suppress(ProcessLookupError):
        signal.pidfd_send_signal(STARTED[p][0], signal.SIGKILL, None, 4)  # 4 is for its whole group, from Linux 6.9 on


def containers(name=""):
    """Our own containers, or the one with this name. Another run's are never in here."""
    mine = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=baselines.run={RUN}", *(["--filter", f"name=^{name}$"] if name else [])],
                          capture_output=True, text=True, timeout=STUCK_SECONDS)
    if mine.returncode:
        raise Trouble("failed", f"Docker couldn't say which containers are ours: {mine.stderr.strip()[-200:]}")
    return mine.stdout.split()


def remove(ids):
    """Remove containers of this run. Each one is asked for its own label first, because whatever listed them may be wrong."""
    others = []
    for i in ids:
        asked = subprocess.run(["docker", "container", "inspect", "-f", '{{.Id}} {{index .Config.Labels "baselines.run"}}', i], capture_output=True, text=True, timeout=STUCK_SECONDS)
        whole, _, run_ = asked.stdout.strip().partition(" ")
        if asked.returncode == 0 and run_ == RUN:
            subprocess.run(["docker", "rm", "-f", "-v", whole], stdout=subprocess.DEVNULL, timeout=STUCK_SECONDS)
        elif asked.returncode == 0:
            others.append(i)
    if others:
        raise Trouble("failed", f"something asked to remove {', '.join(others)}, which this run didn't make. Nothing happened to it, but there's a mistake in these tools")


def delete(path):
    """Delete a folder that this run made, or something in it."""
    real = os.path.realpath(path)
    if not os.path.exists(real):
        return
    if not any((real == mine or real.startswith(mine + os.sep)) and os.path.samestat(os.stat(mine), os.fstat(handle)) for mine, handle in MINE.items()):
        raise Trouble("failed", f"something asked to delete {path}, which this run didn't make. Nothing happened to it, but there's a mistake in these tools")
    if os.path.isdir(real):
        shutil.rmtree(real, ignore_errors=True)
    else:
        os.unlink(real)


def leave_nothing():
    """End every program and remove every container of this run. Returns whether that worked."""
    for p in STARTED:
        with contextlib.suppress(Exception):  # also for one that has ended, because it may not have ended what it started
            end(p)
    for _ in range(10):  # Docker may still be removing one
        try:
            if not (left := containers()):
                return True
            remove(left)
        except Trouble as t:
            left = [t.why]
        time.sleep(1)
    say(f"LEFT BEHIND: {', '.join(left)}")
    return False


def run(command, seconds=STUCK_SECONDS, check=True, **kw):
    """Run a command, but never for longer than this."""
    p = begin(command, **kw)
    try:
        out, err = p.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:  # and don't wait for it, because a program that waits for the disk can't be killed
        end(p)
        raise Trouble("stopped answering", f"`{' '.join(os.path.basename(w) for w in command[:2])}` wasn't done after {seconds / 60:.0f} minutes") from None
    kill_group(p)  # it may not have ended what it started
    os.close(STARTED.pop(p)[0])
    if check and p.returncode:
        raise Trouble("stopped answering" if p.returncode == HUNG and "driver" in map(os.path.basename, command) else "failed",
                      f"exit code {p.returncode} from {' '.join(os.path.basename(w) for w in command[-6:])}. {(err or '').strip()[-300:]}")
    return subprocess.CompletedProcess(command, p.returncode, out, err)


def capture(command, **kw):
    return run(command, stdout=subprocess.PIPE, **kw).stdout


def expect(p, word, seconds):
    """Read what a program says until this word, and return the lines before it. If it takes too long, it's stopped."""
    late, lines = threading.Event(), []

    def too_long():
        late.set()
        end(p)

    timer = threading.Timer(seconds, too_long)
    timer.daemon = True
    timer.start()
    try:
        for line in p.stdout:
            if line.rstrip("\n") == word:
                return lines
            lines.append(line.rstrip("\n"))
            if line.startswith("LATE "):  # a request is still waiting, long after its time
                say(line.strip())
        code = p.wait()  # it can close its output and go on, so the time limit still holds
    finally:
        timer.cancel()
    if late.is_set():
        raise Trouble("stopped answering", f"we stopped it after {seconds / 60:.0f} minutes, before it said {word}")
    raise Trouble("stopped answering" if code == HUNG else "failed", f"the client ended with exit code {code} before it said {word}. " + " ".join(lines[-3:]))


# ---------------------------------------------------------------- small helpers


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def say(text):
    print(f"{now()[11:19]} {text}", flush=True)


def text_of(path):
    with open(path) as f:
        return f.read()


def read_json(path):
    return json.loads(text_of(path))


def write(path, text):
    with open(path + ".part", "w") as f:
        f.write(text)
    os.replace(path + ".part", path)


def file_id(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:12]


def folder_id(folder, keep=lambda name: True):
    """Changes when any file in a folder does."""
    paths = sorted(os.path.join(root, n) for root, _, names in os.walk(folder) for n in names if keep(n))
    return hashlib.sha256("".join(f"{os.path.relpath(p, folder)} {file_id(p)}\n" for p in paths).encode()).hexdigest()[:12]


def folder_size(path):
    """Bytes on disk of a folder or a file, counting a clone's shared blocks as its own. XFS also sets room aside after the end of a file that grows, sometimes nearly
    as much again, and takes it back some minutes later. That isn't counted, or the same data would have another size each time."""
    files = [path] if os.path.isfile(path) else [os.path.join(root, n) for root, _, names in os.walk(path) for n in names]
    return sum(min(f.st_blocks * 512, (f.st_size + 4095) // 4096 * 4096) for f in map(os.lstat, files))


def core_list(text):
    return [c for part in text.split(",") for lo, _, hi in [part.partition("-")] for c in range(int(lo), int(hi or lo) + 1)]


def served_by(db):
    """The database whose server and data this one uses. It's another one's if this is only a second way to ask it."""
    return db.get("same_server_as") or db["name"]


def off_by(got, want):
    return {k: got.get(k, 0) - want.get(k, 0) for k in sorted({*got, *want}) if got.get(k, 0) != want.get(k, 0)}


@contextlib.contextmanager
def held(lock):
    """Hold the timing lock, the way the flock command does."""
    with open(lock, "a") if lock else contextlib.nullcontext() as f:
        if lock:
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def only_us(port):
    """Only one run at a time may have a port, or one could write in the other's database. Linux forgets the name when we end, however we end."""
    with socket.socket(socket.AF_UNIX) as s:
        try:
            s.bind(f"\0baselines {port}")
        except OSError:
            raise Trouble("never started", "another run is using its port. Use another --port-shift") from None
        yield


class Server:
    """A container that runs a database's server."""

    def __init__(self, name):
        self.name = name

    def group(self):
        """Its cgroup, where Linux says what it uses."""
        run_, pid, whole = capture(["docker", "container", "inspect", "-f", '{{index .Config.Labels "baselines.run"}} {{.State.Pid}} {{.Id}}', self.name]).strip("\n").split(" ")
        if run_ != RUN:  # programs in this group get moved, traced and killed
            raise Trouble("failed", f"something asked for the programs of {self.name}, which this run didn't start. Nothing happened to them, but there's a mistake in these tools")
        path = text_of(f"/proc/{pid}/cgroup").strip().split("::", 1)[1]
        if whole not in path:  # it has just ended, and somebody else's program has its number
            raise Trouble("stopped by itself", "its container has gone")
        return "/sys/fs/cgroup" + path

    def move(self, cores):
        run(["docker", "update", "--cpuset-cpus", cores, self.name], stdout=subprocess.DEVNULL)

    def ended(self):
        """Nothing if it still runs. Otherwise what became of it."""
        state = capture(["docker", "inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}} {{.State.ExitCode}}", self.name], check=False, stderr=subprocess.DEVNULL).split()
        if state[:1] == ["true"]:
            return None
        log = self.log()
        return Trouble("stopped by itself", "its container is gone" if not state else f"exit code {state[2]}"
                       + (", because Linux killed it for going over its memory cap" if state[1] == "true" else "") + (f". The last it said: {log[-1][:200]}" if log else ""), log)

    def up_for(self):
        """Seconds since its program began."""
        began = capture(["docker", "inspect", "-f", "{{.State.StartedAt}}", self.name]).strip()
        return time.time() - datetime.datetime.fromisoformat(began).timestamp()

    def log(self):
        said = capture(["docker", "logs", "--tail", "20", self.name], check=False, stderr=subprocess.STDOUT)
        return [line.strip()[:300] for line in said.splitlines() if line.strip()]


# ---------------------------------------------------------------- a run


class Bench:
    def __init__(self, args):
        self.args, self.preset, self.numbers = args, PRESETS[args.preset], itertools.count()
        self.out, self.work = args.out, os.path.join(args.out, "work")
        self.driver, self.program = os.path.join(self.work, "driver"), os.path.join(self.work, "hemolith")
        self.size = args.size
        self.tools = os.path.join(self.work, "bench")
        self.before = None if args.before is None else earlier(args.before)
        self.is_loaded = set()  # the folders with a database that was loaded without a mistake
        self.may_time = {}  # the workloads that each database may be timed on, once its answers and its flushes were right
        self.run = {"started": now(), "finished": None, "size": args.size, "preset": args.preset, "limit": args.limit, "clients": args.clients, "options": args.opt,
                    "server_cores": args.server_cores, "client_cores": args.client_cores, "machine": machine(args.out), "databases": {}, "wanted": {}, "failed": [], "results": []}

    csv = property(lambda self: os.path.join(self.work, self.size))
    pool = property(lambda self: os.path.join(self.work, self.size + "-answers"))

    def whole(self):
        """Everything, from the build to the page. Returns whether every figure that was asked for is there and can be used."""
        self.build()
        sizes = list(dict.fromkeys(["tiny", self.args.size]))  # only the tiny data has enough ties and other awkward cases to show a mistake with them
        for self.size in sizes:
            self.make_data()
        if self.before:
            self.refuse_unlike()
        for db in self.databases:
            for self.size, step in [*itertools.product(sizes, (self.load, self.check)), (self.args.size, self.count_flushes)]:
                if not self.attempt(step, db):
                    self.may_time.pop(db["name"], None)
                    break
        self.size = self.args.size
        if self.args.wait and any(self.may_time.values()):
            go = os.path.join(self.out, "go")
            say(f"READY TO TIME. Failed steps so far: {len(self.run['failed'])}. When the machine is quiet, make this file: {go}")
            while not os.path.exists(go):
                time.sleep(1)
        for db, workloads in self.jobs():
            if ws := [w for w in workloads if w in self.may_time.get(db["name"], ())]:
                self.attempt(self.time, db, ws)
        self.run["finished"] = now()
        return self.save()

    def attempt(self, step, db, *workloads):
        """One step for one database. If it fails, that's written down, and the others go on."""
        began, what = time.time(), " ".join([db["name"], step.__name__.replace("_", " "), *map(", ".join, workloads)])
        say(f"{what} begins")
        try:
            step(db, *workloads)
        except Exception as e:
            self.failed(step, db, e, *workloads)
            return False
        finally:
            self.save()
        say(f"{what} took {time.time() - began:.0f} s")
        return True

    def failed(self, step, db, e, workloads=()):
        t = e if isinstance(e, Trouble) else Trouble("failed", f"{type(e).__name__}: {e}")
        why = t.why
        for path, name in ((self.out, "OUT"), (os.path.dirname(HERE), "REPO"), (os.path.expanduser("~"), "HOME"), (platform.node(), "MACHINE")):  # results get published
            why = why.replace(path, name)
        say(f"FAILED: {db['name']}, {step.__name__}: it {t.kind}. {why}")
        print(*t.log, sep="\n", flush=True)
        self.run["failed"].append({"database": db["name"], "step": step.__name__.replace("_", " ") + (f" with the {self.size} data" if self.size != self.args.size else ""), "workloads": list(workloads), "kind": t.kind, "why": why, "when": now()})

    def save(self):
        text, good = page(self.run, self.before)
        BUSY.append(True)
        try:
            write(os.path.join(self.out, "page.md"), text)
            write(os.path.join(self.out, "results.json"), json.dumps(self.run, indent=1, sort_keys=True) + "\n")  # last, because --before goes by this one
        finally:
            BUSY.pop()
        return good

    # ------------------------------------------------------------ what's timed, and what it runs on

    def build(self):
        os.makedirs(self.work)  # this fails if it's there already, so it's ours
        MINE[os.path.realpath(self.work)] = os.open(self.work, os.O_DIRECTORY)
        write(os.path.join(self.work, "passwd"), f"root:x:0:0::/root:/bin/sh\nbench:x:{os.getuid()}:{os.getgid()}::/tmp:/bin/sh\n")  # some servers want to know who they are
        shutil.copytree(HERE, self.tools, ignore=shutil.ignore_patterns("results", "__pycache__"))  # or somebody could change a setting between a check and a timing
        client, image = os.path.join(self.tools, "driver"), ["docker", "images", "-q", "--no-trunc", TOOLS]
        if not capture(image).strip():
            say("building the tools image")
            run(["docker", "build", "-q", "-t", TOOLS, client], MOST_SECONDS["small"], stdout=subprocess.DEVNULL)
        run([os.path.join(client, "build.sh"), self.args.cache, self.work], MOST_SECONDS["small"], env=os.environ | {"CORES": self.args.work_cores, "RUN": RUN})
        self.run["client"] = folder_id(client, lambda name: not name.endswith("_test.go"))
        self.spec = json.loads(capture([self.driver, "spec"]))
        known, chosen = {d["name"]: d for d in self.spec["databases"] if d["is_database"]}, self.args.db.split(",")
        if wrong := set(chosen) - set(known) | set(self.args.workloads.split(",") if self.args.workloads else []) - set(self.spec["workloads"]):
            raise SystemExit(f"NOT STARTED: nobody knows {', '.join(sorted(wrong))}. There are {', '.join([*known, *self.spec['workloads']])}")
        if (longest := max(map(self.seconds_for, self.spec["workloads"]))) >= LONGEST_TURN:
            raise SystemExit(f"NOT STARTED: with that many --clients, one turn with the timing lock would take {longest:.0f} s, and {LONGEST_TURN} is the most")
        self.databases, self.run["writes"] = [known[name] for name in chosen], self.spec["writes"]
        for db in self.databases:
            asked = [w for w in self.args.workloads.split(",") if w] or self.spec["workloads"]
            few = self.before and not self.args.workloads and served_by(db) != OURS
            self.run["wanted"][db["name"]] = [w for w in asked if w not in (db.get("cannot") or {}) and (not few or w in A_FEW)]
            if not self.run["wanted"][db["name"]]:
                raise SystemExit(f"NOT STARTED: {db['label']} can't do any of that, so there's nothing to time")
            self.run["databases"][db["name"]] = {k: db.get(k) for k in ("label", "notes", "cannot", "embedded", "asked", "isolation", "same_server_as")} | {
                "image": db.get("image") or capture(image).strip(), "settings_files": folder_id(os.path.join(self.tools, "settings", served_by(db)))}  # SQLite is in the tools image
        if any(db.get("program") for db in self.databases):
            self.run["program"] = self.build_server()
        say(f"built the client and {program_words(self.run)}")

    def build_server(self):
        """The server of the commit that was asked for, whatever has been changed here since. Or one that's built already."""
        if os.path.isfile(self.args.commit):
            shutil.copy(self.args.commit, self.program)
            return {"id": file_id(self.program), "commit": None}
        commit = capture(["git", "-C", HERE, "rev-parse", "--verify", self.args.commit + "^{commit}"]).strip()
        tree = os.path.join(self.work, "tree")
        os.makedirs(tree)
        say(f"building commit {commit[:12]}")
        run(["git", "-C", os.path.dirname(HERE), "archive", "-o", tree + ".tar", commit])
        run(["tar", "-x", "-C", tree, "-f", tree + ".tar"])
        run(["taskset", "-c", self.args.work_cores, "blood", "--db", os.path.join(self.work, "blood"), "build", "hemolith.program.main", "--release", "-o", self.program],
            MOST_SECONDS["small"], cwd=tree)
        return {"id": file_id(self.program), "commit": commit}

    def make_data(self):
        """The same data and questions every time, because they come from the same seed."""
        on = ["taskset", "-c", self.args.work_cores]
        run([*on, self.driver, "gen", "-size", self.size, "-seed", str(SEED), "-out", self.csv], MOST_SECONDS["small"])
        run([*on, "python3", os.path.join(self.tools, "oracle.py"), "answers", "--csv", self.csv, "--out", self.pool, "--workers", "8"], MOST_SECONDS["small"])
        self.run |= {"data": file_id(os.path.join(self.csv, "manifest.json")), "questions": folder_id(self.pool)}
        say(f"made the {self.size} data and its questions")

    def refuse_unlike(self):
        """Two runs can only be compared if both were done the same way. Hemolith's own settings may be what's being tried, so those get a warning on the page."""
        other = [words for k, words in SAME.items() if self.before[k] != self.run[k]]
        for name, mine in self.run["databases"].items():
            theirs = self.before["databases"].get(name) or {}
            if OURS not in (name, mine.get("same_server_as")) and (theirs.get("image"), theirs.get("settings_files")) != (mine["image"], mine["settings_files"]):
                other.append(f"{mine['label']} (its version or settings)")
        if sorted(self.args.opt) != sorted(self.before["options"]) and any(served_by(db) != OURS for db in self.databases):
            other.append("options, which may change the other databases too. Leave those out with --db hemolith")
        if other:
            raise SystemExit(f"NOT STARTED: the earlier run had different {', '.join(other)}, so nothing could be compared")

    def jobs(self):
        """What to time, in order: each is a database and a few workloads that share a server. A write has one to itself, because it changes what the reads
        ask about. So does everything on the large data, which doesn't fit in memory: warming up for one pushes out what another needs."""
        writes = self.spec["writes"]
        reads = [w for w in self.spec["workloads"] if w not in writes]
        most = 1 if self.args.size == "large" else max(1, int(LONGEST_TURN // self.seconds_for(reads[0])))
        share = lambda ws: [ws[i:i + most] for i in range(0, len(ws), most)]
        for group in [*share(reads[:4]), *([w] for w in writes), *share(reads[4:])]:  # the first four are about the shop, and the rest about friends
            for db in self.databases:
                if ws := [w for w in group if w in self.run["wanted"][db["name"]]]:
                    yield db, ws

    def seconds_for(self, workload):
        """How long the measuring takes, for every number of clients."""
        repeats, seconds, warm = self.preset["writes" if workload in self.spec["writes"] else "reads"]
        return len(self.args.clients) * (warm + repeats * seconds)

    # ------------------------------------------------------------ containers

    def docker(self, db, name, data, cores, memory=MEMORY, more=()):
        """The start of the command for any container of this database."""
        n = str(len(core_list(self.args.server_cores)))
        a = ["docker", "run", "--name", name, "--label", f"baselines.run={RUN}", "--network", "host", "--user", f"{os.getuid()}:{os.getgid()}", "--memory", str(memory),
             "--memory-swap", str(memory), "--shm-size", "1g", "--cpuset-cpus", cores, "--ulimit", "nofile=65536:65536", "--stop-timeout", "120", "-e", f"CORES={n}", "-e", f"GOMAXPROCS={n}",
             "-v", f"{self.tools}/settings:/settings:ro", "-v", f"{self.work}/passwd:/etc/passwd:ro", "-v", f"{data}:/data", *more]
        if db.get("program"):
            a += ["-v", f"{self.program}:/program:ro"]
        for k, v in (db.get("env") or {}).items():
            a += ["-e", f"{k}={v}"]
        return a

    def name(self, db, what):
        return f"baselines-{db['name']}-{what}-{RUN}-{next(self.numbers)}"  # so nobody else's container can have it

    @contextlib.contextmanager
    def server(self, db, data, cores, memory=MEMORY, more=(), extra=()):
        """Run a database's server. One that runs inside the client has none."""
        if db.get("embedded"):
            yield None
            return
        with only_us(f"{served_by(db)} {self.args.port_shift}"):
            ready = self.client(db, "wait", "-seconds", "1", data=data)
            if run(ready, check=False, stderr=subprocess.DEVNULL).returncode == 0:  # we'd be asking that one, and writing in it
                raise Trouble("never started", "another server already answers on its port. Use another --port-shift")
            changed = {o.partition("=")[0]: o for o in self.args.opt}
            args = [changed.get(a.partition("=")[0], a) if "=" in a else a for a in db.get("args") or []]
            s = Server(self.name(db, "server"))
            try:
                run([*self.docker(db, s.name, data, cores, memory, more), "-d", *(["--entrypoint", db["entrypoint"]] if db.get("entrypoint") else []), db["image"], *args, *extra], stdout=subprocess.DEVNULL)
                until = time.time() + START_SECONDS
                while run(ready, check=False, stderr=subprocess.DEVNULL).returncode:
                    if (gone := s.ended()) or time.time() > until:
                        raise Trouble("never started", gone.why if gone else f"it runs, but gave no answer in {START_SECONDS} s", gone.log if gone else s.log())
                try:
                    yield s
                except Exception as e:  # what the client saw is only the result, if the server has gone
                    raise s.ended() or (e if not isinstance(e, Trouble) else Trouble(e.kind, e.why, e.log or s.log())) from e
                if gone := s.ended():
                    raise gone
                run(["docker", "stop", s.name], stdout=subprocess.DEVNULL)
            finally:
                remove(containers(s.name))

    def client(self, db, command, *args, data, cores=None, name=None, memory=MEMORY):
        """A command of the client. It runs beside the server, or for an embedded database in a container with the same memory cap."""
        if db.get("password_file") and os.path.exists(os.path.join(data, db["password_file"])):
            os.environ["BENCH_PASSWORD"] = text_of(os.path.join(data, db["password_file"])).strip()
        if db.get("embedded"):
            a = self.docker(db, name or self.name(db, command), data, cores or self.args.quiet_cores, memory, ["-v", f"{self.driver}:/driver:ro", "-v", f"{self.work}:{self.work}"])
            a += ["--rm", "-i", "--entrypoint", "/driver", TOOLS, command, "-data", "/data", "-settings", "/settings"]
        else:
            a = ["taskset", "-c", cores or self.args.quiet_client_cores, self.driver, command, "-settings", os.path.join(self.tools, "settings")]
        return [*a, "-db", db["name"], "-pool", self.pool, "-quiet", str(QUIET_SECONDS), *args, *(x for o in self.args.opt for x in ("-opt", o))]

    def ask(self, db, command, *args, **how):
        """What the client says, for a command that answers in JSON."""
        return json.loads(capture(self.client(db, command, *args, **how), seconds=MOST_SECONDS[self.size]) or "{}")

    @contextlib.contextmanager
    def copy(self, db, full=False):
        """A new copy of the loaded database, out of Linux's cache. It's a clone. Its log gets real copies, because the first write to a cloned block has to
        find new space for it, which would slow every commit."""
        source, target = self.loaded(db), os.path.join(self.work, self.name(db, "copy"))
        run(["cp", "-a", "--reflink=" + ("never" if full else "auto"), source, target])
        for log in db.get("log_dirs") or []:
            found = glob.glob(os.path.join(glob.escape(source), log))
            if not found:
                raise Trouble("failed", f"it has no log at {log}, so its writes would be timed on a clone")
            for path in found:
                clone = os.path.join(target, os.path.relpath(path, source))
                delete(clone)
                run(["cp", "-a", "--reflink=never", path, clone])
        run(["sync", "-f", target])
        for path in (os.path.join(root, n) for root, _, names in os.walk(target) for n in names):
            with open(path, "rb") as f:
                os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        try:
            yield target
        finally:
            delete(target)

    def loaded(self, db):
        return os.path.join(self.work, f"{self.size}-{served_by(db)}")

    # ------------------------------------------------------------ the steps

    def load(self, db):
        """Load the data, and compare every table's rows and sums with the CSV files."""
        began, data, disk = time.time(), self.loaded(db), os.stat(self.work).st_dev
        if data in self.is_loaded:  # by the other way of asking the same server
            return
        if os.path.exists(data):
            raise Trouble("never started", f"it asks the same server as {served_by(db)}, and that one couldn't be loaded")
        os.makedirs(data)
        if db.get("plain_csv"):  # the files without their first line
            os.makedirs(os.path.join(self.csv, "plain"))
            for path in glob.glob(os.path.join(glob.escape(self.csv), "*.csv")):
                with open(os.path.join(self.csv, "plain", os.path.basename(path)), "w") as f:
                    run(["tail", "-n", "+2", path], stdout=f)
        how = {"memory": LOADING_MEMORY, "more": ["-v", f"{self.csv}:/csv:ro"]}
        for step in db.get("prepare") or []:
            made = run([*self.docker(db, self.name(db, "prepare"), data, self.args.work_cores, **how), "--rm", *(["--entrypoint", step["entrypoint"]] if step.get("entrypoint") else []),
                        db["image"], *(step.get("args") or [])], MOST_SECONDS[self.size], check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if made.returncode:
                raise Trouble("never started", f"preparing it ended with exit code {made.returncode}", made.stdout.splitlines()[-20:])
        ours = {"data": data, "cores": self.args.work_cores} | ({"memory": LOADING_MEMORY} if db.get("embedded") else {})
        with self.server(db, data, self.args.work_cores, **how):
            found = self.ask(db, "load", "-csv", self.csv, "-disk", f"{os.major(disk)}:{os.minor(disk)}", **ours)
            totals = self.ask(db, "totals", **ours)
        if off := off_by(totals, read_json(os.path.join(self.pool, "totals.json"))):
            raise Trouble("has the wrong rows", f"totals are off by {off}")
        found["seconds"] = round(time.time() - began)
        # Hemolith leaves its log as it is when it stops, and goes through it at every start. Each timing starts from a copy, so clear it once, here
        for _ in range(2 if db.get("start_clears_log") else 0):
            with self.server(db, data, self.args.work_cores, **how) as server:
                found["up_after"] = round(server.up_for(), 1)
        self.run["databases"][db["name"]]["load"] = found | {"files": folder_size(data)}
        self.is_loaded.add(data)

    def check(self, db, plant=None):
        """Ask every question in the pool, and let the oracle mark the answers. Then try orders that have to be refused."""
        asked = [w for w in self.spec["workloads"] if w not in self.spec["writes"] and w not in (db.get("cannot") or {})]
        answers = os.path.join(self.work, self.name(db, "answers"))
        os.makedirs(answers)
        with self.copy(db) as data, self.server(db, data, self.args.quiet_cores):
            r = run(self.client(db, "ask", "-out", answers, "-clients", "8", "-workloads", ",".join(asked), *(["-plant", plant] if plant else []), data=data), MOST_SECONDS[self.size],
                    check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            print(r.stdout, end="", flush=True)
            last = (r.stderr.strip().splitlines() or ["it said nothing"])[-1][:300]
            if r.returncode and not re.search(r"[0-9]+ wrong answers$|couldn't be answered$", last):
                raise Trouble("stopped answering" if r.returncode == HUNG else "failed", last)
            rules = self.ask(db, "rules", data=data)
        # What it couldn't do has no answers to mark. The rest still has to be right
        cannot = dict(line.removeprefix("CAN'T ").split(": ", 1) for line in r.stdout.splitlines() if line.startswith("CAN'T "))
        if not (left := [w for w in asked if w not in cannot]):
            raise Trouble("couldn't do everything", "; ".join(cannot.values())[:600])
        marked = run(["taskset", "-c", self.args.work_cores, "python3", os.path.join(self.tools, "oracle.py"), "compare", "--csv", self.csv, "--pool", self.pool, "--got", answers,
                      "--only", ",".join(left)], MOST_SECONDS[self.size], check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wrong = {}
        for line in marked.stdout.splitlines():
            if line.startswith("  WRONG "):
                wrong.setdefault(line.split()[1].rstrip(":"), line.strip()[:200])  # one for each workload is enough to say
        if marked.returncode or marked.stderr or last.endswith("wrong answers"):
            raise Trouble("gave a wrong answer", "; ".join(wrong.values()) or f"the client said: {last}. The marking said: {(marked.stderr or marked.stdout)[-300:]}")
        if rules["problems"]:
            raise Trouble("broke a rule", "; ".join(rules["problems"]))
        self.run["databases"][db["name"]]["check"] = {"marked": marked.stdout.strip().splitlines(), "refused": rules["tried"]}
        for w, why in cannot.items():  # the rest can still be timed
            self.failed(self.check, db, Trouble("couldn't do everything", why[:600]), [w])
        out = {w for x in self.run["failed"] if x["database"] == db["name"] for w in x["workloads"]}  # also what it couldn't do with the tiny data
        self.may_time[db["name"]] = [w for w in self.run["wanted"][db["name"]] if w not in out and w not in self.spec["writes"]]

    def count_flushes(self, db, extra=()):
        """Count the flushes that Linux sees while one client saves 150 of each kind of write. A write is only saved once it has been flushed."""
        embedded = db.get("embedded")
        with self.copy(db) as data, self.server(db, data, self.args.quiet_cores, extra=() if embedded else extra) as server:
            name = self.name(db, "commits")
            p = begin([*self.client(db, "commits", "-n", "150", data=data, name=name), *(extra if embedded else ())], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            expect(p, "BEGIN", STUCK_SECONDS)
            pids = text_of(os.path.join((server or Server(name)).group(), "cgroup.procs")).split()
            trace = Server(self.name(db, "strace"))
            tracer = begin(["docker", "run", "--name", trace.name, "--label", f"baselines.run={RUN}", "--pid", "host", "--cap-add", "SYS_PTRACE", "--security-opt", "seccomp=unconfined",
                            "-v", f"{self.work}:/out", TOOLS, "strace", "-f", "-qq", "-e", "trace=fsync,fdatasync",
                            "-o", "/out/flushes.txt", *(x for pid in pids for x in ("-p", pid))], stderr=subprocess.DEVNULL)
            wait_for_trace(pids, tracer)
            p.stdin.write("GO\n")
            p.stdin.flush()
            commits = sum(json.loads(expect(p, "END", STUCK_SECONDS)[-1]).values())
            run(["docker", "stop", "-s", "INT", "-t", "10", trace.name], stdout=subprocess.DEVNULL)
            tracer.wait(60)
            p.stdin.close()
            if p.wait(60):
                raise Trouble("failed", f"the client ended with exit code {p.returncode} after its writes")
        flushes = flushes_in(text_of(os.path.join(self.work, "flushes.txt")))
        if flushes < commits:
            raise Trouble("didn't flush every commit", f"{commits} commits, and only {flushes} flushes")
        self.run["databases"][db["name"]]["flushes"] = {"commits": commits, "flushes": flushes}
        self.may_time[db["name"]] += [w for w in self.run["wanted"][db["name"]] if w in self.spec["writes"]]

    def time(self, db, workloads, plant=None, settle=None):
        """Get a server ready and warm on the quiet cores. Take the lock, move both to the timing cores, measure, and let go. Then look whether any write got lost."""
        a, write_ = self.args, workloads[0] in self.spec["writes"]
        (repeats, seconds, warm), settle = self.preset["writes" if write_ else "reads"], settle or self.preset["settle"]
        results, name = os.path.join(self.work, self.name(db, "results")), self.name(db, "client")
        os.makedirs(results)
        disk, embedded = os.stat(self.work).st_dev, db.get("embedded")
        own, theirs = (",".join(map(str, core_list(c))) for c in (a.client_cores, a.server_cores))
        # Writing to a clone can be slower. A full copy of the large data would take too long, so there it's a clone for every database
        with self.copy(db, full=write_ and a.size != "large") as data, self.server(db, data, a.quiet_cores) as server:
            settings = self.ask(db, "settings", data=data)
            p = begin(self.client(db, "time", "-workloads", ",".join(workloads), "-clients", ",".join(map(str, a.clients)), "-repeats", str(repeats), "-seconds", str(seconds), "-warm", str(warm),
                                  "-settle", str(settle), "-limit", str(a.limit), "-out", results, "-disk", f"{os.major(disk)}:{os.minor(disk)}",
                                  *(["-cores", theirs, "-cgroup", "/sys/fs/cgroup"] if embedded else ["-cores", f"{theirs},{own}", "-client-cores", own, "-cgroup", server.group()]),
                                  *(["-plant", plant] if plant else []), data=data, name=name), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            expect(p, "READY", len(workloads) * (3 * settle + 180) + 600)
            box, planned = server or Server(name), sum(map(self.seconds_for, workloads)) + len(workloads)
            with held(a.lock):
                box.move(a.server_cores)
                if not embedded:
                    move_process(p.pid, a.client_cores)
                p.stdin.write(f"GO {max(0, LONGEST_TURN - planned):.0f}\n")  # what's left of the turn is for repeating what a freeze of the machine spoiled
                p.stdin.flush()
                expect(p, "DONE", LONGEST_TURN + 8)
                memory = memory_of(box.group())
                box.move(a.quiet_cores)
            p.stdin.close()
            if p.wait(60):
                raise Trouble("failed", f"the client ended with exit code {p.returncode} after its timings")
            found = read_json(os.path.join(results, "measurements.json"))
            if server and (gone := server.ended()):  # reads from a server that has gone are only errors, and fast ones
                raise gone
            balance = self.balance(db, data, os.path.join(results, "ledger.json")) if write_ else None
        for m in found:
            m |= {"database": db["name"], "void": why_void(m, balance), "notes": notes_on(m), "balance": balance, "memory": memory, "settings": settings}
            say(f"{db['name']} {m['workload']} {clients([m['clients']])}: " + ("VOID, " + "; ".join(m["void"]) if m["void"] else f"{rate(speed(m))} a second. {'; '.join(m['notes'])}"))
        self.run["results"] += found

    def balance(self, db, data, ledger):
        """After writing: do the counts, the sums, each product's stock and each new line match what the client was told, and can a sample be read back?"""
        quick = self.args.size == "large"  # adding up every loaded row again would take too long there, so only count those and add up the new ones
        got = {k: v for what in ("changes" if quick else "totals", "rows") for k, v in self.ask(db, what, data=data, cores=self.args.work_cores).items()}
        want = json.loads(capture(["taskset", "-c", self.args.work_cores, "python3", os.path.join(self.tools, "oracle.py"), "after", "--csv", self.csv, "--pool", self.pool, "--ledger", ledger,
                                   *(["--changes"] if quick else [])], seconds=MOST_SECONDS[self.size]))
        back = self.ask(db, "readback", "-ledger", ledger, data=data)
        return {"off_by": off_by(got, want), "wrong_rows": back["wrong"], "read_back": back["checked"], "unknown": read_json(ledger)["unknown"]}


def machine(folder):
    cpu = next((line.split(":", 1)[1].strip() for line in text_of("/proc/cpuinfo").splitlines() if line.startswith("model name")), "unknown")
    return {"processor": cpu, "cores": os.cpu_count(), "memory_gb": round(int(re.search(r"MemTotal:\s+(\d+)", text_of("/proc/meminfo"))[1]) * 1024 / 1e9), "kernel": platform.release(),
            "file_system": capture(["findmnt", "-no", "FSTYPE", "-T", folder]).strip()}


def move_process(pid, cores):
    for _ in range(2):  # twice, in case a thread started meanwhile
        for task in os.listdir(f"/proc/{pid}/task"):
            with contextlib.suppress(ProcessLookupError):
                os.sched_setaffinity(int(task), core_list(cores))


def memory_of(group):
    """The most it has used, after making sure that Linux really applies the cap."""
    number = lambda name: text_of(os.path.join(group, name)).strip()
    if (number("memory.max"), number("memory.swap.max")) != (str(MEMORY), "0"):
        raise Trouble("had another memory cap", f"{number('memory.max')} bytes, and {number('memory.swap.max')} of swap")
    return int(number("memory.peak"))


def flushes_in(trace):
    """How many flushes worked. A call that another thread interrupts is on two lines, and only the second says how it ended."""
    return len(re.findall(r"\b(?:fsync\(|fdatasync\(|(?:fsync|fdatasync) resumed).*= 0$", trace, re.MULTILINE))


def wait_for_trace(pids, tracer):
    """Wait until every thread of these processes is being traced. Docker can take minutes to start strace on a busy disk."""
    until = time.time() + 300
    while time.time() < until and tracer.poll() is None:
        states = []
        for path in (p for pid in pids for p in glob.glob(f"/proc/{pid}/task/*/status")):
            with contextlib.suppress(OSError):  # that thread has ended
                states.append("TracerPid:\t0\n" in text_of(path))
        if states and not any(states):
            return
        time.sleep(0.1)
    raise Trouble("failed", "strace couldn't watch every thread, so nobody knows whether it flushes")


# ---------------------------------------------------------------- what a measurement is worth


def speed(m):
    return statistics.median(r["per_second"] for r in m["repeats"])


def spread(m):
    speeds = [r["per_second"] for r in m["repeats"]]
    return (max(speeds) - min(speeds)) / speed(m) if speed(m) else 0.0


def with_thrown_away(m):
    """The median if the repeats that a freeze of the machine spoiled had counted too, if that's more than a tenth away."""
    both = statistics.median(r["per_second"] for r in m["repeats"] + (m.get("thrown_away") or []))
    return both if abs(both - speed(m)) > 0.1 * speed(m) else None


def still_climbing(settling):
    """Were requests still getting cheaper when settling ended? That's the client's own rule: did one of the last three stretches beat the best one before
    them by more than 5%, in processor time or in disk reads for each request?"""
    best = lambda part, cost: min(s[cost] for s in part)
    before, last = settling[:-3], settling[-3:]
    return bool(before) and (best(last, "cpu_us") < 0.95 * best(before, "cpu_us") or best(last, "reads") < min(0.95 * best(before, "reads"), best(before, "reads") - 0.05))


def failures(m):
    """How many requests failed while it was timed, and while it warmed up. And their share of all, in the worse of the two."""
    warm = m.get("warming") or {"errors": 0, "timeouts": 0, "requests": 0}  # older results only have it in the client's output
    timed, before = (max(x["errors"], x["timeouts"]) for x in (m, warm))
    answered = sum(r["requests"] for r in m["repeats"] + (m.get("thrown_away") or []))
    return timed, before, max(n / max(1, n + good) for n, good in ((timed, answered), (before, warm["requests"])))


def why_void(m, balance):
    """Why nobody may use a figure. A mistake in our own client can do any of these too."""
    silent = sum(r["requests"] == 0 for r in m["repeats"] + (m.get("thrown_away") or []))
    out = [f"{m['wrong']} wrong answers"] if m["wrong"] else []
    out += [f"{wrong} wrong answers while it warmed up"] if (wrong := (m.get("warming") or {}).get("wrong")) else []
    timed, before, share = failures(m)
    out += [f"{timed} requests failed, and {before} while it warmed up, which is more than one in a thousand"] if share > MOST_FAILED else []
    if balance:
        off = dict(balance["off_by"])
        out += ["some new order line isn't what was ordered"] if off.pop("line_marks", 0) else []  # that number says nothing by itself
        stock = [k.removeprefix("stock of ") for k in off if k.startswith("stock of ")]
        out += [f"{len(stock)} products have the wrong stock, such as number {stock[0]}"] if stock else []
        off = {k: n for k, n in off.items() if not k.startswith("stock of ")}
        out += [f"counts are off by {off}"] if off else []
        out += [f"{balance['wrong_rows']} rows were wrong when they were read back"] if balance["wrong_rows"] else []
        out += [f"nobody knows what became of {balance['unknown']} writes"] if balance["unknown"] else []
    out += ["it ran out of orders to delete before one whole repeat"] if not m["repeats"] else []
    return out + ([f"nothing was answered in {silent} repeats"] if silent else [])


def notes_on(m):
    """What a reader must know about a figure before leaning on it."""
    if not m["repeats"]:
        return []
    most = lambda *keys: max(sum(r.get(k) or 0 for k in keys) for r in m["repeats"])
    settled, out = m.get("settling") or [], []
    timed, before, _ = failures(m)
    if timed:
        out.append(f"{timed} requests failed, and {m['timeouts']} of them had no answer in time")
    if before:
        out.append(f"{before} requests failed while it warmed up")
    # Its cores can also be full of other programs' work. SQLite's own work is in the client's figure
    if m["client_cores_allowed"] and max(most("client_cores"), most("client_cores_busy")) > 0.8 * m["client_cores_allowed"] and m["database"] != "sqlite":
        out.append("the client's cores were full, so it may have been the limit")
    if most("other_cores", "stolen_cores") > 0.4:
        took = (("other programs", most("other_cores")), ("the computer that this virtual machine runs on", most("stolen_cores")))
        out.append(" and ".join(f"{who} took up to {n:.1f}" for who, n in took if n >= 0.05) + " of the timing cores")
    if most("frozen_seconds"):
        out.append(f"the machine froze for {most('frozen_seconds'):.1f} s")
    if m.get("thrown_away"):
        both = with_thrown_away(m)
        out.append(f"{len(m['thrown_away'])} frozen repeats were done again" + (f". Counting those too, the median is {rate(both)}" if both is not None else ""))
    if spread(m) > 0.2:
        out.append(f"unsteady ({100 * spread(m):.0f}% spread)")
    if m["clients"] == 32 and settled and speed(m) < settled[-1]["per_second"] / 2:  # it settles with 32
        out.append(f"under half the {rate(settled[-1]['per_second'])} a second it had settled at")
    if still_climbing(settled):
        out.append("still speeding up when timing began, so it may be too slow here")
    elif len(settled) <= 3:
        out.append("settled too briefly to say whether it was warm")
    if m.get("stopped_early"):
        out.append(f"ran out of orders to delete after {len(m['repeats'])} whole repeats")
    return out


def writing(m):
    """How many orders there were when a write's timing began, its longest wait, and the stretches of a second or more in which nobody got an answer. One slow
    client waits that long every time, so for one it has to be ten times the usual."""
    if m is None or m["void"]:
        return "–", "–", "–"
    long, measured = [s["seconds"] for s in m.get("stops") or [] if m["clients"] > 1 or s["seconds"] * 1e6 >= 10 * m["p50_us"]], sum(r["seconds"] for r in m["repeats"])
    return f"{m['orders']:,}" if "orders" in m else "nobody counted", duration(m["slowest_us"]), (f"{sum(long):.1f} s in {len(long)}, of {measured:.0f} s" if long else
                                             "nobody counted" if m.get("stops") is None and m["slowest_us"] >= 1e6 else f"none in {measured:.0f} s")


def earlier(path):
    """The results of an earlier run. Its figures are judged again, because our rules may be stricter now."""
    try:
        run = read_json(path)
        for m in run["results"]:
            m |= {"void": why_void(m, m["balance"]), "notes": notes_on(m)}
            if not (run["databases"][m["database"]]["check"] and run["databases"][m["database"]]["flushes"]):
                raise ValueError(f"nobody checked {m['database']}")
        finished = run["finished"] and run["preset"] != "try"
    except (OSError, ValueError, LookupError, TypeError) as e:
        raise SystemExit(f"NOT STARTED: {path} doesn't have the results of a whole run. {type(e).__name__}: {e}") from None
    if not finished:
        raise SystemExit("NOT STARTED: the earlier run was only a trial, or never finished")
    return run


# ---------------------------------------------------------------- the page


def rate(v):
    return f"{v:,.0f}" if v >= 100 else f"{v:,.1f}"


def duration(us):
    return f"{us / 1e6:.2f} s" if us >= 1e6 else f"{us / 1000:.0f} ms" if us >= 1e4 else f"{us / 1000:.1f} ms"


def clients(counts):
    """Such as "1, 8 or 32 clients"."""
    *most, last = map(str, counts)
    return (f"{', '.join(most)} or " if most else "") + last + (" client" if counts == [1] else " clients")


def one_line(text):
    return " ".join(text.replace("|", "/").replace("`", "'").split())


def program_words(run):
    made = run.get("program")
    return "no Hemolith" if not made else f"commit {made['commit'][:12]}" if made["commit"] else f"a server that was built already ({made['id']})"


def table(header, rows):
    """A Markdown table that also reads well in a terminal."""
    widths = [max(3, *(len(str(r[i])) for r in [header, *rows])) for i in range(len(header))]
    line = lambda r: "| " + " | ".join(str(x).ljust(w) if i == 0 else str(x).rjust(w) for i, (x, w) in enumerate(zip(r, widths))) + " |"
    return [line(header), "| " + " | ".join("-" * w if i == 0 else "-" * (w - 1) + ":" for i, w in enumerate(widths)) + " |", *map(line, rows), ""]


def cell(m):
    """A figure. A void one shows no number, or somebody would copy it."""
    return "–" if m is None else "void" if m["void"] else rate(speed(m)) + ("~" if m["notes"] else "")


def way(m):
    """How a question was asked, if it has been asked in more than one way. The client says so beside the settings. Older results don't, so they never match newer ones."""
    return (m.get("settings") or {}).get(m["workload"])


def change(old, new, write_):
    """How much faster or slower, and a word for it if that's enough to say something. A request that failed may have been a quick one, so then nobody can say."""
    if not old or not new or old["void"] or new["void"] or not speed(old) or not speed(new) or way(old) != way(new) or any(failures(old) + failures(new)):
        return "–", ""
    x, y = speed(old), speed(new)
    word = "" if max(x, y) / min(x, y) - 1 <= MEANS_NOTHING["writes" if write_ else "reads"] else "faster" if y > x else "SLOWER"
    return f"{100 * (y / x - 1):+.0f}%", word


def missing(run, counts, wanted, when):
    """Every figure that was asked for and can't be used."""
    have = {(m["database"], m["workload"], m["clients"]): m for m in run["results"]}
    out = [f"{when}{x['database']}, {x['step']}{' of ' + ', '.join(x['workloads']) if x['workloads'] else ''}: it **{x['kind']}**. {one_line(x['why'])}" for x in run["failed"]
           if x["database"] in wanted and (not x["workloads"] or {*x["workloads"]} & {*wanted[x["database"]]})]
    out += [f"{when}{db}, {w} with {clients([n])}: void, {one_line('; '.join(m['void']))}" for (db, w, n), m in have.items() if m["void"] and w in wanted.get(db, []) and n in counts]
    for db, ws in wanted.items():
        gaps = {}
        for w in ws:
            if gone := [n for n in counts if (db, w, n) not in have]:
                gaps.setdefault(clients(gone), []).append(w)
        out += [f"{when}{db}: there are no figures with {how_many} for {', '.join(where)}" for how_many, where in gaps.items()]
    return out


def page(run, before=None):
    """The page for a run, and whether every figure that was asked for is there and can be used, also in the earlier run, and can be compared with it."""
    counts, dbs, writes, asked = run["clients"], run["databases"], run["writes"], list(dict.fromkeys(w for ws in run["wanted"].values() for w in ws))
    new, old = ({(m["database"], m["workload"], m["clients"]): m for m in r["results"]} for r in (run, before or {"results": []}))
    bad = missing(run, counts, run["wanted"], "") + (missing(before, counts, run["wanted"], "before: ") if before else [])
    bad += dict.fromkeys(f"{db}: {w} can't be compared, because it was asked in another way. Before: {way(old[db, w, n]) or 'nobody kept a note'}. Now: {way(x) or 'nobody kept a note'}"
                         for (db, w, n), x in new.items() if (db, w, n) in old and way(old[db, w, n]) != way(x))
    out = ["# Hemolith timed again" if before else "# How fast each database is", ""]
    if before:
        out += ["**This isn't a comparison of databases.** It shows what has changed between two runs of Hemolith. The others only did a few things now, and their older figures may "
                "come from another day and other settings.", ""]
    if run["preset"] == "try":
        out += ["**This is a rehearsal, to see that everything works. Don't use its figures.**", ""]
    if not run["finished"]:
        out += ["**This run isn't finished.** If it isn't still going, something stopped it.", ""]
    for name, r in (("Before", before), ("Now", run)) if before else (("What was timed", run),):
        (repeats, seconds, _), (n, s, _) = (PRESETS[r["preset"]][kind] for kind in ("reads", "writes"))
        out.append(f"- **{name}:** {program_words(r)}, started {r['started'][:16].replace('T', ' ')} UTC. Each read was measured {repeats} × {seconds:g} s and each write {n} × {s:g} s"
                   + (f", with {', '.join(r['options'])}" if r["options"] else ""))
    m = run["machine"]
    out += [f"- **Machine:** {m['processor']}, {m['cores']} cores, {m['memory_gb']} GB, Linux {m['kernel']}, {m['file_system']}. Servers on cores {run['server_cores']}, the client on "
            f"{run['client_cores']}, {MEMORY >> 30} GB of memory for each server", f"- **Data:** {run['size']}", ""]
    if bad:
        out += ["**What went wrong or is missing:**", "", *(f"- {x}" for x in bad), ""]
    shown = [db for db in dict.fromkeys([OURS, *dbs, *(before["databases"] if before else ())]) if db in dbs or before and db in before["databases"]]
    ours = [db for db in shown if OURS in (db, (dbs.get(db) or before["databases"][db]).get("same_server_as"))]
    header, rows, changes, unsure = [""], [], {db: [] for db in shown}, []
    for db in shown:
        label = (dbs.get(db) or before["databases"][db])["label"]
        header += [label, "ms"] if not before else [f"{label} before", "now", "change", ""] if db in dbs else [f"{label} before"]
    for w, n in itertools.product(asked, counts):
        rows.append([f"{w}, {n}"])
        for db in shown:
            o, x = old.get((db, w, n)), new.get((db, w, n))
            if not before:
                rows[-1] += [cell(x), f"{x['p50_us'] / 1000:,.2f}" if x and not x["void"] else "–"]
            elif db not in dbs or w not in run["wanted"][db]:
                rows[-1] += [cell(o), *([""] * 3 if db in dbs else [])]
            else:
                by, word = change(o, x, w in writes)
                rows[-1] += [cell(o), cell(x), by, word]
                changes[db] += [(f"{db} {w} with {clients([n])} {by}", word)] if by != "–" else []
                unsure += [f"{db} {w} with {clients([n])}"] if o and x and not o["void"] and not x["void"] and any(failures(o) + failures(x)) else []
    if before:
        theirs, mine = (next((d for name, d in r["databases"].items() if OURS in (name, d.get("same_server_as"))), {}) for r in (before, run))
        if other := [words for k, words in (("image", "base image"), ("settings_files", "settings or queries")) if theirs.get(k) != mine.get(k)] + (["options"] if before["options"] != run["options"] else []):
            out += [f"**Careful: Hemolith's {' and '.join(other)} changed too,** so a change may come from there, and not from its program.", ""]
        if before["client"] != run["client"]:
            out += ["**Careful: the client has changed too,** so a change may be the client's. It asked every database now.", ""]
        if moved := [text for db in shown if db not in ours for text, word in changes[db] if word]:
            out += [f"**Careful: the machine or the client isn't as it was.** The other databases haven't changed, and there was {', '.join(moved)}.", ""]
        words = [word for db in ours for _, word in changes[db]]
        out += [f"Of {len(words)} speeds, {words.count('faster')} are faster and {words.count('SLOWER')} are slower by enough to say something. Under the table is how much that is.", ""]
        if unsure:
            out += [f"**Not compared, because requests failed before or now:** {', '.join(unsure)}.", ""]
    out += [f"Requests a second, with {clients(counts)}" + ("" if before else ", and the median time of one request") + ":", "", *table(header, rows)]
    apart = [1 + MEANS_NOTHING[kind] for kind in ("reads", "writes")]
    out += ["`~` means that there's something to know about the figure. The notes below say what." + (" For the older figures, and why one of them is void, see the page of that run." if before else ""), "",
            f"**When two figures are too close to say anything:** if the faster one isn't at least {apart[0]:g} times the other for reads, or {apart[1]:g} times for writes. "
            + (f"So only a change of more than that has a word beside it, and for a read, {100 / apart[0] - 100:.0f}% is enough. " if before else "") +
            "That's a rule of thumb, and no proof. It comes from one pair of short, equal runs on 31 December 2026. They were up to 15% apart for `order_by_id`, and up to 47% for `insert_order`. "
            "Nobody has tried the other workloads twice.", "",
            "**What the times are:** what an app sees, with the client's own work in them.", "",
            *(f"- {d['label']}: {d['asked']}. Isolation: {d['isolation']}." for d in dbs.values()), ""]
    if routes := [w for w in asked if w.endswith("_route")]:
        out += [f"**What isn't checked while timing:** for {' and '.join(f'`{w}`' for w in routes)}, only the length of each route and both its ends. Every step was checked before the timing.", ""]
    if frozen := {db: n for db in dbs if (n := sum(len(m.get("thrown_away") or []) for m in run["results"] if m["database"] == db))}:
        out += [f"**Thrown away and done again, because the whole machine stood still:** {', '.join(f'{n} of the repeats of {db}' for db, n in frozen.items())}.", ""]
    waits = []
    for w, db, n in itertools.product([w for w in asked if w in writes], dbs, counts):
        if w in run["wanted"][db]:
            waits.append([f"{db} {w}, {n}", *(x for r in ([old, new] if before else [new]) for x in writing(r.get((db, w, n))))])
    if waits:
        out += ["**The writes: how many orders there were when the timing began, and the longest waits.** Each database had already written for as long as it took to warm up, and a "
                "faster one also writes more while it's timed. So the writes are drawn in the same way for all, but the IDs, times and statuses differ, and so does the number of orders. A stop is a second or more in which no client got an answer. With one client, it only counts if it's ten times the usual wait.", "",
                *table(["", *(name + when for when in ((" before", " now") if before else ("",)) for name in ("orders", "slowest", "stops"))], waits)]
    ends = [(w, n) for w in asked if any(m.get("to_delete") for m in run["results"] if m["workload"] == w) for n in counts]
    if ends:
        left = lambda m: "–" if m is None else "{:,} of {:,}".format(*m["to_delete"]) if m.get("to_delete") else "nobody counted"
        out += ["**Orders left to delete when each timing ended.** Each of these can only delete a set number of orders. To leave enough for the timing, warming up ends once "
                "`mixed` has deleted half of them, or `delete_order` a quarter. That rule is the same for every database.", "",
                *table(["", *dbs], [[f"{w}, {n}", *(left(new.get((db, w, n))) for db in dbs)] for w, n in ends])]
    loads = [(f"{db}{when}", r["databases"][db]["load"]) for db in dbs for when, r in ((" before", before), (" now" if before else "", run)) if r and (r["databases"].get(db) or {}).get("load")]
    if loads:
        # Older tools counted more in both, under these older names. Beside a new one, that would look like a change
        other_way = lambda x, older: "counted in another way" if older in x else "–"
        out += ["**Loading.** Other programs may have been busy, so this is only a rough guide.", "",
                *table(["", "seconds", "MB on disk", "stops of a second or more", "seconds to start again"],
                       [[name, x["seconds"], round(x["files"] / 1e6) if "files" in x else other_way(x, "bytes"), "nobody counted" if x.get("stops") is None else len(x["stops"]),
                         x.get("up_after", other_way(x, "start_seconds"))] for name, x in loads])]
    out += ["**What to know about each database:**", ""]
    if run["options"]:
        out += [f"- **This run had {', '.join(run['options'])}.** What's said here about a setting is about the usual one."]
    for db, d in dbs.items():
        out += [f"- {d['label']}: `{w}` is left out, because {why}." for w, why in (d["cannot"] or {}).items()] + [f"- {d['label']}: {note}" for note in d["notes"] or []]
        if d.get("check") and d.get("flushes"):
            out.append(f"- {d['label']}, before its timings: every answer it gave was right, {d['check']['refused']} orders that must be refused were, and Linux saw {d['flushes']['flushes']} flushes for {d['flushes']['commits']} commits.")
    if any(d.get("flushes") for d in dbs.values()):
        out += ["", "**What the flushes show:** that a database doesn't skip saving. They don't show which flush belongs to which commit, so others could hide one that's missing. "
                "This page doesn't show either that nothing is lost in a crash. For Hemolith, other tests in this repository try that."]
    said = {}
    for (db, w, n), m in new.items():
        for note in m["notes"] if not m["void"] else ():
            said.setdefault(note, []).append(f"{db} {w} {n}")
    return "\n".join([*out, "", *(["**Notes on the figures:**", "", *(f"- {', '.join(where)}: {note}" for note, where in said.items()), ""] if said else [])]), not bad and bool(run["finished"])


def options():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("commit", help="the commit of Hemolith to build, or the path of a server that's built already")
    p.add_argument("--out", required=True, help="a new folder for the page, results.json and all that's needed on the way. It must be on a real disk")
    p.add_argument("--before", help="the results.json of an earlier run")
    p.add_argument("--wait", action="store_true", help="before the first timing, wait for a file called go in that folder. The machine only has to be quiet from then on")
    p.add_argument("--db", default="hemolith,postgres", help="also neo4j, sqlite, and hemolith-by-hand: the same server as hemolith, asked by a client written by hand")
    p.add_argument("--size", default="small", choices=list(MOST_SECONDS))
    p.add_argument("--preset", default="again", choices=list(PRESETS), help="again takes about 45 minutes with --before, and about 80 without. final measures for longer, and try is only a rehearsal")
    p.add_argument("--workloads", default="", help="only these, with commas between them")
    p.add_argument("--clients", default=[1, 8, 32], type=lambda text: sorted({int(n) for n in text.split(",")}))
    p.add_argument("--opt", action="append", default=[], help="NAME=VALUE for the client, or for a setting that the server starts with, such as log_mb=64")
    p.add_argument("--limit", type=float, default=10, help="seconds before a slow request counts as failed")
    p.add_argument("--server-cores", default="48-51", help="where servers are timed")
    p.add_argument("--client-cores", default="40-47", help="where the client is, while it times them")
    p.add_argument("--work-cores", default="0-23", help="for building, loading and marking")
    p.add_argument("--quiet-cores", default="24-27", help="where a server warms up")
    p.add_argument("--quiet-client-cores", default="28-35", help="where the client is meanwhile")
    p.add_argument("--port-shift", type=int, default=0, help="move the servers' ports, if something else uses them. Stay under 4,600")
    p.add_argument("--lock", default="/mnt/data/databases/.timing.lock", help="held for each timing, up to five minutes at a time. Empty for none")
    p.add_argument("--cache", default="/mnt/data/cache/go", help="for the Go compiler")
    return p


def main(argv=None):
    args = options().parse_args(argv)
    args.out, began = os.path.realpath(args.out), time.time()
    os.environ["PORT_SHIFT"] = str(args.port_shift)  # for the client
    for number in STOPS:
        signal.signal(number, told_to_stop)
    try:
        os.mkdir(args.out)  # a new one, so there's nothing in it that another run made
    except FileExistsError:
        raise SystemExit(f"NOT STARTED: {args.out} is there already") from None
    try:
        good = Bench(args).whole()
    except Stopped:
        say("STOPPED. Nothing of it can be used, so start again with another --out")
        good = False
    except Trouble as t:  # before any database had its turn
        raise SystemExit(f"NOT STARTED: it {t.kind}. {t.why}") from None
    finally:
        TOLD.append("done")  # from here on, being told to stop mustn't cut off the clearing up
        clean = leave_nothing()
        for folder in MINE:
            delete(folder)
        with contextlib.suppress(OSError):  # only if there's nothing in it
            os.rmdir(args.out)
        for number in STOPS:  # it's all cleared up. Python drops our way of taking these when it closes down, and then a second one would change how we end
            signal.signal(number, signal.SIG_IGN)
    page_ = os.path.join(args.out, "page.md")
    if os.path.exists(page_):
        print("\n" + text_of(page_))
    good = good and clean
    say(f"{'ALL DONE' if good else 'NOT ALL OF IT IS RIGHT'} after {(time.time() - began) / 60:.0f} minutes. The page is {page_}")
    sys.exit(0 if good else 1)


if __name__ == "__main__":
    main()
