#!/usr/bin/env python3
"""Builds the data, loads each database, checks every answer, then times them all the same way.

    python3 bench/bench.py all --size small --preset first

Each step can also run alone: build, gen, answers, load, check, safety, clone-test, plant, time, report, outcome, compare.
A step that has already finished is skipped, unless something it depends on has changed or you pass --again. See README.md.
"""

import argparse
import atexit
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
import statistics
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DRIVER_DIR = os.path.join(HERE, "driver")
SETTINGS = os.path.join(HERE, "settings")
TOOLS = "baselines-tools"
MEMORY = 3 << 30
PRESETS = {
    # Only to see that everything works, in minutes. The results say that nobody should use its figures.
    "try": {"repeats": 1, "seconds": 0.5, "warm": 0.2, "settle": 5.0},
    # The warm-up here comes after settling, so it only has to wake things up on the timing cores.
    # Settling stops as soon as requests stop getting cheaper. The most is there for Neo4j on a crowded machine.
    "first": {"repeats": 3, "seconds": 3.0, "warm": 1.0, "settle": 240.0},
    "final": {"repeats": 5, "seconds": 10.0, "warm": 5.0, "settle": 240.0},
}
CLIENTS = [1, 8, 32]
FRIEND_WORKLOADS = {"friends_of_friends", "reachable_3", "shortest_route", "filtered_route", "friend_feed"}
STAND_INS_ASK = ["order_by_id", "customer_orders", "friends_of_friends", "friend_feed"]  # enough to show what the harness and HTTP cost
SIZES = ["tiny", "small", "large"]
SEED = 20261230
NUMBERS = itertools.count()  # so that containers started side by side never share a name
LONGEST_TURN = 290  # seconds. The lock may be held for five minutes at most
HUNG = 3  # how the driver ends when the server has stopped answering
START_SECONDS = 180  # the longest a server may take to start
LOAD_TRIES = 3  # how often one run tries a load that can carry on
NOTE_SECONDS = 20  # how often a load writes down how long it has taken, so that a power cut doesn't make it look shorter
CARRY_ON_START_SECONDS = 3600  # and after a load was cut off, when it first has to go through its log. Giving up would throw away hours of loading
QUIET_SECONDS = 300  # the longest it may leave every request without an answer, while it's loaded or asked every question
# The most minutes one command of the driver may take, for each size. These are far more than any has needed. They're for a server that hangs in a
# way the driver can't notice by itself.
MOST_MINUTES = {"load": (20, 60, 360), "totals": (5, 20, 90), "changes": (5, 20, 90), "readback": (5, 20, 40), "ask": (20, 60, 180), "rules": (3, 5, 10),
                "settings": (1, 1, 2), "commits": (5, 10, 15)}


STOPPING = threading.Event()  # set once we've been told to stop. Work in other threads goes on for a moment, and finds its servers gone


class Stopped(BaseException):
    """Somebody told this run to stop. It isn't a failure of any database, so nothing may take it for one."""


def told_to_stop(number, _):
    """Stop once, however often we're told. systemd and `timeout` can both tell us at the same moment.

    A second signal in the middle of this would wait for ever for the lock inside STOPPING, and later it would cut off the clearing up."""
    signal.signal(number, lambda *_: None)  # and not SIG_IGN, because every command we start would ignore it too
    STOPPING.set()
    raise Stopped(f"told to stop by {signal.Signals(number).name}")  # so containers are stopped on the way out


class Trouble(SystemExit):
    """A step failed. `kind` says how, in words that go in the results."""

    def __init__(self, kind, why=""):
        super().__init__(f"{kind}: {why}" if why else kind)
        self.kind, self.why, self.words = kind, why, getattr(why, "words", {})


class Ended(str):
    """How a server ended, in words. `words` has the parts, and the last lines of its log."""
    words = {}


class CantAddUp(Trouble):
    """A server answers questions about its data, but couldn't add up all of it."""


class SomeFailed(SystemExit):
    """One or more databases failed a step. Each has been written down already, and the others are done."""


def trouble_of(e):
    """Any failure, as a Trouble."""
    t = e if isinstance(e, Trouble) else as_trouble(e)
    t.words = t.words or getattr(e, "words", {})
    return t


def as_trouble(e):
    if isinstance(e, subprocess.TimeoutExpired):
        return Trouble("stopped answering", f"gave up after {e.timeout / 60:.0f} minutes")
    if isinstance(e, subprocess.CalledProcessError):
        words = [w for w in map(str, e.cmd) if w] if isinstance(e.cmd, (list, tuple)) else [str(e.cmd)]
        return Trouble("stopped answering" if e.returncode == HUNG else "failed", f"exit code {e.returncode} from {os.path.basename(words[0])} {' '.join(words[-6:])}"[:300])
    if isinstance(e, SystemExit):
        return Trouble("failed", str(e))
    return Trouble("failed", f"{type(e).__name__}: {e}")


def say(text):
    print(f"{now():%H:%M:%S} {text}", flush=True)


def now():
    return datetime.datetime.now(datetime.timezone.utc)


# The longest that a command may take, in seconds. On a quiet disk these need seconds, but Docker and `sync` wait for whatever else is being written.
MOST_SECONDS = {"docker": 900, "sync": 600, "everything else": 3600}


STARTING = threading.Lock()  # so that clearing up can wait for whatever is just being started
POOLS = {}  # the ID of each set of questions, by its files' names, sizes and times
WRITES = ["insert_order", "place_order", "update_order", "delete_order", "mixed"]  # these need proof that every commit was flushed, and that nothing got lost
CANT_READ = ["database_unavailable", "damaged", "damaged_page", "broken_storage"]  # what Hemolith says when it can't use what was saved
ASKED_FOR = {}  # every container that we asked Docker for, by the process that asks


def begin(command, **kw):
    """Start a program. A thread that goes on after we've been told to stop doesn't get one, because nobody would be left to end it."""
    with STARTING:
        if STOPPING.is_set() and threading.current_thread() is not threading.main_thread():  # that one still has to clear up
            raise Stopped("told to stop, so nothing new is started")
        p = subprocess.Popen(command, text=True, start_new_session=True, **kw)  # a group of its own, so that whatever it starts can end with it
        if command[:2] == ["docker", "run"]:
            ASKED_FOR[p] = command[command.index("--name") + 1]
        elif os.path.basename(command[0]) == "build.sh":  # which names it after itself
            ASKED_FOR[p] = f"baselines-build-{p.pid}"
        return p


def stop_group(pid):
    """Stop a program that we started, and everything that it started itself."""
    for stop in (os.killpg, os.kill):  # the second is for one that has no group of its own
        with contextlib.suppress(ProcessLookupError):
            stop(pid, signal.SIGKILL)


def wait_for(p, seconds):
    """Wait for a program, but never longer than this, and stop it whatever goes wrong here. `subprocess.run` can't do this: it waits for what it
    killed, and a program that waits for the disk can't be killed."""
    try:
        out, err = p.communicate(timeout=seconds)
    except BaseException as e:
        if p not in ASKED_FOR:
            stop_group(p.pid)
        elif isinstance(e, Exception):  # when we're told to stop, `end_children` does it for all of them
            end_asking(p)
        raise
    return subprocess.CompletedProcess(p.args, p.returncode, out, err)


def run(command, check=True, capture_output=False, **kw):
    """Run a command, but not for ever."""
    if capture_output:
        kw |= {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    name = os.path.basename(command[0])
    most = MOST_SECONDS["everything else" if name not in MOST_SECONDS or "build" in command[:2] else name]
    try:
        done = wait_for(begin(command, **kw), most)
    except subprocess.TimeoutExpired:
        what = f"`{' '.join([name, *command[1:2]])}` wasn't done after {most / 60:.0f} minutes, so the disk or Docker is stuck"
        say(f"STUCK: {what}")
        raise Trouble("wasn't tried", what) from None
    if check:
        done.check_returncode()
    return done


def capture(command, **kw):
    return run(command, capture_output=True, **kw).stdout


def read_json(path):
    with open(path) as f:
        return json.load(f)


def matching(folder, pattern):
    """The files in a folder whose names fit, in order. The folder is taken as it is, because a path may have brackets in it."""
    return sorted(glob.glob(os.path.join(glob.escape(folder), pattern)))


def questions_in(pool):
    """Names the exact questions and answers, and says when any of them last changed. It reads the files, because a marker can't tell that somebody
    changed them later. Without any questions, both are None."""
    files = [(p, os.stat(p)) for p in matching(pool, "*")]
    if not files:
        return None, None
    key = tuple((p, s.st_size, s.st_mtime_ns, s.st_ino) for p, s in files)
    if key not in POOLS:
        POOLS[key] = hashlib.sha256("".join(file_id(p) for p, _ in files).encode()).hexdigest()[:12]
    last = max(s.st_ctime for s in [os.stat(pool), *(s for _, s in files)])  # not when they were written, because a copy can keep that
    return POOLS[key], datetime.datetime.fromtimestamp(last, datetime.timezone.utc).isoformat()


def write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".part", "w") as f:
        json.dump(value, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(path + ".part", path)


class Bench:
    def __init__(self, args):
        self.args = args
        self.work = args.work
        self.size = args.size
        self.csv = os.path.join(args.data, args.size)
        self.pool = os.path.join(args.data, args.size + "-answers")
        self.home = os.path.join(args.work, args.size)
        self.bin = os.path.join(args.work, "bin")
        self.driver = os.path.join(self.bin, "driver")
        self.start_seconds = None  # if a server may take longer to start than usual
        self.settle_most = None  # for planting mistakes
        self.swap = 0  # the same
        self.last_problems, self.last_kind = [], "gave a wrong answer"  # what the last check found, and in one of the results' own words
        self.results = args.results or os.path.join(HERE, "results", f"{args.preset}-{args.name}")
        self.raw = os.path.join(self.results, args.size)
        st = os.stat(self.work)
        self.disk = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
        self._spec = None

    # ------------------------------------------------------------ what there is

    @property
    def spec(self):
        if self._spec is None:
            found = json.loads(capture([self.driver, "spec"]))
            if set(found["writes"]) != set(WRITES):
                raise SystemExit(f"the client says that these write: {found['writes']}, and bench.py thinks that it's {WRITES}")
            self._spec = found
        return self._spec

    def databases(self, only_real=False):
        chosen = self.args.db.split(",") if self.args.db else [d["name"] for d in self.spec["databases"]]
        known = {d["name"]: d for d in self.spec["databases"]}
        missing = [c for c in chosen if c not in known]
        if missing:
            raise SystemExit(f"unknown database {missing}; there are {sorted(known)}")
        return [known[c] for c in chosen if known[c]["is_database"] or not only_real]

    def workloads(self, writes=None, db=None):
        names = self.args.workloads.split(",") if self.args.workloads else self.spec["workloads"]
        unknown = set(names) - set(self.spec["workloads"])
        if unknown:
            raise SystemExit(f"unknown workloads {sorted(unknown)}; there are {self.spec['workloads']}")
        if db and not db["is_database"] and not self.args.workloads:
            names = STAND_INS_ASK
        if db:
            names = [w for w in names if w not in (db.get("cannot") or {})]
        return [w for w in names if writes is None or (w in self.spec["writes"]) == writes]

    def data_id(self):
        """Names the exact data. Results from two different data sets must never share a table."""
        with open(os.path.join(self.csv, "manifest.json"), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:12]

    def pool_id(self):
        return questions_in(self.pool)[0]

    def base(self, db):
        return os.path.join(self.home, db["name"], "loaded")

    def done(self, *parts):
        """Path of the marker that says a step has finished."""
        return os.path.join(self.home, "done", "-".join(parts))

    def settings_id(self, db, only=None):
        """Changes when any of a database's settings files does, or any of a few of them."""
        folder, found = os.path.join(SETTINGS, db["name"]), hashlib.sha256()
        if not os.path.isdir(folder):
            return None  # the stand-ins have no settings
        for path in sorted(p for p in glob.glob(os.path.join(glob.escape(folder), "**"), recursive=True) if os.path.isfile(p)):
            name = os.path.relpath(path, folder)
            if only is None or name.split(os.sep)[0] in only:
                found.update(f"{name} {file_id(path)}\n".encode())
        return found.hexdigest()[:12]

    def depends_on(self, step, db=None):
        """Everything that a finished step rests on. If any of it is different now, the step has to run again."""
        if step == "gen":
            return {"size": self.size, "seed": SEED, "generator": file_id(os.path.join(DRIVER_DIR, "gen.go"))}
        out = {"data": self.data_id()}
        if step == "answers":
            return out | {"oracle": file_id(os.path.join(HERE, "oracle.py"))}
        out |= {"image": db.get("image"), "loading": self.settings_id(db, db.get("load_files") or [])}
        how = [o for o in self.args.opt if o.partition("=")[0] in (db.get("load_options") or [])]  # no other option makes a difference to a load
        if self.args.tag and (loaded := self.marker("load", db["name"])):  # a second configuration shares what's loaded, however that was done
            how = (loaded.get("depends_on") or {}).get("loading_options")
        if how:
            out["loading_options"] = how
        if step == "load":
            return out
        out |= {"settings": self.settings_id(db), "options": self.args.opt}
        if db.get("program"):
            out["program"] = file_id(self.program(db))
        if step in ("check", "time") and not self.pool_id():
            raise SystemExit(f"there are no questions in {self.pool}")
        if step == "check":
            return out | {"answers": self.pool_id()}
        if step == "time":
            a = self.args
            return out | {"answers": self.pool_id(), "preset": PRESETS[a.preset] | {"settle": a.settle or PRESETS[a.preset]["settle"]}, "clients": a.clients, "limit": a.limit,
                          "server_cores": a.server_cores, "client_cores": a.server_cores if db.get("embedded") else a.client_cores}
        return out

    def name(self, step, db):
        """What a step's files call a database. A second configuration shares the loaded data, and has its own proofs, timings and failures."""
        return db["name"] + (self.args.tag if step in ("check", "safety", "time") else "")

    def label(self, step, db):
        return db["label"] + (f" ({self.args.tag.strip('+')})" if self.name(step, db) != db["name"] else "")

    def marker(self, *parts):
        with contextlib.suppress(FileNotFoundError, ValueError):
            return read_json(self.done(*parts))
        return {}

    def changed(self, step, db=None):
        """What has changed since a step finished. Empty means it still stands, and None means it never finished."""
        parts = [step, self.name(step, db)] if db else [step]
        if not os.path.exists(self.done(*parts)):
            return None
        kept = self.marker(*parts)
        return differences(kept.get("depends_on"), self.depends_on(step, db)) + (["questions"] if step == "answers" and (self.pool_id() or "none") != kept.get("answers") else [])

    def skip(self, step, db=None):
        what = f"{db['name']}: {step}" if db else step
        changed = self.changed(step, db)
        if changed == [] and not self.args.again:
            say(f"{what} is already done")
            self.show_again(step, db)
            return True
        if changed:
            say(f"{what} was done before, and has to run again because this changed: {', '.join(changed)}")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.done(*([step, self.name(step, db)] if db else [step])))
        return False

    def mark(self, step, db=None, **more):
        """A step has finished. What it found goes in the results as well, and stays here for results that are started later."""
        write_json(self.done(*([step, self.name(step, db)] if db else [step])),
                   {"finished": now().isoformat(), "depends_on": self.depends_on(step, db)} | more)
        if db and "result" in more:
            self.show_again(step, db)

    def show_again(self, step, db):
        """Put what a finished step found in this results folder. Without it, a page made from another run's work would leave the step out."""
        if not db:
            return
        kept = self.marker(step, self.name(step, db))
        path = os.path.join(self.raw, f"{step}-{self.name(step, db)}.json")
        if step == "plant" and "result" in kept:
            self.keep_planted(kept["result"]["planted"])
        elif "result" in kept:
            write_json(path, kept["result"] | {"finished": kept["finished"], "depends_on": kept["depends_on"]})
        self.forget_failure(step, db)

    # ------------------------------------------------------------ what went wrong

    def failure_path(self, step, db=None, workload=None):
        return os.path.join(self.raw, "-".join(filter(None, ["failed", step, db and self.name(step, db), workload])) + ".json")

    def failed(self, step, db, e, workload=None, keep=True):
        """Write down that a step failed, so that the results say it, and go on. `keep` is for a fault that hasn't been kept yet."""
        if STOPPING.is_set():
            return  # we took its server away ourselves
        t = trouble_of(e)
        t.why = self.without_paths(t.why)
        what = ": ".join(filter(None, [db and db["name"], step, workload]))
        say(f"FAILED: {self.size}, {what}. It {t.kind}. {t.why}")
        if keep and db and t.kind in ("never started", "stopped by itself", "stopped answering"):
            self.keep_fault(step, db, t, workload)
        write_json(self.failure_path(step, db, workload), {"size": self.size, "step": step, "database": db and self.name(step, db), "label": db and self.label(step, db),
                                                           "workload": workload, "kind": t.kind, "why": t.why, "when": now().isoformat(timespec="seconds"),
                                                           "program": self.program_made(db) if db else None})

    def keep_fault(self, step, db, t, workload=None):
        """A server that dies or hangs is a fault, also when trying again goes well. A failure is forgotten then, but this stays with the results."""
        if STOPPING.is_set():
            return
        when = now()
        name = "-".join(filter(None, ["fault", step, self.name(step, db), when.strftime("%Y%m%d-%H%M%S-%f")]))
        say(f"{self.size}, {db['name']}: this stays in the results, whatever happens next")
        write_json(os.path.join(self.raw, name + ".json"), {
            "size": self.size, "step": step, "database": self.name(step, db), "label": self.label(step, db), "workload": workload, "kind": t.kind, "why": self.without_paths(t.why),
            "when": when.isoformat(timespec="seconds"), "program": self.program_made(db)}
            | t.words | {"log": [self.without_paths(line) for line in t.words.get("log") or []]})

    def without_paths(self, text):
        """Results get published, and nobody else needs to know where things are on this machine."""
        for path, name in ((self.work, "WORK"), (self.args.data, "DATA"), (os.path.dirname(HERE), "REPO"), (os.path.expanduser("~"), "HOME")):
            for form in {path, os.path.realpath(path)}:
                text = text.replace(form, name) if len(form) > 1 else text
        return text.replace(platform.node(), "MACHINE") if len(platform.node()) > 2 else text

    def forget_failure(self, step, db=None, workload=None):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.failure_path(step, db, workload))

    def for_each(self, step, dbs, job):
        """Do a step for each database that still needs it. One that fails is written down, and doesn't hold up the others."""
        bad = []
        for db in dbs:
            if self.skip(step, db):
                continue
            with contextlib.suppress(FileNotFoundError):  # what an older run found says nothing about this one
                os.unlink(os.path.join(self.raw, f"{step}-{self.name(step, db)}.json"))
            began = time.time()
            say(f"{self.size}, {db['name']}: {step} begins")
            try:
                if step != "load" and db["is_database"] and self.changed("load", db) != []:
                    raise Trouble("wasn't tried", "its data isn't loaded")
                job(db)
            except (Exception, SystemExit) as e:
                self.failed(step, db, e)
                bad.append(db["name"])
            else:
                self.forget_failure(step, db)
                say(f"{self.size}, {db['name']}: {step} took {time.time() - began:.0f} s")
        if bad:
            raise SomeFailed(f"{step} failed for {', '.join(bad)}")

    # ------------------------------------------------------------ files

    def remove(self, path):
        """Delete a folder this program made. Refuses anything outside its own working folder."""
        inside = os.path.realpath(path).startswith(os.path.realpath(self.work) + os.sep)
        if not inside:
            raise SystemExit(f"refusing to delete {path}")
        if os.path.exists(path):
            shutil.rmtree(path)

    def copy(self, source, target, logs, full=False):
        """Clone the files, then replace the clones of log files with real copies.

        The first write to a cloned block has to find new space for it, which would slow every commit.
        """
        self.remove(target)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        run(["cp", "-a", "--reflink=" + ("never" if full else "always"), source, target])
        for log in logs:
            found = glob.glob(os.path.join(glob.escape(source), log))
            if not found:
                raise SystemExit(f"{source} has no log at {log}")
            for path in found:
                clone = os.path.join(target, os.path.relpath(path, source))
                if os.path.isdir(path):
                    shutil.rmtree(clone)
                else:
                    os.unlink(clone)
                run(["cp", "-a", "--reflink=never", path, clone])
        run(["sync", "-f", target])

    @staticmethod
    def evict(folder):
        """Drop these files from Linux's page cache, so nothing left by the load is used for free."""
        for root, _, names in os.walk(folder):
            for n in names:
                fd = os.open(os.path.join(root, n), os.O_RDONLY)
                try:
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                finally:
                    os.close(fd)

    # ------------------------------------------------------------ containers

    def container(self, db):
        return f"baselines-{db['name']}" + (f"-{self.args.port_shift}" if self.args.port_shift else "")

    def docker_args(self, db, data, cores, memory=MEMORY):
        a = ["docker", "run", "--name", self.container(db), "--label", f"baselines.run={os.getpid()}", "--network", "host", "--user", f"{os.getuid()}:{os.getgid()}",
             "--memory", str(memory), "--memory-swap", str(memory + self.swap), "--shm-size", "1g", "--cpuset-cpus", cores,
             "--ulimit", "nofile=65536:65536", "--stop-timeout", "120",
             "-e", f"CORES={len(core_list(self.args.server_cores))}", "-e", f"GOMAXPROCS={len(core_list(self.args.server_cores))}",
             "-v", f"{SETTINGS}:/settings:ro", "-v", f"{self.passwd()}:/etc/passwd:ro"]
        if data:
            a += ["-v", f"{data}:/data"]
        if db.get("needs_pool") or db.get("embedded"):
            a += ["-v", f"{self.driver}:/driver:ro", "-v", f"{self.pool}:/pool:ro"]
        if db.get("program"):
            if not os.path.isfile(self.program(db)):  # Docker would make an empty folder there
                raise Trouble("wasn't tried", "its server isn't built yet. The build step does that")
            a += ["-v", f"{self.program(db)}:/program:ro"]
        for k, v in (db.get("env") or {}).items():
            a += ["-e", f"{k}={v}"]
        return a

    def program(self, db):
        return os.path.join(self.bin, db["name"])

    def passwd(self):
        """Some servers refuse to run as a user the image doesn't know."""
        path = os.path.join(self.bin, "passwd")
        if not os.path.exists(path):
            with open(path, "w") as f:
                f.write(f"root:x:0:0::/root:/bin/sh\nbench:x:{os.getuid()}:{os.getgid()}::/tmp:/bin/sh\n")
        return path

    def image(self, db):
        return TOOLS if db.get("embedded") or db.get("image") == "self" else db["image"]

    def stop(self, db):
        self.make_way(self.container(db))

    def make_way(self, name):
        """Remove a container of ours, also one that a run left behind when it was cut off. Docker can take a minute to make one on a busy disk,
        and then it's there after the run that asked for it has ended."""
        found = capture(["docker", "ps", "-a", "--filter", f"name=^{name}$", "--format", '{{.ID}} {{.Label "baselines.run"}}']).split()
        if not found:
            return
        if len(found) < 2:
            raise Trouble("wasn't tried", f"there's a container called {name} that no run of ours made. Use another --port-shift")
        if still_going(found[1]):
            raise Trouble("wasn't tried", f"another run is using {name}. Use another --port-shift")
        run(["docker", "stop", found[0]], stdout=subprocess.DEVNULL, check=False)  # not by its name, which somebody else's may have by now
        remove_containers(found[0])

    @contextlib.contextmanager
    def server(self, db, data, cores, extra=(), memory=MEMORY):
        """Run a database's server. For one that runs inside the client, or needs no server, this does nothing."""
        if db.get("embedded") or not db.get("image"):
            yield None
            return
        with held_lock(os.path.join(self.work, f"{self.container(db)}.in-use"), False):  # one server of each kind at a time
            with self.running(db, data, cores, extra, memory) as server:
                yield server

    def server_args(self, db):
        """How its server starts. `--opt NAME=VALUE` changes a setting that's already there, for a second configuration."""
        changed = {o.partition("=")[0]: o for o in self.args.opt}
        return [changed.get(a.partition("=")[0], a) if "=" in a else a for a in db.get("args") or []]

    @contextlib.contextmanager
    def running(self, db, data, cores, extra, memory):
        self.stop(db)
        if db.get("password_file"):
            with open(os.path.join(data, db["password_file"])) as f:
                os.environ["BENCH_PASSWORD"] = f.read().strip()  # for the driver
        command = self.docker_args(db, data, cores, memory) + ["-d"]
        if db.get("entrypoint"):
            command += ["--entrypoint", db["entrypoint"]]
        run(command + [self.image(db)] + self.server_args(db) + list(extra), stdout=subprocess.DEVNULL)
        try:
            if not self.wait_until_ready(db):
                raise Trouble("never started", self.how_it_ended(db) or f"it runs, but gave no answer in {self.start_seconds or START_SECONDS} s")
            try:
                yield Server(self.container(db))
            except (Exception, SystemExit) as e:
                # What the driver saw is only the result, if the server has gone.
                if ended := self.how_it_ended(db):
                    raise Trouble("stopped by itself", ended) from e
                e.words = getattr(e, "words", {}) or {"log": self.last_lines(db)}
                raise
            if ended := self.how_it_ended(db):
                raise Trouble("stopped by itself", ended)
        finally:
            self.stop(db)

    def how_it_ended(self, db):
        """Nothing if a server still runs. Otherwise, how it ended and the last it said."""
        state = capture(["docker", "inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}} {{.State.ExitCode}} {{.State.FinishedAt}}", self.container(db)], check=False).split()
        if state[:1] == ["true"]:
            return None
        if not state:
            return Ended("its container is gone")
        last = self.last_lines(db)
        out = Ended(f"exit code {state[2]}" + (", because Linux killed it for going over its memory cap" if state[1] == "true" else "")
                    + (f". The last it said: {last[-1][:200]}" if last else ". It said nothing"))
        out.words = {"ended": state[3][:19] + "+00:00", "exit_code": int(state[2]), "killed_for_memory": state[1] == "true", "log": last}
        return out

    def last_lines(self, db):
        """The end of a server's log. It's printed too, and longer."""
        logs = run(["docker", "logs", "--tail", "40", self.container(db)], check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout
        print(logs, end="", flush=True)
        return [line.strip()[:300] for line in logs.splitlines() if line.strip()][-10:]

    def wait_until_ready(self, db):
        end = time.time() + (self.start_seconds or START_SECONDS)
        while time.time() < end:
            c = self.driver_command(db, "wait", "-seconds", "3")
            with contextlib.suppress(subprocess.TimeoutExpired):  # it took the connection and then said nothing, but it may be ready later
                if wait_for(begin(c, stderr=subprocess.DEVNULL), min(20, max(1, end - time.time()))).returncode == 0:
                    return True
            if capture(["docker", "inspect", "-f", "{{.State.Running}}", self.container(db)]).strip() != "true":
                return False
        return False

    def driver_command(self, db, command, *args, data=None, cores=None, name=None, options=(), memory=MEMORY):
        """The driver runs on the host, or, for an embedded database, in a container with the same memory cap."""
        extra = [*args, "-quiet", str(QUIET_SECONDS)]
        for o in options:
            extra += ["-opt", o]
        if db.get("embedded"):
            a = self.docker_args(db, data, cores or self.args.quiet_cores, memory)
            a[a.index("--name") + 1] = name or f"baselines-{db['name']}-{command}-{os.getpid()}-{next(NUMBERS)}"
            a += ["--rm", "-i", "-v", f"{self.csv}:/csv:ro", "-v", f"{self.home}:/work"]
            return a + ["--entrypoint", "/driver", self.image(db), command, "-db", db["name"], "-data", "/data",
                        "-settings", "/settings", "-pool", "/pool", *extra]
        a = [self.driver, command, "-db", db["name"], "-settings", SETTINGS, "-pool", self.pool, *extra]
        return ["taskset", "-c", cores or self.args.quiet_client_cores] + a

    def inside(self, db, path):
        """A path under the size's folder, as the driver sees it."""
        return path.replace(self.home, "/work", 1) if db.get("embedded") else path

    def drive(self, db, command, *args, data=None, quiet=False, options=(), cores=None, check=True, memory=MEMORY):
        c = self.driver_command(db, command, *args, data=data, options=options, cores=cores, memory=memory)
        r = self.within(db, command, c, stderr=subprocess.PIPE if quiet else None)
        if check and r.returncode:
            if quiet and r.stderr:
                print(r.stderr, file=sys.stderr)
            raise subprocess.CalledProcessError(r.returncode, c, r.stdout)
        return r.stdout

    def most_seconds(self, command):
        return 60 * MOST_MINUTES[command][SIZES.index(self.size)]

    def within(self, db, command, c, **kw):
        """Run the driver, but never for longer than that command could need."""
        try:
            return wait_for(begin(c, stdout=subprocess.PIPE, **kw), self.most_seconds(command))
        except subprocess.TimeoutExpired:
            raise Trouble("stopped answering", f"`{command}` wasn't done after {self.most_seconds(command) / 60:.0f} minutes") from None

    # ------------------------------------------------------------ steps

    def build(self):
        os.makedirs(self.bin, exist_ok=True)
        if not capture(["docker", "images", "-q", TOOLS]).strip() or self.args.again:
            say("building the tools image")
            run(["docker", "build", "-q", "-t", TOOLS, DRIVER_DIR], stdout=subprocess.DEVNULL)
        say("building the client")
        run([os.path.join(DRIVER_DIR, "build.sh"), self.args.cache, self.bin], env=os.environ | {"CORES": self.args.work_cores})
        say("driver built")
        self._spec = None
        for db in self.databases():
            if db.get("program"):
                self.build_program(db)

    def build_program(self, db):
        """Build a server from this repository, or take one that's built already. Keeps which commit it's from, for the results."""
        path = self.program(db)
        if self.args.program:
            new = {"id": file_id(self.args.program), "commit": self.args.program_commit or "", "edited": False, "source": None}
            if not (os.path.exists(path) and file_id(path) == new["id"]):  # a server that's running keeps its file, so this makes a new one
                shutil.copy(self.args.program, path + ".part")
                os.replace(path + ".part", path)
        else:
            new = source_of(os.path.dirname(HERE))
            old = self.program_made(db) or {}
            # A build isn't sure to give the same bytes twice, and other bytes mean that everything has to be checked and timed again.
            if new["source"] and new["source"] == old.get("source") and not self.args.again:
                say(f"{db['name']} is already built from this source, commit {old['commit'][:12]}")
                return
            say(f"building {db['name']}, which takes a few minutes")
            run(["blood", "build", db["program"], "--release", "-o", path + ".part"], cwd=os.path.dirname(HERE))
            os.replace(path + ".part", path)
            new["id"] = file_id(path)
        write_json(path + ".json", new)
        say(f"{db['name']} built: {program_words(new)}")

    def program_made(self, db):
        """What we know about the server's program: the ID of its file, and the commit it was built from. None for a database we don't build."""
        if not db.get("program") or not os.path.exists(self.program(db)):
            return None
        made = {}
        with contextlib.suppress(FileNotFoundError, ValueError):
            made = read_json(self.program(db) + ".json")
        found = file_id(self.program(db))
        return made if made.get("id") == found else {"id": found, "commit": "", "edited": False, "source": None}

    def gen(self):
        if self.skip("gen"):
            return
        began = time.time()
        run(["taskset", "-c", self.args.work_cores, self.driver, "gen", "-size", self.size, "-seed", str(SEED), "-out", self.csv])
        m = read_json(os.path.join(self.csv, "manifest.json"))
        say(f"generated {self.size} in {time.time() - began:.0f} s")
        for name, f in sorted(m["files"].items()):
            print(f"  {name:12} {f['rows']:>12,} rows {f['bytes'] / 1e6:>9,.0f} MB  {f['sha256'][:16]}")
        shutil.copy(os.path.join(self.csv, "manifest.json"), ensure(self.raw))
        self.mark("gen")

    def answers(self):
        if self.skip("answers"):
            return
        began = time.time()
        run(["taskset", "-c", self.args.work_cores, "python3", os.path.join(HERE, "oracle.py"), "answers", "--csv", self.csv,
             "--out", self.pool, "--workers", str(self.args.workers)])
        say(f"right answers worked out in {time.time() - began:.0f} s")
        self.mark("answers", answers=self.pool_id())

    def plain_csv(self):
        folder = os.path.join(self.csv, "plain")
        os.makedirs(folder, exist_ok=True)
        jobs = []
        for path in matching(self.csv, "*.csv"):
            out = open(os.path.join(folder, os.path.basename(path)), "wb")
            jobs.append((begin(["tail", "-n", "+2", path], stdout=out), out))
        for p, out in jobs:
            if p.wait():
                raise SystemExit("couldn't strip the header lines")
            out.close()
        return folder

    def load(self):
        for db in self.databases(only_real=True):
            if not self.can_still_read(db):
                os.unlink(self.done("load", db["name"]))
        self.for_each("load", self.databases(only_real=True), self.load_one)

    def can_still_read(self, db):
        """Can this build of the server use the files that another build loaded? Loading takes hours, so it only happens again if it has to."""
        kept, made = self.marker("load", db["name"]), self.program_made(db)
        if not made or self.args.again or self.changed("load", db) != []:
            return True  # there's nothing to try, or it's loaded again anyway
        by = kept.get("read_by") or [((kept.get("result") or {}).get("program") or {}).get("id")]
        if made["id"] in by:
            return True
        say(f"{self.size}, {db['name']}: another build of the server loaded this, so this one has to answer a question and add up every row")
        try:
            why = self.whats_different(db)
        except CantAddUp as e:
            # Loading it again would end with the same sums. So this goes on the page, and checking every answer comes next.
            say(f"{self.size}, {db['name']}: this server can use what's loaded, but it couldn't add up every row. {e.why}")
            write_json(self.done("load", db["name"]), kept | {"result": (kept.get("result") or {}) | {"not_added_up": self.without_paths(e.why)}})
            return True
        except (Exception, SystemExit) as e:
            # A server that refuses another format may not start at all. One that can't start with nothing in it either is broken, and could load nothing.
            t = trouble_of(e)
            if t.kind not in ("never started", "stopped by itself"):  # a full disk or a stuck Docker says nothing about the files
                say(f"{self.size}, {db['name']}: we couldn't find out whether this server can use what's loaded, so that stays as it is. It {t.kind}. {t.why}")
                return True
            broken = self.why_not_even_empty(db)
            if broken:
                say(f"{self.size}, {db['name']}: this server doesn't work here at all, so what's loaded stays as it is. With nothing in it, it {broken.kind}. {broken.why}")
                return True
            why = f"it {t.kind}. {t.why}. With nothing in it, it does start"
        else:
            say(f"{self.size}, {db['name']}: " + ("something differs" if why else "every table has the same rows and the same sums"))
        if why:
            say(f"{self.size}, {db['name']}: this server can't use what's loaded, so it has to be loaded again: {why}")
            return False
        result = {k: v for k, v in (kept.get("result") or {}).items() if k != "not_added_up"}
        write_json(self.done("load", db["name"]), kept | {"read_by": [*filter(None, by), made["id"]], "result": result | {"added_up_by": made}})
        return True

    def why_not_even_empty(self, db):
        """Start this server with nothing in it. Returns the trouble, if there's any."""
        data = os.path.join(self.home, db["name"], f"empty-{os.getpid()}")
        self.remove(data)
        os.makedirs(data)
        try:
            self.prepare(db, data)
            with self.server(db, data, self.args.quiet_cores):
                return None
        except (Exception, SystemExit) as e:
            return trouble_of(e)
        finally:
            self.remove(data)

    def whats_different(self, db):
        """Ask the shortest question we have an answer for, then count and add up everything. Returns what's wrong, if anything is."""
        data, out = self.fresh(db, f"check-{os.getpid()}"), os.path.join(self.home, db["name"], f"out-{os.getpid()}")
        try:
            with self.server(db, data, self.args.work_cores):
                asked = self.within(db, "ask", self.driver_command(db, "ask", "-out", out, "-clients", "1", "-workloads", "products_by_category", data=data),
                                    stderr=subprocess.PIPE)
                if asked.returncode == HUNG:
                    raise Trouble("stopped answering", asked.stderr.strip()[-300:])
                if asked.returncode:
                    said = [line.strip() for line in (asked.stdout + "\n" + asked.stderr).splitlines() if line.strip()]
                    for line in said:
                        if re.search(r"[0-9]+ wrong answers$", line) or re.search(rf"question [0-9]+: {re.escape(db['name'])}: ({'|'.join(CANT_READ)}): ", line):
                            return line[:300]
                    raise Trouble("failed", (said or ["it said nothing"])[-1][:300])  # such as a full disk, which says nothing about what's loaded
                else:
                    try:
                        return self.wrong_rows(json.loads(self.drive(db, "totals", data=data, cores=self.args.work_cores)))
                    except (Exception, SystemExit) as e:
                        t = trouble_of(e)
                        raise CantAddUp(t.kind, f"It {t.kind}. {t.why}") from e
        finally:
            self.remove(data)
            self.remove(out)

    def load_one(self, db):
        """Load a database, or carry on with a load that was cut off, in this run or an earlier one. It only starts over if the server can't use
        what's there. If it failed for another reason, that would throw away hours of loading."""
        partly = os.path.join(self.home, db["name"], "partly.json")

        def cut_off():
            old = read_json(partly) if os.path.exists(partly) else {}
            return old if db.get("resumes") and os.path.isdir(self.base(db)) and old.get("depends_on") == self.depends_on("load", db) else None

        old = None if self.args.again else cut_off()
        for left in reversed(range(LOAD_TRIES)):
            try:
                return self.load_now(db, partly, old)
            except (Exception, SystemExit) as e:
                t, tried, old = trouble_of(e), old, cut_off()
                if t.kind == "wasn't tried" or not left:
                    raise
                if t.kind == "never started" and tried and old and not self.why_not_even_empty(db):
                    old = None  # it works, but not with these files
                elif not old and not (tried and t.kind == "has the wrong rows"):
                    raise
                self.keep_fault("load", db, t)
                say(f"{self.size}, {db['name']}: the load was cut off. It {t.kind}. {t.why}. "
                    + ("Carrying on with what's loaded so far" if old else "This server can't use what's there, so it's loaded from the start"))

    def load_now(self, db, partly, old):
        """`old` is what's known about the load to carry on with, if there's one."""
        began, data, resume = time.time(), self.base(db), old is not None
        if resume:
            say(f"{self.size}, {db['name']}: an earlier load was cut off after {old['seconds'] / 60:.0f} minutes. This one carries on from there")
        else:
            old = {"seconds": 0, "goes": 0, "programs": []}
            with contextlib.suppress(FileNotFoundError):
                os.unlink(partly)
            self.remove(data)
            os.makedirs(data)
        plain = self.plain_csv() if db.get("plain_csv") else None
        if not resume:
            self.prepare(db, data)
        took = lambda: old["seconds"] + time.time() - began
        made = self.program_made(db)
        programs = [p for p in old["programs"] if made and p["id"] != made["id"]] + [made]
        known = {"depends_on": self.depends_on("load", db), "programs": programs, "goes": old["goes"] + 1}
        so_far = lambda: write_json(partly, known | {"seconds": round(took())})
        if db.get("resumes"):
            so_far()
        if plain:
            shutil.rmtree(plain)
        if db.get("embedded"):
            said = self.drive(db, "load", "-csv", "/csv", "-disk", self.disk, data=data, options=self.args.opt, cores=self.args.work_cores, memory=5 << 30)
            got = json.loads(self.drive(db, "totals", data=data, cores=self.args.work_cores))
        else:
            try:
                with self.server_for_loading(db, data, resume), every(NOTE_SECONDS, so_far if db.get("resumes") else None):
                    said = self.drive(db, "load", "-csv", self.csv, "-disk", self.disk, *(["-resume"] if resume else []), options=self.args.opt, cores=self.args.work_cores)
                    got = json.loads(self.drive(db, "totals", cores=self.args.work_cores))
            finally:
                if os.path.exists(partly):
                    so_far()
        if wrong := self.wrong_rows(got):
            with contextlib.suppress(FileNotFoundError):  # carrying on from wrong rows would give wrong rows again
                os.unlink(partly)
            raise Trouble("has the wrong rows", wrong)
        seconds, cleared = took(), self.clear_log(db, data) if db.get("start_clears_log") else {}
        size = folder_size(data)
        logs = sum(folder_size(found) for p in db.get("log_dirs") or [] for found in glob.glob(os.path.join(glob.escape(data), p)))
        say(f"{db['name']}: loaded in {seconds:.0f} s, {size / 1e9:.2f} GB, of which {logs / 1e9:.2f} GB is its log. Totals agree with the CSV")
        found = json.loads(said) if (said or "").strip() else {}  # some say when the server stopped answering for a while
        self.mark("load", db, result=cleared | {"options": self.args.opt, "seconds": round(seconds), "goes": old["goes"] + 1, "bytes": size, "log_bytes": logs, "totals": got, "program": made, "programs": programs} | found)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(partly)

    def clear_log(self, db, data):
        """A database that leaves its log as it is when it stops has to go through it at every start, and each write test starts from a new copy.
        So start it once, which clears the log, and then once more to see how long a start takes from then on."""
        out = {}
        for what in ("clearing_seconds", "start_seconds"):
            began = time.time()
            with self.server_for_loading(db, data, True):
                out[what] = round(time.time() - began, 1)
        say(f"{db['name']}: a start that cleared its log took {out['clearing_seconds']} s, and the next one {out['start_seconds']} s")
        return out

    def wrong_rows(self, got):
        """What's off, if every table's rows and sums aren't exactly what the CSV files say."""
        want = read_json(os.path.join(self.pool, "totals.json"))
        off = {k: got.get(k, 0) - want.get(k, 0) for k in sorted({*got, *want}) if got.get(k, 0) != want.get(k, 0)}
        return f"totals are off by {off}" if off else None

    def prepare(self, db, data):
        """What a new folder needs before its server can start. Loading isn't timed, so it may use more memory and cores than the measurements do."""
        for step in db.get("prepare") or []:
            c = self.docker_args(db, data, self.args.work_cores, 5 << 30) + ["--rm", "--cpus", "8", "-v", f"{self.csv}:/csv:ro"]
            c[c.index("--name") + 1] += f"-prepare-{self.size}"
            self.make_way(c[c.index("--name") + 1])
            if step.get("entrypoint"):
                c += ["--entrypoint", step["entrypoint"]]
            log = os.path.join(self.home, db["name"], "prepare.log")
            with open(log, "w") as f:
                try:
                    code = wait_for(begin(c + [self.image(db)] + (step.get("args") or []), stdout=f, stderr=f), self.most_seconds("load")).returncode
                except subprocess.TimeoutExpired:
                    raise Trouble("stopped answering", "preparing it took too long") from None
            if code:
                said = text_of(log)[-3000:]
                print(said, file=sys.stderr)
                raise Trouble("never started", f"preparing it failed with exit code {code}. The last it said: {(said.strip().splitlines() or ['nothing'])[-1][:200]}")

    @contextlib.contextmanager
    def server_for_loading(self, db, data, resume=False):
        original, self.start_seconds = self.docker_args, CARRY_ON_START_SECONDS if resume else None
        self.docker_args = lambda *a, **k: original(*a, **k) + ["-v", f"{self.csv}:/csv:ro", "--cpus", "8"]
        try:
            with self.server(db, data, self.args.work_cores, memory=5 << 30):
                yield
        finally:
            self.docker_args, self.start_seconds = original, None

    def check(self):
        """Ask every question in the pool, and let the oracle mark the answers."""
        self.workloads()  # refuses a name it doesn't know, before anything else can hide that

        def job(db):
            if not self.check_one(db):
                raise Trouble(self.last_kind, "; ".join(self.last_problems[:3]) or "the client noticed, and the marking didn't")

        if not self.args.workloads:
            self.for_each("check", self.databases(), job)
            return
        for db in self.databases():  # a check of a few workloads leaves the marker for all of them alone
            job(db)

    def check_one(self, db, plant=None):
        out = os.path.join(self.home, db["name"], "answers")
        self.remove(out)
        os.makedirs(out)
        data = self.fresh(db, f"check-{os.getpid()}") if db["is_database"] else None
        try:
            return self.ask_and_mark(db, plant, out, data)
        finally:
            if data:
                self.remove(data)

    def ask_and_mark(self, db, plant, out, data):
        self.last_problems, self.last_kind = [], "gave a wrong answer"  # not what was wrong with the database before it
        args = ["-out", self.inside(db, out), "-clients", "8"]
        # Everything, unless we were asked for a few or it can't do them all.
        only = ",".join(self.workloads(writes=False, db=db)) if db.get("cannot") else self.args.workloads
        if plant:
            args += ["-plant", plant]
        if only:
            args += ["-workloads", only]
        with self.server(db, data, self.args.quiet_cores):
            c = self.driver_command(db, "ask", *args, data=data, options=self.args.opt)
            asked = self.within(db, "ask", c, stderr=subprocess.PIPE)
            print(asked.stdout, end="")
            print(asked.stderr, end="", file=sys.stderr, flush=True)
            last = (asked.stderr.strip().splitlines() or ["it said nothing"])[-1][:300]
            # An answer that's wrong is for the oracle to mark. Anything else means it didn't get through every question.
            if asked.returncode and not re.search(r"[0-9]+ wrong answers$|couldn't be answered$", last):
                raise Trouble("stopped answering" if asked.returncode == HUNG else "failed", last)
            rules = None
            if data and self.size != "large" and not plant and not self.args.workloads:  # the rules are the same on every size
                rules = json.loads(self.drive(db, "rules", data=data, options=self.args.opt))
        if not db["is_database"]:
            # The stand-ins hand back the expected answers, with made-up people in the middle of each route, so the driver's word has to do.
            if asked.returncode == 0 and not self.args.workloads:
                self.mark("check", db)
            say(f"{db['name']}: " + ("the driver was happy with every answer" if asked.returncode == 0 else f"THE DRIVER FAILED, exit code {asked.returncode}"))
            return asked.returncode == 0
        # What it couldn't do has no answers to mark. The rest still has to be right.
        failed = dict(line.removeprefix("CAN'T ").split(": ", 1) for line in asked.stdout.splitlines() if line.startswith("CAN'T "))
        marked = [w for w in (only or ",".join(self.workloads(writes=False, db=db))).split(",") if w not in failed]
        r = run(["taskset", "-c", self.args.work_cores, "python3", os.path.join(HERE, "oracle.py"), "compare", "--csv", self.csv,
                 "--pool", self.pool, "--got", out, "--only", ",".join(marked) if failed else only], capture_output=True, check=False)
        print(r.stdout[-2500:], end="")
        self.last_problems = [line.strip() for line in r.stdout.split("\n") if "WRONG" in line]
        if rules and rules["problems"]:
            self.last_problems += ["when trying what must be refused: " + p for p in rules["problems"]]
        if r.returncode not in (0, 1) or r.stderr:
            raise SystemExit("the oracle failed: " + r.stderr[-2000:])
        say(f"{db['name']}: " + ("every answer is right" if r.returncode == 0 else "WRONG ANSWERS") + "".join(f". It couldn't do {w}: {why}" for w, why in failed.items()))
        if rules:
            say(f"{db['name']}: tried {rules['tried']} orders that must be refused, and "
                + ("all were" if not rules["problems"] else "WASN'T RIGHT: " + "; ".join(rules["problems"])))
        wrong = r.returncode != 0
        ok = not wrong and not (rules and rules["problems"])
        if ok and asked.returncode and (not failed or last.endswith("wrong answers")):  # also for a workload that failed later on
            say(f"{db['name']}: the oracle found nothing wrong, but THE DRIVER FAILED, exit code {asked.returncode}")
            self.last_problems = [f"the client says {last}, and the marking found nothing"]
            ok, wrong = False, True
        if not plant and not self.args.workloads:
            found = {"answers_checked": r.stdout.strip().split("\n"), "refused": rules and rules["tried"], "broken_rules": rules["problems"] if rules else [], "wrong": not ok, "wrong_answers": wrong, "failed": failed,
                     "not_asked": db.get("cannot") or {}, "client": client_id(), "program": self.program_made(db)}
            if ok and not failed:
                self.mark("check", db, result=found)
            else:  # it isn't finished, but the results need what it did find
                write_json(os.path.join(self.raw, f"check-{self.name('check', db)}.json"), found | {"finished": now().isoformat(), "depends_on": self.depends_on("check", db)})
        self.last_kind = "gave a wrong answer" if wrong else "broke a rule"
        if ok and failed:
            raise Trouble("couldn't do everything", "; ".join(f"{w}: {why}" for w, why in failed.items())[:600])
        return ok

    def fresh(self, db, purpose, full=False):
        """A new copy of the loaded database, out of Linux's cache."""
        changed = self.changed("load", db)
        if changed != []:
            raise SystemExit(f"load {db['name']} first" + (f", because this changed: {', '.join(changed)}" if changed else ""))
        self.clear_leftovers(os.path.join(self.home, db["name"]))
        target = os.path.join(self.home, db["name"], purpose)
        self.copy(self.base(db), target, db.get("log_dirs") or [], full)
        self.evict(target)
        return target

    def clear_leftovers(self, folder):
        """Delete copies left by runs that were killed. A copy's name has its run's process number in it."""
        for name in os.listdir(folder):
            m = re.fullmatch(r"(?:check|safety|timing|out)-([0-9]+)(?:-[0-9]+)?", name)
            if m and not os.path.exists(f"/proc/{m[1]}"):
                with contextlib.suppress(FileNotFoundError):  # another run may be clearing the same one
                    self.remove(os.path.join(folder, name))

    # ------------------------------------------------------------ is saving really on?

    def safety(self):
        self.for_each("safety", self.databases(only_real=True), self.safety_one)

    def safety_one(self, db):
        r = self.count_flushes(db)
        say(f"{db['name']}: {r['commits']} commits, {r['flushes']} flushes ({r['calls']}). "
            + ("Every commit was flushed" if r["ok"] else "NOT ENOUGH FLUSHES"))
        if not r["ok"]:
            raise Trouble("didn't flush every commit", f"{r['commits']} commits, and only {r['flushes']} flushes")
        self.mark("safety", db, result=r | {"program": self.program_made(db)})

    def count_flushes(self, db, unsafe=False, n=150):
        """Count the flush system calls the database makes while one client saves n of each kind of write."""
        data = self.fresh(db, f"safety-{os.getpid()}")
        try:
            return self.flushes_seen(db, data, unsafe, n)
        finally:
            self.remove(data)

    def flushes_seen(self, db, data, unsafe, n):
        extra = (db.get("unsafe_args") or []) if unsafe else []
        embedded = db.get("embedded")
        options = [*self.args.opt, *(["synchronous=OFF"] if embedded and unsafe else [])]
        with self.server(db, data, self.args.quiet_cores, extra=extra):
            name = f"{self.container(db)}-commits" if embedded else self.container(db)
            strace = f"{self.container(db)}-strace"
            for left in (strace, *([name] if embedded else [])):
                self.make_way(left)
            settings = json.loads(self.drive(db, "settings", data=data, options=options))
            p = begin(self.driver_command(db, "commits", "-n", str(n), data=data, name=name, options=options),
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            guard = Guard(p, self.most_seconds("commits"), name if embedded else None)
            expect(p, "BEGIN", guard.why)
            pids = open(os.path.join(cgroup_of(name), "cgroup.procs")).read().split()
            trace = os.path.join(self.home, db["name"], "flushes.txt")
            run(["rm", "-f", trace])
            watch = ["docker", "run", "--rm", "--name", strace, "--label", f"baselines.run={os.getpid()}", "--pid", "host", "--cap-add", "SYS_PTRACE",
                     "--security-opt", "seccomp=unconfined", "-v", f"{os.path.dirname(trace)}:/out", TOOLS, "strace", "-f", "-qq",
                     "-e", "trace=fsync,fdatasync,sync_file_range,msync,openat,pwritev2,sync,syncfs", "-o", "/out/flushes.txt"]
            for pid in pids:
                watch += ["-p", pid]
            tracer = begin(watch, stderr=subprocess.PIPE)
            wait_for_trace(pids, tracer)
            p.stdin.write("GO\n")
            p.stdin.flush()
            expect(p, "END", guard.why)
            saved = json.loads(p.stdout.readline())
            guard.cancel()
            run(["docker", "stop", "-s", "INT", "-t", "10", strace], stdout=subprocess.DEVNULL, check=False)
            tracer.wait()
            p.stdin.close()
            p.wait()
        calls = {}
        # A call another thread interrupts is printed on two lines. Count the first.
        with open(trace) as f:
            for line in f:
                m = re.search(r"\b(fsync|fdatasync|msync|sync|syncfs)\(", line)
                if m and "resumed>" not in line:
                    calls[m[1]] = calls.get(m[1], 0) + 1
        flushes = calls.get("fsync", 0) + calls.get("fdatasync", 0)
        commits = sum(saved.values())
        return {"commits": commits, "by_kind": saved, "flushes": flushes, "calls": calls, "settings": settings, "ok": flushes >= commits}

    # ------------------------------------------------------------ timing

    def counts(self):
        return [int(c) for c in self.args.clients.split(",")]

    def workload_seconds(self):
        p = PRESETS[self.args.preset]
        return len(self.counts()) * (p["warm"] + p["repeats"] * p["seconds"])

    def turns(self, dbs=None):
        """Plan the turns of the timing lock. Each is a list of (database, workloads).

        A turn takes every database in order, one running at a time. Each does a few workloads, and never more than one that
        writes, so every write workload starts from a new copy of the loaded data.

        A run may be stopped before the end, and half a comparison is no use to anyone. So the databases stay level: none is ever more than one
        job ahead of another. The jobs take turns too: something from the shop, a write, and something about friends.

        The large data doesn't fit in memory, and settling one workload pushes out what the last one had warmed up. So there,
        every workload gets a server to itself.
        """
        alone, most = self.size == "large", 3  # each may use 3 GB while it waits
        dbs = self.databases() if dbs is None else dbs
        if not dbs:
            return []
        room = max(1, int(min(self.args.turn, LONGEST_TURN - 15) // self.workload_seconds()))
        if self.args.no_lock:
            room = 10**6  # nothing to share
        # Writing changes the shop, even while warming up, so only questions about friends can share a write's turn.
        writes = [[w] for w in self.workloads(writes=True)]
        shop = [w for w in self.workloads(writes=False) if w not in FRIEND_WORKLOADS]
        friends = [w for w in self.workloads(writes=False) if w in FRIEND_WORKLOADS]
        # Results are only saved after a turn, so with no limit from the lock, a turn that did everything would lose a lot if we were stopped.
        share = 1 if alone else 3 if self.args.no_lock else max(1, room // len(dbs))
        writing = []
        for w in writes:
            now, friends = friends[:share - 1], friends[share - 1:]
            writing.append(now + w)
        in_shares = lambda ws: [ws[i:i + share] for i in range(0, len(ws), share)]
        jobs = [job for one_of_each in itertools.zip_longest(in_shares(shop), writing, in_shares(friends)) for job in one_of_each if job]
        waiting = {}
        for db in dbs:
            mine = self.workloads(db=db)
            left = [(n, [w for w in job if w in mine and not self.timed(db, w)]) for n, job in enumerate(jobs)]
            waiting[db["name"]] = [(n, job) for n, job in left if job]
        out = []
        while any(waiting.values()):
            turn, cells = [], 0
            # Whoever is furthest behind goes first, and a stand-in only gets a place that no database needs.
            for db in sorted((db for db in dbs if waiting[db["name"]]), key=lambda db: (waiting[db["name"]][0][0], not db["is_database"])):
                queue = waiting[db["name"]]
                if (not turn or cells + len(queue[0][1]) <= room) and len(turn) < most:
                    cells += len(queue[0][1])
                    turn.append((db, queue.pop(0)[1]))
            out.append(turn)
        longest = max((sum(len(ws) for _, ws in t) for t in out), default=0) * self.workload_seconds()
        if longest > LONGEST_TURN and not self.args.no_lock:
            raise SystemExit(f"a turn would hold the timing lock for {longest:.0f} s, and the most allowed is {LONGEST_TURN} s")
        return out

    def time(self):
        ready, missing = [], []
        for db in self.databases():
            if not db["is_database"] or self.changed("load", db) == []:
                ready.append(db)
            else:
                missing.append(db)
        for db in missing:
            for w in self.workloads(db=db) if self.args.again else [None]:  # what has to be timed again stays so, also once the data is there
                self.failed("time", db, Trouble("wasn't tried", "its data isn't loaded"), w)
        for db in ready:
            self.forget_failure("time", db)
            for step in ("check", "safety"):  # what the timings rest on goes with them, also into another results folder
                if db["is_database"] and self.changed(step, db) == []:
                    self.show_again(step, db)
        turns = self.turns(ready)
        left = [(db, w) for turn in turns for db, ws in turn for w in ws]
        jobs = sum(len(ws) for t in turns for _, ws in t)
        say(f"{self.size}: {jobs} workloads to time in {len(turns)} turns: about {jobs * self.workload_seconds() / 60:.0f} min measuring, and "
            f"{len(turns) * 1.5:.0f} to {len(turns) * 4} min of copying, starting, settling and checking"
            + ("" if self.args.no_lock else ", plus any wait for the lock"))
        bad, again, starts = {db["name"] for db in missing}, [], {}

        def go(turn):
            """Time these. A few workloads that fail together say nothing about each one, so each is tried once more by itself."""
            turn = [(db, ws) for db, ws in turn if starts.get(db["name"], 0) < 3]
            for r in self.time_turn(turn, keep_going=True) if turn else []:
                name = r.db["name"]
                left[:] = [(db, w) for db, w in left if db is not r.db or w not in r.workloads]
                never = r.trouble is not None and r.trouble.kind == "never started"
                starts[name] = starts.get(name, 0) + 1 if never else 0
                if r.trouble is None:
                    for w in r.workloads:  # and not before there's something better
                        self.forget_failure("time", r.db, w)
                    continue
                if len(r.workloads) > 1:
                    say(f"{name}: {', '.join(r.workloads)} failed together, so each will be tried by itself. It {r.trouble.kind}. {r.trouble.why}")
                    self.keep_fault("time", r.db, r.trouble, ", ".join(r.workloads))
                    for w in r.workloads:  # written down now, because we may be stopped before the second try, and an older figure would count again
                        self.failed("time", r.db, Trouble(r.trouble.kind, f"This was together with others. {r.trouble.why}"), w, keep=False)
                        again.append([(r.db, [w])])
                    continue
                self.failed("time", r.db, r.trouble, r.workloads[0])
                bad.add(name)
            if getattr(self.args, "page_often", False):  # timing takes hours, and what's done has to be of use whenever it's stopped
                self.report()

        for n, turn in enumerate(turns, 1):
            say(f"{self.size}: turn {n} of {len(turns)}: " + "; ".join(f"{db['name']}: {', '.join(ws)}" for db, ws in turn))
            go(turn)
        for n, turn in enumerate(again, 1):  # this list doesn't grow, because each has one workload
            say(f"{self.size}: second try {n} of {len(again)}: {turn[0][0]['name']}: {turn[0][1][0]}")
            go(turn)
        for db, w in left:
            self.failed("time", db, Trouble("wasn't tried", "the server didn't start three times in a row"), w)
            bad.add(db["name"])
        # A wrong answer or a lost write leaves a result, but nobody may take it for one, and the run mustn't end as if all went well.
        paths = [self.result_path(db, w) for db in ready for w in self.workloads(db=db)]
        found = [read_json(p) for p in paths if os.path.exists(p)]
        void = void_results(found)
        for line in void:
            say(f"VOID: {line}")
        for line in (short := incomplete(found)):
            say(f"MISSING: {line}")
        if bad or void or short:
            raise SomeFailed("; ".join(filter(None, [f"timing failed for {', '.join(sorted(bad))}" if bad else "",
                                                     f"{len(void)} results are void, and they're listed above" if void else "",
                                                     f"{len(short)} results aren't whole, and they're listed above" if short else ""])))

    def timed(self, db, workload):
        """Is there already a result worth keeping? If the last try failed, there isn't, whatever an older one left."""
        if self.args.again or not self.stands(db, workload) or os.path.exists(self.failure_path("time", db, workload)):
            return False
        found = read_json(self.result_path(db, workload))["measurements"]
        return not any("void" in m["notes"] for m in found) and {m["clients"] for m in found} >= set(self.counts())  # `stands` compared what was asked for

    def stands(self, db, workload):
        """Was this timed the way that we'd time it now?"""
        path = self.result_path(db, workload)
        f = read_json(path) if os.path.exists(path) else {}
        made = f.get("depends_on")
        return bool(made) and not differences(made | {"answers": asked(f, self.marker("check", self.name("check", db)), self.pool)}, self.depends_on("time", db))

    def result_path(self, db, workload):
        return os.path.join(self.raw, f"time-{self.name('time', db)}-{workload}.json")

    def time_turn(self, turn, keep_going=False, **how):
        """Get everything ready outside the lock, on the quiet cores. Take the lock, measure one at a time, and let go.

        A run that fails keeps its trouble. With `keep_going` the others carry on without it. Otherwise the first trouble ends the turn."""
        runs = [Run(self, db, ws, number=k, **how) for k, (db, ws) in enumerate(turn)]

        def each(step):
            def job(r):
                if r.trouble is None:
                    try:
                        step(r)
                    except (Exception, SystemExit) as e:
                        r.trouble = r.explain(e)
                        r.close()  # its server and its copy are in the way of the rest
                        if not keep_going:
                            raise r.trouble from e
            return job

        try:
            at_once([lambda r=r: each(Run.start)(r) for r in runs])
            waited = time.time()
            with held_lock(self.args.lock, self.args.no_lock):
                waited = time.time() - waited
                began = time.time()
                left = lambda: LONGEST_TURN - (time.time() - began)
                for i, r in enumerate(runs):
                    # Whatever the plan doesn't need can go on repeating what a freeze spoiled.
                    planned = sum(len(x.workloads) for x in runs[i:] if x.trouble is None) * (self.workload_seconds() + 1)
                    spare = 10**6 if self.args.no_lock else max(0, left() - planned)
                    # With no lock to give back, the limit is only for a server that hangs. Repeating what a freeze spoiled can double the time.
                    most = 3 * len(r.workloads) * self.workload_seconds() + 900 if self.args.no_lock else left() + 8
                    each(lambda r: r.measure(time.time() + most, spare))(r)
                held = time.time() - began
            if not self.args.no_lock:
                say(f"held the lock for {held:.0f} s after waiting {waited:.0f} s")
            at_once([lambda r=r: each(Run.finish)(r) for r in runs])
        finally:
            for r in runs:
                r.close()
        return runs

    def time_chunk(self, db, workloads, **how):
        r = self.time_turn([(db, workloads)], **how)[0]
        return r.results, r.balance

    def memory_seen(self, db, server, client_name):
        """The cap that Linux is really applying, read back from the cgroup."""
        if db.get("embedded"):
            group = cgroup_of(client_name)
        elif server:
            group = server.cgroup
        else:
            return None
        cap = int(open(os.path.join(group, "memory.max")).read())
        swap = open(os.path.join(group, "memory.swap.max")).read().strip()
        if cap != MEMORY:
            raise SystemExit(f"{db['name']}: the memory cap is {cap}, expected {MEMORY}")
        if swap != "0":
            raise SystemExit(f"{db['name']}: it may use {swap} bytes of swap, and it must have none")
        own = re.search(r"^anon ([0-9]+)$", text_of(os.path.join(group, "memory.stat")), re.M)
        return {"cap": cap, "swap_cap": swap, "used": int(open(os.path.join(group, "memory.current")).read()),
                # What the program itself holds, without the files that Linux keeps in memory for it, and the most of both together so far.
                "own": int(own[1]) if own else None, "peak": int(text_of(os.path.join(group, "memory.peak"))),
                "times_at_cap": int(re.search(r"^max ([0-9]+)$", text_of(os.path.join(group, "memory.events")), re.M)[1])}

    def balance(self, db, data, out):
        """After writing: do the counts and sums match the ledger, and can we read the rows back?"""
        ledger = os.path.join(out, "ledger.json")
        self.drive(db, "settings", data=data)  # a server that has stopped answering shows here in a minute, and not in an hour
        # Adding up every loaded row again takes Neo4j a quarter of an hour on the large data. There, count everything and add up what's new.
        quick = self.size == "large"
        got = json.loads(self.drive(db, "changes" if quick else "totals", data=data, cores=self.args.work_cores))
        want = json.loads(capture(["taskset", "-c", self.args.work_cores, "python3", os.path.join(HERE, "oracle.py"), "after", "--csv", self.csv,
                                   "--pool", self.pool, "--ledger", ledger, *(["--changes"] if quick else [])]))
        back = json.loads(self.drive(db, "readback", "-ledger", self.inside(db, ledger), data=data))
        unknown = read_json(ledger)["unknown"]
        off = {k: got.get(k, 0) - want.get(k, 0) for k in sorted({*got, *want}) if got.get(k, 0) != want.get(k, 0)}
        ok = not off and not back["wrong"] and not unknown
        say(f"{db['name']}: " + (f"counts and sums balance, and {back['checked']} rows read back" if ok
                                 else f"WRITES DON'T BALANCE: off by {off}, read back {back}, unknown outcomes {unknown}"))
        return {"ok": ok, "off_by": off, "read_back": back, "unknown_outcomes": unknown}

    # ------------------------------------------------------------ mistakes on purpose

    def plant(self):
        """Make each mistake in each database, and show which check notices. Fails if a check stays quiet."""
        places = itertools.cycle(self.args.quiet_sets.split("/"))
        benches = []
        for db in self.databases(only_real=True):
            cores, client = next(places).split(":")
            # Nothing here is a measurement, so it stays on the quiet cores, and one client count will do.
            benches.append(Bench(argparse.Namespace(**vars(self.args) | {
                "db": db["name"], "clients": "8", "workloads": "", "no_lock": True,
                # One order in 100 asks for too much, so half a second may not have any, and there'd be nothing to notice.
                "preset": "first" if self.args.preset == "try" else self.args.preset,
                "server_cores": cores, "client_cores": client, "quiet_cores": cores, "quiet_client_cores": client})))
        bad = []

        def one(b):
            db = b.databases()[0]
            if self.skip("plant", db):
                return
            try:
                if self.changed("load", db) != []:
                    raise Trouble("wasn't tried", "its data isn't loaded")
                b.plant_in_one()
                missed = [c["mistake"] for c in b.caught if c["caught"] is False]
                if missed:
                    raise Trouble("let a planted mistake go unnoticed", "; ".join(missed))
            except (Exception, SystemExit) as e:
                bad.append(db["name"])
                self.failed("plant", db, e)
            else:
                self.mark("plant", db, result={"planted": b.caught, "program": self.program_made(db)})
            finally:
                if getattr(b, "caught", None):
                    self.keep_planted(b.caught)

        at_once([lambda b=b: one(b) for b in benches])
        if bad:
            raise SomeFailed(f"plant failed for {', '.join(sorted(bad))}")

    def keep_planted(self, caught):
        """What the checks caught, for the results. Each database's list takes the place of its older one."""
        path = os.path.join(self.raw, "planted.json")
        with held_lock(os.path.join(self.work, "planted.lock"), False):
            others = [c for c in (read_json(path) if os.path.exists(path) else []) if c["database"] not in {c["database"] for c in caught}]
            write_json(path, others + caught)

    def plant_in_one(self):
        db, self.caught, self.settle_most = self.databases()[0], [], 6

        def note(mistake, check, noticed, detail=""):
            """`noticed` is None for a mistake that can't be made here."""
            self.caught.append({"mistake": mistake, "database": db["name"], "check": check, "caught": None if noticed is None else bool(noticed),
                                "detail": str(detail)[:300]})
            say(f"{'not tried' if noticed is None else 'caught' if noticed else 'MISSED'}: {mistake} on {db['name']}, by {check}. {str(detail)[:200]}")

        def ask(workloads, plant=None):
            """Which of these workloads did the oracle find wrong answers in?"""
            self.args.workloads, self.last_problems = workloads, []
            right = self.check_one(db, plant)
            self.args.workloads = ""
            wrong = {w for w in workloads.split(",") if any(f"WRONG {w}" in line for line in self.last_problems)}
            return set() if right else wrong or {"unknown"}

        def timed(workload, plant=None):
            return self.time_chunk(db, [workload], plant=plant, save=False)

        marking, comparing, after = "the oracle's marking", "comparing every timed answer", "counts after the run"
        every = "order_by_id,customer_orders,friend_feed,shortest_route,filtered_route"
        note("nothing (the same check, with no mistake)", "the oracle's marking staying quiet", not ask(every))
        for mistake, plant, workloads in (
                ("one wrong answer in 90", "wrong-answer", "order_by_id,shortest_route"),
                ("ties go to the lowest ID, not the highest", "wrong-tie", "customer_orders,friend_feed"),
                ("friendships made exactly on the date left out", "date-left-out", "filtered_route"),
                ("friendships made up to a day too early let in", "day-too-early", "filtered_route")):
            if cannot := [w for w in workloads.split(",") if w in (db.get("cannot") or {})]:
                note(mistake, marking, None, f"it can't be asked {' or '.join(cannot)}")
                continue
            wrong = ask(workloads, plant)
            note(mistake, marking, wrong == set(workloads.split(",")), "; ".join(self.last_problems[:1] + self.last_problems[-1:]))
        r, _ = timed("order_by_id", "wrong-answer")
        note("one wrong answer in 90", comparing, r[0]["wrong"] and "void" in r[0]["notes"], r[0]["notes"])
        r, _ = timed("place_order", "oversell")
        note("an order accepted without enough stock", comparing, r[0]["wrong"], r[0]["notes"])
        for mistake, plant, workload, shows in (
                ("a write reported but never sent", "lost-write", "insert_order", "orders"),
                ("an order that lost its lines", "half-order", "place_order", "order_lines"),
                ("lines saved with the wrong product", "wrong-product", "place_order", "line_products"),
                ("a status change reported but never sent", "lost-update", "update_order", "orders on hold")):
            _, b = timed(workload, plant)
            note(mistake, after, not b["ok"] and shows in b["off_by"], b["off_by"])
        self.settle_most = 90  # a stretch can take 20 s on busy cores, and it takes more than three to see a trend
        r, _ = timed("order_by_id", "slow-start")
        self.settle_most = 6
        note("a server timed before it was warm", "speeds while settling", "still speeding up" in r[0]["notes"], r[0]["notes"])
        with a_busy_neighbour(self.args.server_cores):
            r, _ = timed("order_by_id")
        note("another program on the server's cores", "CPU used by others", "other programs took" in r[0]["notes"], r[0]["notes"])
        if not db.get("embedded"):  # an embedded database shares its cores with the client, so there's nothing to notice
            r, _ = timed("order_by_id", "busy-client")
            note("a client with no spare CPU", "client CPU", "client was the limit" in r[0]["notes"], r[0]["notes"])
        self.swap = 1 << 30
        try:
            timed("order_by_id")
            note("a container that may swap", "the caps read back from Linux", False)
        except SystemExit as e:
            note("a container that may swap", "the caps read back from Linux", "swap" in str(e), e)
        self.swap = 0
        if db.get("unsafe_args"):
            f = self.count_flushes(db, unsafe=True)
            note("saving turned off", "counting flushes", not f["ok"], f"{f['commits']} commits, {f['flushes']} flushes")
        elif not db.get("embedded"):
            note("saving turned off", "counting flushes", None, "it has no way to turn saving off")

    def clone_test(self):
        """Does starting from a clone change write speed, compared with a full copy? Takes turns, so a busy moment hits both."""
        out = {}
        for w, full in itertools.product(("insert_order", "place_order"), (False, True, True, False, False, True)):
            for r in self.time_turn([(db, [w]) for db in self.databases(only_real=True)], full_copy=full, save=False):
                for m in r.results:
                    speeds = out.setdefault(f"{r.db['label']} | {w} | {m['clients']}", {"clone": [], "full copy": []})
                    speeds["full copy" if full else "clone"] += [round(x["per_second"], 1) for x in m["repeats"]]
            write_json(os.path.join(self.raw, "clone-test.json"), out)
        for k, v in out.items():
            c, f = statistics.median(v["clone"]), statistics.median(v["full copy"])
            say(f"{k.replace(' |', ',')} clients: clone {c:.0f}/s, full copy {f:.0f}/s, {100 * (c / f - 1):+.0f}%")

    @contextlib.contextmanager
    def quiet_place(self, embedded):
        """Wait for a set of quiet cores that nothing else is settling on, in this run or any other. That also limits how many
        settle at once. An embedded database brings its client's memory use as well, so only one of those settles at a time."""
        with held_lock(os.path.join(self.work, "settling-embedded.lock"), not embedded):
            while True:
                for cores in self.args.quiet_sets.split("/"):
                    with open(os.path.join(self.work, f"settling-{cores.replace(':', '-')}.lock"), "a") as f:
                        try:
                            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            continue
                        yield cores.split(":")
                        return
                time.sleep(0.5)

    # ------------------------------------------------------------ the report

    def report(self):
        write_json(os.path.join(self.results, "machine.json"), machine(self))
        now = {d["name"]: {"image": d.get("image"), "loading": self.settings_id(d, d.get("load_files") or []), "settings": self.settings_id(d),
                           "client": client_id()} for d in self.spec["databases"]}
        text = render(self.results, self.spec, now, self.args.data)
        path = os.path.join(self.results, "README.md")
        with open(path, "w") as f:
            f.write(text)
        say(f"wrote {os.path.relpath(path)}")



def do(args, step, size, part=None):
    """Run one step for one size, and keep how long it took. Part of a step says nothing about the whole, so that isn't kept."""
    part = bool(args.db or args.workloads) if part is None else part
    bench = Bench(argparse.Namespace(**vars(args) | {"size": size}))
    began = time.time()
    getattr(bench, step.replace("-", "_"))()
    path = os.path.join(bench.results, "steps.json")
    steps = read_json(path) if os.path.exists(path) else {}
    if step != "report" and not part and (time.time() - began > 0.5 or step not in steps.get(size, {})):  # a step that was already done takes no time
        steps.setdefault(size, {})[step] = round(time.time() - began, 1)
        write_json(path, steps)


def real_databases(args):
    return args.db or ",".join(d["name"] for d in Bench(args).databases(only_real=True))


def do_all(args, sizes, timing=True):
    """Everything, from an empty folder to a results page. Steps that are already done are skipped, and one that fails doesn't stop the others.
    Without `timing` it's all that doesn't need a quiet machine, and a whole run finds that done. Returns whether all of it worked."""
    state = {"started": now().isoformat(timespec="seconds"), "finished": None, "failed": [], "preset": args.preset}
    # Preparing keeps its state in a file of its own, or it would make an unfinished run look finished
    path = os.path.join(Bench(argparse.Namespace(**vars(args) | {"size": sizes[0]})).results, "all.json" if timing else "prepare.json")
    write_json(path, state)
    do(args, "build", sizes[0])
    say(estimate(args, sizes, timing))
    say(room_on_disk(args, sizes))
    plan = []
    # tiny goes first. It has the cases that would catch a slightly wrong query, and planting mistakes proves that the checks work.
    # Then one size after the other, so that a night that ends too soon still leaves the first one whole.
    for size in dict.fromkeys(["tiny", *sizes]):
        plan += [(size, step) for step in ("gen", "answers", "load", "check")]
        plan += [("tiny", "plant")] if size == "tiny" else []
        plan += [(size, "safety")] if size in sizes else []
        plan += [(size, "time")] if size in sizes and timing else []
    if not timing:  # planting takes longest, and whoever only prepares wants the first size ready in time. A whole run still does it before it times anything
        plan.remove(("tiny", "plant"))
        plan.insert(1 + max(i for i, (size, _) in enumerate(plan) if size == sizes[0]), ("tiny", "plant"))
    useless = set()  # sizes with no data or no answers, where nothing else can be done
    with heartbeat() as beat:
        for n, (size, step) in enumerate(plan, 1):
            if size in useless:
                continue
            beat.now = f"part {n} of {len(plan)}: {size}, {step}"
            say(f"=== {beat.now}")
            # The stand-ins answer from memory, so the size makes no difference to them.
            # Asking for a few workloads only means timing those. Without the whole check none of them would count, and it can't be asked about writes.
            mine = argparse.Namespace(**vars(args) | {"page_often": True, "db": args.db if step != "time" or size == sizes[0] else real_databases(args),
                                                      "workloads": args.workloads if step == "time" else ""})
            bench = Bench(argparse.Namespace(**vars(mine) | {"size": size}))
            try:
                do(mine, step, size, bool(args.db or args.workloads) if step == "time" else None)
            except Stopped:
                do(args, "report", sizes[0])
                raise
            except (Exception, SystemExit) as e:
                if not isinstance(e, SomeFailed):  # those are written down already, one for each database
                    bench.failed(step, None, e)
                say(f"{size}, {step}: {e}. Going on with the rest")
                state["failed"].append(f"{size}, {step}")
                if step in ("gen", "answers"):
                    useless.add(size)
                    say(f"nothing else can be done with the {size} data")
            else:
                bench.forget_failure(step)
            write_json(path, state)
            do(args, "report", sizes[0])  # so that a run that's cut off still leaves a page
    state["finished"] = now().isoformat(timespec="seconds")
    write_json(path, state)
    do(args, "report", sizes[0])
    lines, good = outcome(os.path.dirname(path), args.data) if timing else ([], True)  # older results say nothing about a run that only prepares
    for line in lines[1:]:
        say(line)
    good = good and not state["failed"]
    say("ALL DONE, and everything worked" if good else f"ALL DONE, but not everything is right{'. These steps had failures: ' if state['failed'] else ''}{'; '.join(state['failed'])}. "
        "The results page says what's wrong")
    return good


@contextlib.contextmanager
def every(seconds, what):
    """Do something now and then in the background, meanwhile. Nothing at all if there's nothing to do."""
    done = threading.Event()

    def go():
        while not done.wait(seconds):
            what()

    thread = threading.Thread(target=go, daemon=True)
    if what:
        thread.start()
    try:
        yield
    finally:
        done.set()
        if what:
            thread.join()


@contextlib.contextmanager
def heartbeat(every=300):
    """Say every five minutes that we're still here, and what we're doing. Some steps say nothing for an hour."""
    class Beat:
        now = ""

    beat, done, began = Beat(), threading.Event(), time.time()

    def go():
        while not done.wait(every):
            say(f"... still going, {(time.time() - began) / 3600:.1f} hours in. {beat.now}")

    threading.Thread(target=go, daemon=True).start()
    try:
        yield beat
    finally:
        done.set()


# Seconds each step took for each database on the machine in results, with other work running. Databases load, get checked and have their flushes
# counted one after another, and have their mistakes planted side by side. `start` and `finish` are for one turn of timing, and `settle` is for one
# workload in the slowest database. Nothing has been timed on this large data yet, so its last three are guesses.
STEP_SECONDS = {
    "tiny": {"gen": 1, "answers": 1, "load": {"neo4j": 60}, "check": {"neo4j": 25}, "safety": {"neo4j": 30}, "plant": {"any": 1070}, "start": 30, "settle": 40, "finish": 10},
    "small": {"gen": 2, "answers": 44, "load": {"neo4j": 96, "postgres": 37, "sqlite": 24, "hemolith": 130}, "check": {"any": 170, "neo4j": 260, "hemolith": 360},
              "safety": {"any": 20}, "start": 45, "settle": 120, "finish": 60},
    "large": {"gen": 190, "answers": 200, "load": {"neo4j": 1990, "postgres": 908, "sqlite": 743, "hemolith": 7200}, "check": {"any": 400, "hemolith": 1200},
              "safety": {"any": 80}, "start": 90, "settle": 240, "finish": 240},
}


def usual_seconds(size, step, name):
    took = STEP_SECONDS[size][step]
    return took.get(name, took.get("any", 15)) if isinstance(took, dict) else took


def estimate(args, sizes, with_timing=True):
    """About how long `all` takes for what isn't done yet, from what each step really took."""
    preset, total, parts = PRESETS[args.preset], 0, []
    for size in dict.fromkeys(["tiny", *sizes]):
        s, steps, timing = STEP_SECONDS[size], 0, 0
        b = Bench(argparse.Namespace(**vars(args) | {"size": size, "db": args.db if size in (sizes[0], "tiny") else real_databases(args)}))
        dbs = b.databases(only_real=True)
        have = os.path.exists(os.path.join(b.csv, "manifest.json"))  # nothing can be done before there's data
        todo = lambda step, db=None: args.again or not have or b.changed(step, db) != []
        steps += sum(s[k] for k in ("gen", "answers") if todo(k))
        for step in ("load", "check", "plant" if size == "tiny" else "safety"):
            took = [usual_seconds(size, step, db["name"]) for db in dbs if todo(step, db)]
            steps += max(took, default=0) if step == "plant" else sum(took)
        if size in sizes and with_timing:
            for turn in b.turns() if have else Bench(argparse.Namespace(**vars(b.args) | {"again": True})).turns():
                timing += s["start"] + s["finish"] + max(len(ws) for _, ws in turn) * min(s["settle"], args.settle or preset["settle"])
                timing += sum(len(ws) for _, ws in turn) * b.workload_seconds()
        parts.append(f"{size} {steps / 60:.0f} min of preparing and checking" + (f" and {timing / 60:.0f} min of timing" if timing else ""))
        total += steps + timing
    return (f"about {total / 3600:.1f} hours for what isn't done yet: " + ", ".join(parts)
            + ("" if args.no_lock else ". Waiting for the timing lock comes on top"))


# GB on disk. `loaded` is all the databases, and `copies` is the most that the copies of one turn have needed. A clone shares its blocks until they change.
STEP_GB = {"tiny": {"data": 0, "loaded": 7, "copies": 7}, "small": {"data": 0.5, "loaded": 6, "copies": 12}, "large": {"data": 12, "loaded": 110, "copies": 40}}


def room_on_disk(args, sizes):
    """How much space is free, and whether that's enough for what isn't there yet. A full disk in the night would spoil everything after it."""
    need = 0
    for size in dict.fromkeys(["tiny", *sizes]):
        b = Bench(argparse.Namespace(**vars(args) | {"size": size}))
        need += 0 if os.path.exists(os.path.join(b.csv, "manifest.json")) else STEP_GB[size]["data"]
        need += 0 if all(b.changed("load", db) == [] for db in b.databases(only_real=True)) else STEP_GB[size]["loaded"]
    need += max(STEP_GB[size]["copies"] for size in sizes)
    free = shutil.disk_usage(args.work).free / 1e9
    if free < need:
        raise SystemExit(f"this could need {need:.0f} GB more on the disk with {args.work}, and only {free:.0f} GB is free")
    return f"this could need {need:.0f} GB more on the disk, and {free:.0f} GB is free"


def children():
    """The programs that we started and that are still going."""
    found = set()
    for path in glob.glob("/proc/self/task/*/children"):  # Linux lists them for each thread
        with contextlib.suppress(OSError):  # that thread has ended
            found.update(map(int, text_of(path).split()))
    return found


def end_children():
    """Stop every program that we started. A client that lost its server would keep the processors busy for minutes."""
    asking = [p for p in ASKED_FOR if p.poll() is None]
    for child in children() - {p.pid for p in asking}:
        stop_group(child)
    end = time.time() + 60
    for p in asking:
        end_asking(p, end - time.time())


def end_asking(p, most=60):
    """Stop a program that asked Docker for a container, and remove what it got. Docker goes on making a container when nobody waits for it any more,
    so it would turn up after we've looked for ours. It never starts one whose program has ended."""
    end, name = time.time() + most, ASKED_FOR[p]
    try:
        while p.poll() is None and time.time() < end and not ours(name):
            time.sleep(0.2)
    finally:
        stop_group(p.pid)
    remove_ours(name)


def clean_up():
    """Leave no program and no container of ours behind, however this ends."""
    with STARTING:  # whatever a thread was just starting is there now, and nothing more comes
        pass
    end_children()
    left = capture(["docker", "ps", "-aq", "--filter", f"label=baselines.run={os.getpid()}"], check=False).split()
    if left:
        remove_containers(*left)


def still_going(process):
    """Is that number another run of ours, and not one that was cut off and left its container behind?"""
    if not process.isdigit() or int(process) == os.getpid():
        return False
    with contextlib.suppress(OSError):  # it has ended
        command = text_of(f"/proc/{process}/cmdline")
        return any(name in command for name in ("bench.py", "trouble.py", "again.py"))
    return False


def claim(work, alone):
    """A whole run needs its folder to itself, or two would remove each other's data. Returns the claim, which lasts as long as it's kept open."""
    f = open(os.path.join(work, "in-use"), "a")
    try:
        fcntl.flock(f, (fcntl.LOCK_EX if alone else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit(f"NOT STARTED: another run is using {work}. Wait until it's done, or give this one its own --work") from None
    return f


def ours(name):
    """The ID of the container that this very run made under that name, if it's there. Another run's can have the same name."""
    found = capture(["docker", "ps", "-a", "--filter", f"name=^{name}$", "--format", '{{.ID}} {{.Label "baselines.run"}}'], check=False).split()
    return found[0] if len(found) == 2 and found[1] == str(os.getpid()) else None


def remove_ours(name):
    if found := ours(name):
        remove_containers(found)


def remove_containers(*names):
    """Their volumes go too. Some images ask for one that we never use, and it would be left behind, empty."""
    run(["docker", "rm", "-f", "-v", *names], stdout=subprocess.DEVNULL, check=False)


class Run:
    """One database with a few workloads, from a new copy of the data to saved results."""

    def __init__(self, bench, db, workloads, number=0, plant=None, full_copy=None, options=(), save=True):
        self.bench, self.db, self.workloads, self.plant = bench, db, workloads, plant
        self.save = save
        self.options = [*bench.args.opt, *options]
        self.embedded = bool(db.get("embedded"))
        self.tag = f"{os.getpid()}-{number}"
        self.client = f"baselines-{db['name']}-client-{bench.size}-{self.tag}"
        self.write = any(w in bench.spec["writes"] for w in workloads)
        # Writing to a clone can be slower, because each shared block has to be copied first. A full copy of the large data takes too long.
        self.full_copy = self.write and bench.size != "large" if full_copy is None else full_copy
        self.quiet_cores = self.quiet_client = None
        self.results, self.balance, self.proc, self.data, self.server, self.context = [], None, None, None, None, None
        self.settings, self.memory, self.lines, self.out, self.began, self.overran, self.late = {}, None, [], None, time.time(), "", None
        self.trouble = None

    def explain(self, e):
        """Why this run failed. If its server has gone, then that's why, whatever the driver made of it."""
        t = trouble_of(e)
        if self.server and t.kind not in ("never started", "stopped by itself"):
            if ended := self.bench.how_it_ended(self.db):
                return Trouble("stopped by itself", ended)
            t.words = t.words or {"log": self.bench.last_lines(self.db)}
        if self.proc and self.proc.poll() == HUNG or self.overran and t.kind == "failed":
            t.kind, t.why = "stopped answering", self.overran or t.why
        return t

    def start(self):
        with self.bench.quiet_place(self.embedded) as (self.quiet_cores, self.quiet_client):
            self.settle()

    def settle(self):
        b, db = self.bench, self.db
        p = PRESETS[b.args.preset]
        if db["is_database"]:
            self.data = b.fresh(db, f"timing-{self.tag}", self.full_copy)
        self.context = b.server(db, self.data, self.quiet_cores)
        self.server = self.context.__enter__()
        self.out = ensure(os.path.join(b.home, db["name"], f"out-{self.tag}"))
        self.settings = json.loads(b.drive(db, "settings", data=self.data, options=self.options))
        args = ["-workloads", ",".join(self.workloads), "-clients", b.args.clients, "-repeats", str(p["repeats"]),
                "-seconds", str(p["seconds"]), "-warm", str(p["warm"]), "-settle", str(b.settle_most or b.args.settle or p["settle"]),
                "-limit", str(b.args.limit), "-out", b.inside(db, self.out), "-disk", b.disk]
        timing = core_list(b.args.server_cores) + ([] if self.embedded else core_list(b.args.client_cores))
        args += ["-cores", ",".join(map(str, sorted(set(timing))))]
        if not self.embedded:
            args += ["-client-cores", ",".join(map(str, core_list(b.args.client_cores)))]
        if self.embedded:
            args += ["-cgroup", "/sys/fs/cgroup"]
        elif self.server:
            args += ["-cgroup", self.server.cgroup]
        if self.plant:
            args += ["-plant", self.plant]
        cores = self.quiet_cores if self.embedded else self.quiet_client
        self.proc = begin(b.driver_command(db, "time", *args, data=self.data, name=self.client, options=self.options, cores=cores),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        # The driver stops settling by itself. This is for one that can't, and for a server that takes connections and never answers.
        most = len(self.workloads) * (3 * (b.settle_most or b.args.settle or p["settle"]) + 180) + 600
        guard = daemon_timer(most, self.give_up, [f"it was still warming up after {most / 60:.0f} minutes"])
        guard.start()
        try:
            expect(self.proc, "READY", self.why_it_stopped)
        finally:
            guard.cancel()
        self.memory = b.memory_seen(db, self.server, self.client)

    def measure(self, deadline, spare):
        a = self.bench.args
        why = "its measurements took three times as long as they should" if a.no_lock else "its turn with the timing lock was running over"
        guard = daemon_timer(max(1, deadline - time.time()), self.give_up, [why])
        guard.start()
        try:
            if self.embedded:
                move_container(self.client, a.server_cores)
            else:
                if self.server:
                    move_container(self.server.name, a.server_cores)
                move_process(self.proc.pid, a.client_cores)
            self.proc.stdin.write(f"GO {spare:.0f}\n")
            self.proc.stdin.flush()
            self.lines = expect(self.proc, "DONE", self.why_it_stopped, self.look_inside)
        finally:
            guard.cancel()
        self.memory = self.bench.memory_seen(self.db, self.server, self.client)
        if self.server:  # off the timing cores before the next database starts
            move_container(self.server.name, self.quiet_cores)

    def look_inside(self, line):
        """A request is still waiting, long after its burst. Keeps what the server is doing, because the server and its log go away with the turn.
        The second line says whether the server answers on another connection."""
        if line.startswith(("but ", "and ")):
            say(f"{self.db['name']}: {line}")
            if self.late:
                with open(self.late, "a") as f:
                    f.write(line + "\n")
            return
        say(f"{self.db['name']}: a request of {line} is still waiting, 15 s after the end of its burst")
        if not self.server:
            return
        self.late = os.path.join(self.bench.home, f"late-{self.db['name']}-{self.tag}-{time.time():.0f}.txt")
        if self.db["name"] == "hemolith":  # it says in its log how many connections and running requests it has
            run(["docker", "kill", "--signal", "USR1", self.server.name], stdout=subprocess.DEVNULL, check=False)
        with open(self.late, "w") as f:
            f.write(line + "\n" + threads_of(self.server.cgroup))
            f.flush()
            run(["docker", "logs", "--tail", "50", self.server.name], stdout=f, stderr=f, check=False)
        say(f"what the server was doing is in {self.late}")

    def give_up(self, why):
        """It's taking too long, and others are waiting."""
        self.overran = why
        if self.embedded:  # killing docker's own command would leave the container running
            remove_ours(self.client)
        self.proc.kill()

    def why_it_stopped(self):
        code = self.proc.returncode
        if self.overran:
            return f"we stopped it, because {self.overran}"
        if self.embedded and code == 137:
            seen = capture(["docker", "events", "--since", f"{self.began:.0f}", "--until", f"{time.time():.9f}", "--filter", f"container={self.client}",
                            "--format", "{{.Action}}"], check=False).split()
            return "exit code 137: " + ("Linux killed it for going over its memory cap" if "oom" in seen
                                        else "something killed it from outside, and it wasn't the memory cap or our own time limit")
        return f"exit code {code}"

    def finish(self):
        b, db = self.bench, self.db
        self.proc.stdin.close()
        if self.proc.wait(60):
            raise SystemExit(f"{db['name']}: the driver failed")
        if self.server and (ended := b.how_it_ended(db)):  # reads from a server that has gone are only errors, and fast ones
            raise Trouble("stopped by itself", ended)
        for line in self.lines:
            if line.startswith("RESULT"):
                print(f"  {db['name']:9}{line[6:]}", flush=True)
        self.results = read_json(os.path.join(self.out, "measurements.json"))
        if self.write and db["is_database"]:
            self.balance = b.balance(db, self.data, self.out)
            if self.server and (ended := b.how_it_ended(db)):
                raise Trouble("stopped by itself", ended)
        for m in self.results:
            wrote = m["workload"] in b.spec["writes"]
            m["notes"] = verdict(m, self.balance if wrote else None)
        a = b.args
        for w in self.workloads if self.save else ():
            write_json(b.result_path(db, w), {
                "database": b.name("time", db), "label": b.label("time", db),
                "is_database": db["is_database"], "embedded": self.embedded, "isolation": db["isolation"], "workload": w, "size": b.size,
                "preset": a.preset, "options": self.options, "server_cores": a.server_cores,
                "client_cores": a.server_cores if self.embedded else a.client_cores, "memory": self.memory, "settings": self.settings,
                "balance": self.balance if w in b.spec["writes"] else None,
                "flush_us": next((m["flush_us"] for m in self.results if m["workload"] == w and m.get("flush_us")), None),
                "data": b.data_id(), "depends_on": b.depends_on("time", db), "client": client_id(), "program": b.program_made(db), "started_from": "a full copy" if self.full_copy else "a clone",
                "measurements": [m for m in self.results if m["workload"] == w]})

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.context:
            context, self.context = self.context, None
            if self.server:  # it never got that far if the server didn't start
                with contextlib.suppress(Trouble):  # we've looked at how it ended already, before saving anything
                    context.__exit__(None, None, None)
        for folder in (self.data, self.out):
            if folder:
                self.bench.remove(folder)
        self.data = self.out = None


def daemon_timer(seconds, job, args=()):
    """A timer that can't keep this program alive."""
    t = threading.Timer(seconds, job, args)
    t.daemon = True
    return t


class Guard:
    """Stops a driver that takes too long, and says so."""

    def __init__(self, proc, seconds, container=None):
        self.proc, self.seconds, self.container, self.ran_out = proc, seconds, container, False
        self.timer = daemon_timer(seconds, self.stop)
        self.timer.start()

    def stop(self):
        self.ran_out = True
        if self.container:  # killing docker's own command would leave the container running
            remove_ours(self.container)
        self.proc.kill()

    def cancel(self):
        self.timer.cancel()

    def why(self):
        self.cancel()
        if self.ran_out:
            raise Trouble("stopped answering", f"nothing more came in {self.seconds / 60:.0f} minutes")
        return f"exit code {self.proc.returncode}"


def at_once(jobs):
    """Run these side by side, and raise the first failure once all have stopped."""
    failures = []

    def go(job):
        try:
            job()
        except BaseException as e:  # a SystemExit in a thread would otherwise vanish
            failures.append(e)

    # Daemons, because otherwise a run that's told to stop would carry on starting servers.
    threads = [threading.Thread(target=go, args=(j,), daemon=True) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if failures:
        raise failures[0]


@contextlib.contextmanager
def a_busy_neighbour(cores):
    """Two programs that do nothing but use these cores."""
    busy = [begin(["taskset", "-c", cores, "sh", "-c", "while :; do :; done"]) for _ in range(2)]
    try:
        yield
    finally:
        for p in busy:
            p.kill()
            p.wait()


class Server:
    def __init__(self, name):
        self.name = name
        self.cgroup = cgroup_of(name)


# ---------------------------------------------------------------- small helpers


def ensure(folder):
    os.makedirs(folder, exist_ok=True)
    return folder


def file_id(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()[:12]


def differences(old, new):
    """The names of what isn't the same in two sets of things that a step depends on."""
    old = old or {}
    return sorted(k for k in {*old, *new} if old.get(k) != new.get(k))


def core_list(text):
    out = []
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        out += range(int(lo), int(hi or lo) + 1)
    return out


def folder_size(path):
    """Bytes on disk of a folder, or of one file, counting a clone's shared blocks as its own."""
    total = os.lstat(path).st_blocks * 512 if os.path.isfile(path) else 0
    for root, _, names in os.walk(path):
        total += sum(os.lstat(os.path.join(root, n)).st_blocks * 512 for n in names)
    return total


def cgroup_of(container):
    pid = capture(["docker", "inspect", "-f", "{{.State.Pid}}", container]).strip()
    line = open(f"/proc/{pid}/cgroup").read().strip()
    return "/sys/fs/cgroup" + line.split("::", 1)[1]


def move_container(name, cores):
    run(["docker", "update", "--cpuset-cpus", cores, name], stdout=subprocess.DEVNULL)


def move_process(pid, cores):
    for _ in range(2):  # twice, in case a thread started meanwhile
        for task in os.listdir(f"/proc/{pid}/task"):
            with contextlib.suppress(ProcessLookupError):
                os.sched_setaffinity(int(task), core_list(cores))


def expect(proc, word, why=None, late=None):
    """Read lines until this word. Returns the lines before it. If the program stops first, `why` says what happened. `late` gets each line
    that says a request is still waiting for its answer."""
    lines = []
    for line in proc.stdout:
        line = line.rstrip("\n")
        if line == word:
            return lines
        if late and line.startswith("LATE "):
            late(line.removeprefix("LATE "))
            continue
        lines.append(line)
    proc.wait()
    raise SystemExit(f"the driver stopped before saying {word} ({why() if why else f'exit code {proc.returncode}'}): " + "\n".join(lines[-5:]))


def text_of(path):
    with open(path) as f:
        return f.read()


def threads_of(cgroup):
    """What every thread of a server is doing, three times over, and which connections have bytes that nobody has taken.

    Each thread has its state, the processor time it has used, what in Linux it waits for, and the call it's in with its arguments. If they're
    all asleep in all three, it hangs. For a lock, the first argument says which one."""
    pids = text_of(os.path.join(cgroup, "cgroup.procs")).split()
    out = []
    for _ in range(3):
        for task in sorted(glob.glob("/proc/[0-9]*/task/*"), key=lambda t: int(t.rsplit("/", 1)[1])):
            if task.split("/")[2] not in pids:
                continue
            with contextlib.suppress(OSError):
                stat, call = text_of(task + "/stat").rpartition(")")[2].split(), text_of(task + "/syscall").split()
                out.append(" ".join([*task.split("/")[2::2], stat[0], str(int(stat[11]) + int(stat[12])), text_of(task + "/wchan"), *call]))
                if len(call) > 2:
                    out.append("    maybe called from " + " ".join(callers(task.split("/")[2], int(call[-2], 16))))
        out.append("")
        time.sleep(0.5)
    # In hexadecimal: this side, the other side, the state (01 is open, 08 is closed by the other side), and bytes to send:to read.
    out += [" ".join(c[1:5]) for c in (x.split() for x in text_of("/proc/net/tcp").splitlines()[1:]) if c[4] != "00000000:00000000"]
    return "\n".join(out) + "\n\n"


def callers(pid, stack):
    """What on a thread's stack looks like a place in the server's own code, nearest first, as offsets in its file. A build of the same code with
    its symbols kept can put names to them. Some are left over from calls that have ended."""
    code = []
    program = os.readlink(f"/proc/{pid}/exe")
    for line in text_of(f"/proc/{pid}/maps").splitlines():
        part = line.split()
        if part[-1] == program and "x" in part[1]:
            start, end = (int(x, 16) for x in part[0].split("-"))
            code.append((start, end, int(part[2], 16)))
    with open(f"/proc/{pid}/mem", "rb", 0) as memory:
        memory.seek(stack)
        words = memoryview(memory.read(4096)).cast("Q")
    return [f"{w - start + offset:x}" for w in words for start, end, offset in code if start <= w < end][:40]


def wait_for_trace(pids, tracer, seconds=300):
    """Wait until every thread of these processes is being traced. Docker can take minutes to start strace on a busy disk."""
    end = time.time() + seconds
    while time.time() < end and tracer.poll() is None:
        waiting = 0
        for pid in pids:
            for task in glob.glob(f"/proc/{pid}/task/*/status"):
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    if "TracerPid:\t0\n" in open(task).read():
                        waiting += 1
        if not waiting:
            return
        time.sleep(0.1)
    raise SystemExit("couldn't attach strace to every thread" + ("" if tracer.poll() is None else f", because it ended with exit code {tracer.returncode}"))


@contextlib.contextmanager
def held_lock(path, skip):
    """Hold a lock file, the way the flock command does."""
    if skip:
        yield
        return
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def spread(m):
    speeds = [r["per_second"] for r in m["repeats"]]
    mid = statistics.median(speeds)
    return (max(speeds) - min(speeds)) / mid if mid else 0.0


def still_climbing(settling):
    """Were requests still getting cheaper when settling ended? The driver's own rule: did one of the last three stretches beat the
    best before them by more than 5%, in processor time or in disk reads for each request?"""
    if len(settling) <= 3:
        return False
    best = lambda part, cost: min(s[cost] for s in part)
    before, last = settling[:-3], settling[-3:]
    reads = best(before, "reads")
    return best(last, "cpu_us") < 0.95 * best(before, "cpu_us") or best(last, "reads") < min(0.95 * reads, reads - 0.05)


def verdict(m, balance):
    """What a reader must know about a measurement before trusting it."""
    notes = []
    if m["wrong"]:
        notes.append(f"void: {m['wrong']} wrong answers")
    if balance and not balance["ok"]:
        lost = balance.get("off_by") or (balance.get("read_back") or {}).get("wrong") or not balance.get("unknown_outcomes")
        notes.append("void: writes don't balance" if lost else f"void: {balance['unknown_outcomes']} writes had an unknown outcome")
    silent = sum(1 for r in m["repeats"] if r.get("requests") == 0)
    if silent:
        notes.append(f"void: nothing was answered in {silent} of {len(m['repeats'])} repeats")
    if m["timeouts"]:
        notes.append(f"{m['timeouts']} timed out")
    if m["errors"] > m["timeouts"]:
        notes.append(f"{m['errors'] - m['timeouts']} errors")
    busiest = max(r["client_cores"] for r in m["repeats"])
    if m["database"] != "sqlite" and busiest > 0.8 * m["client_cores_allowed"]:
        notes.append("client was the limit")
    elif max(r.get("client_cores_busy", 0) for r in m["repeats"]) > 0.9 * m["client_cores_allowed"]:
        notes.append("client was the limit, because other programs were using its cores")
    # An embedded database's work is all in the client's figure, and the kernel does a little for everyone.
    intruders = max(r.get("other_cores", 0) + r.get("stolen_cores", 0) for r in m["repeats"])
    if intruders > 0.4:
        notes.append(f"other programs took up to {intruders:.1f} of the timing cores")
    frozen = max(r.get("frozen_seconds", 0) for r in m["repeats"])
    if frozen:
        notes.append(f"the machine froze for {frozen:.1f} s")
    if m.get("thrown_away"):
        both = with_thrown_away(m)
        notes.append(f"{len(m['thrown_away'])} frozen repeats run again" + (f". Counting those too, the median is {rate(both)}" if both is not None else ""))
    if spread(m) > 0.2:
        notes.append(f"unsteady ({100 * spread(m):.0f}% spread)")
    settled = m.get("settling") or []
    if m.get("clients") == 32 and settled and statistics.median(r["per_second"] for r in m["repeats"]) < settled[-1]["per_second"] / 2:
        notes.append(f"under half the {rate(settled[-1]['per_second'])} a second it had settled at")
    if still_climbing(settled):
        notes.append("still speeding up when timing began, so it may be too slow here")
    elif len(settled) <= 3:  # or it didn't settle at all
        notes.append("settled too briefly to say whether it was warm")
    if m.get("stopped_early"):
        notes.append("ran out of orders to delete")
    return words_for(notes)


def words_for(notes):
    """All that has to be said about a measurement. If it's void, then only why: the rest has figures in it, and somebody would use them."""
    notes = [n for n in notes if n]
    return "; ".join([n for n in notes if n.startswith("void")] or notes)


def machine(bench):
    cpu = next((l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name")), "unknown")
    memory = int(re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read())[1]) * 1024
    kind = capture(["findmnt", "-no", "FSTYPE", "-T", bench.work]).strip()
    return {"processor": cpu, "cores": os.cpu_count(), "memory_gb": round(memory / 1e9), "kernel": platform.release(), "file_system": kind,
            "server_cores": bench.args.server_cores, "client_cores": bench.args.client_cores, "memory_cap_bytes": MEMORY}


def rate(v):
    return f"{v:,.0f}" if v >= 100 else f"{v:,.1f}"


def ms(us):
    """Milliseconds, with more places for the very short ones."""
    if not us:
        return "0"
    return f"{us / 1000:.3f}" if us < 100 else f"{us / 1000:.2f}" if us < 10_000 else f"{us / 1000:,.0f}"


def cell_time(m, which, needed):
    return ms(m[which]) if m["requests"] >= needed else "–"


def with_thrown_away(m):
    """The median if the repeats that a freeze spoiled had counted too, if that's more than a tenth away. Otherwise None."""
    kept = statistics.median(r["per_second"] for r in m["repeats"])
    both = statistics.median(r["per_second"] for r in m["repeats"] + (m.get("thrown_away") or []))
    return both if abs(both - kept) > 0.1 * kept else None


def shaky(m):
    """Does this deserve a `~`?"""
    settled = m.get("settling") or []
    return (spread(m) > 0.2 or with_thrown_away(m) is not None or still_climbing(settled) or len(settled) <= 3 or bool(m.get("odd"))
            or m.get("errors", 0) > 0 or m.get("timeouts", 0) > 0)


def void_results(files):
    """The results that nobody may use, and why: one line for each database and workload."""
    out = []
    for f in files:
        why = {}
        for m in f["measurements"]:
            for note in m["notes"].split("; "):
                if note.startswith("void: "):
                    why.setdefault(note.removeprefix("void: "), []).append(str(m["clients"]))
        if why:
            off = (f.get("balance") or {}).get("off_by")
            name = f["label"] + "".join(f" with {o}" for o in f.get("options") or [])
            out.append(f"{f['size']}, {name}, {f['workload']}: "
                       + "; ".join(n + ("" if len(clients) == len(f["measurements"]) else f" with {' and '.join(clients)} clients") for n, clients in why.items())
                       + (f". Counts are off by {', '.join(f'{v} {k}' for k, v in off.items())}" if off else ""))
    return out


def incomplete(files):
    """The results that lack some of the numbers of clients they were asked for, one line for each. The orders to delete can run out, for one."""
    out = []
    for f in files:
        wanted = map(int, ((f.get("depends_on") or {}).get("clients") or "0").split(","))
        if gone := sorted(set(wanted) - {0} - {m["clients"] for m in f["measurements"]}):
            out.append(f"{f['size']}, {f['label']}, {f['workload']}: nothing was timed with {' or '.join(map(str, gone))} clients")
    return out


def summary(files, spec):
    """One row for each workload. `~` marks an unsteady result, and a void one shows no number."""
    names = [d for d in spec["databases"] if d["is_database"]]
    found = {(f["database"], f["workload"]): f["measurements"] for f in files if not f.get("options")}
    counts = sorted({x["clients"] for cells in found.values() for x in cells})
    if not counts:  # there are only second configurations here
        return []
    out = [f"Requests a second at {' / '.join(map(str, counts))} client{'' if counts == [1] else 's'}, then the median time with 1 client.", "", "| | " + " | ".join(f"{d['label']} | ms" for d in names) + " |", "| --- |" + " ---: | ---: |" * len(names)]
    for w in spec["workloads"]:
        row, any_here = f"| {w} |", False
        for d in names:
            cells = found.get((d["name"], w), [])
            speeds = {x["clients"]: "void" if "void" in x["notes"] else rate(statistics.median(r["per_second"] for r in x["repeats"])) + ("~" if shaky(x) else "") for x in cells}
            speeds = [speeds.get(n, "–") for n in counts] if speeds else []  # each in its own place, also when one is missing
            speeds = ["void"] if speeds and set(speeds) == {"void"} else speeds
            first = next((ms(x["p50_us"]) for x in cells if x["clients"] == 1 and "void" not in x["notes"]), "–")
            row += f" {' / '.join(speeds) or '–'} | {first} |"
            any_here = any_here or bool(cells)
        if any_here:
            out.append(row)
    return [*out, "", "`~` means don't lean on the number, for one of these reasons. The notes beside the full result say which.", "",
            "- The repeats differed by more than a fifth.",
            "- Some repeats were thrown away because the machine froze, and counting them would move the median by more than a tenth.",
            "- It was still getting faster when timing began, or it didn't warm up for long enough to tell.",
            "- It wasn't made the same way as the others.",
            "- Some requests failed or timed out.", ""]


def source_of(repo):
    """What a server built from this repository now would be built from: the commit, and an ID that changes when any of the source does."""
    git = lambda *a: capture(["git", "-C", repo, *a]).strip()
    # The package's own files and the ones at the top that say how to build. What's changed in bench/ makes no difference to the server.
    paths = [p for p in ("hemolith", "workspace.blood", "package.lock") if os.path.exists(os.path.join(repo, p))]
    edited = git("status", "--porcelain", "--", *paths)
    trees = git("ls-tree", "HEAD", "--", *paths)
    blood = capture(["blood", "--version"]).strip()
    source = hashlib.sha256(f"{trees}\n{blood}".encode()).hexdigest()[:12]
    return {"commit": git("rev-parse", "HEAD"), "edited": bool(edited), "source": None if edited else source, "blood": blood}


def program_words(made):
    """Which build of the server this was, in words."""
    if not made:
        return "a build that nobody kept a note of"
    if not made.get("commit"):
        return f"a program that was built already, and nobody said from which commit (file {made['id']})"
    return f"commit {made['commit'][:12]}" + (", with changes that weren't committed" if made.get("edited") else "") + f" (file {made['id']})"


def in_goes(load):
    return f", in {load['goes']} goes" if load.get("goes", 1) > 1 else ""


def client_id():
    """Changes when the client's own code does. A result keeps it, but a new client doesn't mean everything has to be timed again."""
    return hashlib.sha256("".join(file_id(p) for p in matching(DRIVER_DIR, "*.go") if not p.endswith("_test.go")).encode()).hexdigest()[:12]


def unproven(f, check, safety, failures, newest):
    """Why nobody should use a result, however well its own run went: the database's answers or its flushes weren't checked, or weren't right, or it was
    timed with another build of the server than the rest. `check` and `safety` are what was found for exactly this database, size and configuration."""
    out, me, w = [], f["database"], f["workload"]
    failed = {(x["step"], x["workload"]) for x in failures if x["database"] == me}
    if failed & {("time", w), ("time", None)}:  # without a workload, it's about all of them
        out.append("void: timing it again failed")
    if not f.get("is_database", True):
        return out
    if (f.get("program") or {}).get("id") != (newest.get(me.split("+")[0]) or {}).get("id"):
        out.append(f"void: timed with another build of the server, {program_words(f.get('program'))}")
    if check is None:
        out.append("void: its answers weren't checked")
    else:
        if check.get("wrong"):
            out.append("void: this database " + ("gave wrong answers when it was checked" if check.get("wrong_answers", True) else
                                                 "didn't do what it must when it was given orders to refuse"))
        if w in (check.get("failed") or {}):
            out.append("void: it couldn't answer every question when it was checked")
        out += other_way(f, check, "its answers were checked")
        if check.get("depends_on") and not (f.get("depends_on") or {}).get("answers"):
            out.append("void: nobody kept a note of which questions it was asked")
    if w in WRITES:
        if not f.get("balance"):
            out.append("void: nobody checked its counts and sums after it wrote")
        if ("safety", None) in failed or safety and not safety["ok"]:
            out.append("void: we couldn't show that every commit was flushed")
        elif safety is None:
            out.append("void: nobody counted whether every commit was flushed")
        else:
            out += other_way(f, safety, "its flushes were counted")
            # Read back from the running server. Only its port may be another one.
            plain = lambda x: re.sub(r":[0-9]+", "", json.dumps(x.get("settings"), sort_keys=True))
            if f.get("settings") is not None and safety.get("settings") is not None and plain(f) != plain(safety):
                out.append("void: its flushes were counted while the server had other settings")
    return out


def asked(f, check, pool):
    """The ID of the questions that a result was asked. Older results never kept it. Then only the questions themselves can say it: if they're the ones that
    were checked before the timing, and none of them has changed since then."""
    if own := (f.get("depends_on") or {}).get("answers"):
        return own
    checked, started = ((check or {}).get("depends_on") or {}).get("answers"), min((m.get("started") or "" for m in f["measurements"]), default="")
    before = lambda when: when[:19] < started[:19]  # these are all UTC
    if not checked or not started or not pool or not before(check.get("finished") or "9"):
        return None
    now, changed = questions_in(pool)
    return checked if now == checked and before(changed) else None


def other_way(f, proof, what):
    """Was the proof made with exactly what was timed? If nobody can tell, it proves nothing."""
    rests, made = proof.get("depends_on"), f.get("depends_on") or {}
    if not rests:
        return [f"void: nobody kept a note of how {what}"]
    other = [k for k in ("data", "image", "loading", "loading_options", "settings", "options", "program") if (rests.get(k) or None) != (made.get(k) or None)]
    if "answers" in rests and made.get("answers") and rests["answers"] != made["answers"]:
        other.append("questions")
    return [f"void: {what} with different {' and '.join(other)}"] if other else []


def failure_in(path):
    """Something that went wrong. Before a second configuration had failures of its own, only the file's name said which one it was."""
    x = read_json(path)
    name = os.path.basename(path).removeprefix(f"failed-{x['step']}-").removesuffix(".json").removesuffix(f"-{x['workload']}")
    if x["database"] and name.startswith(x["database"] + "+"):
        x |= {"database": name, "label": f"{x['label']} ({name.partition('+')[2]})"}
    return x


def results_in(raw, data):
    """Every timed result of one size, each with what it can't be used for, and everything that went wrong. `data` is the folder with the questions."""
    files = [read_json(p) for p in matching(raw, "time-*.json")]
    failures = [failure_in(p) for p in matching(raw, "failed-*.json")]
    newest = {}
    for f in sorted(files, key=lambda f: max((m.get("started", "") for m in f["measurements"]), default="")):
        newest[f["database"].split("+")[0]] = f.get("program")
    for f in files:
        proofs = [read_json(p) if os.path.exists(p) else None for p in (os.path.join(raw, f"{step}-{f['database']}.json") for step in ("check", "safety"))]
        if f.get("depends_on") and (questions := asked(f, proofs[0], os.path.join(data, os.path.basename(raw) + "-answers"))):
            f["depends_on"]["answers"] = questions
        f["unproven"] = unproven(f, *proofs, failures, newest)
        for m in f["measurements"]:
            m["notes"] = words_for([*f["unproven"], *verdict(m, f.get("balance")).split("; ")])  # worked out again, so a new check also marks older results
    return files, failures, newest


def made_differently(files, now):
    """What each result was made with that isn't what the repo has now, or isn't what most of its neighbours had. One list for each file."""
    same_for_all = {"data", "answers", "preset", "clients", "limit"}  # the rest can differ between databases. `unproven` looks at the program
    in_repo = {"image", "loading", "settings", "client"}
    made = [(f.get("depends_on") or {}) | {"client": f.get("client")} for f in files]
    out = []
    for f, mine in zip(files, made):
        odd = {k for k in in_repo if mine.get(k) != now.get(f["database"].split("+")[0], {}).get(k)}
        for k in {k for m in made for k in m} - in_repo - {"program"} - ({"options"} if f.get("options") else set()):
            others = [json.dumps(m.get(k), sort_keys=True) for g, m in zip(files, made)
                      if k in same_for_all or (g["database"] == f["database"] and not g.get("options"))]
            if others and (k != "answers" or k in mine) and json.dumps(mine.get(k), sort_keys=True) != max(sorted(set(others)), key=others.count):
                odd.add(k)
        out.append(sorted(odd))
    return out


def render(folder, spec, now, data):
    m = read_json(os.path.join(folder, "machine.json"))
    everything = {size: results_in(os.path.join(folder, size), data) for size in SIZES}
    out = [*how_whole(folder, everything),
           "Generated by `bench.py report` from the JSON files and `notes.md` beside it. Don't edit it by hand.", "",
           f"- **Machine:** {m['processor']}, {m['cores']} cores, {m['memory_gb']} GB, Linux {m['kernel']}, {m['file_system']}",
           *core_lines(everything, m),
           f"- **Memory cap:** {m['memory_cap_bytes'] / 2**30:.0f} GB each, page cache included, no swap",
           *builds(spec, everything), *preset_lines(everything), "",
           "Each client sends its next request as soon as it has the last answer. Speeds are requests per second, the median of the repeats. "
           "Spread is the highest repeat minus the lowest, over the median. Times are in milliseconds. "
           "A dash means there were too few requests to say.", "",
           "The whole machine sometimes froze for a second or more, with every program on it. Where there was time, a repeat that was hit "
           "was run again, and the JSON keeps it under `thrown_away`. The notes say when a frozen repeat had to stay in.", "",
           "These are not LDBC Benchmark Results, and nothing here comes from a TPC benchmark.", ""]
    notes = os.path.join(folder, "notes.md")  # written by hand: what a reader has to know about this run
    if os.path.exists(notes):
        with open(notes) as f:
            out += [f.read().strip(), ""]
    out += [f"- **{d['label']}:** {note}" for d in spec["databases"] if d["is_database"] and d.get("program") for note in d.get("notes") or []] + [""]
    top, odd_ones, old_client = len(out), [], []
    for size in ("tiny", "small", "large"):
        raw = os.path.join(folder, size)
        if size == "tiny" and not matching(raw, "time-*.json"):
            continue  # it's only for planting mistakes
        files, failures, _ = everything[size]
        if len({f.get("data") for f in files}) > 1:
            raise SystemExit(f"{raw} has results from different data. Delete the old ones")
        differs = made_differently(files, now)
        for f, odd in zip(files, differs):
            for x in f["measurements"]:
                x["odd"] = [k.replace("_", " ") for k in odd if k != "client"]
                if x["odd"]:
                    x["notes"] = "; ".join(filter(None, [x["notes"], "made with different " + " and ".join(x["odd"])]))
            if f["measurements"] and f["measurements"][0]["odd"]:
                odd_ones.append(f"- {size}, {f['label']}, {f['workload']}: {' and '.join(f['measurements'][0]['odd'])}")
            if "client" in odd:
                old_client.append(f)
        loads = {os.path.basename(p)[5:-5]: read_json(p) for p in matching(raw, "load-*.json")}
        if not files and not loads:
            continue
        out += [f"## {size.capitalize()} data", "", *(summary(files, spec) if files else ["Nothing here has been timed yet.", ""])]
        if loads:
            out += ["| Loaded size | GB | of which log | Load time |", "| --- | ---: | ---: | ---: |"]
            out += [f"| {n} | {v['bytes'] / 1e9:.2f} | {v['log_bytes'] / 1e9:.2f} | {v['seconds']} s{in_goes(v)} |" for n, v in loads.items()] + [""]
            out += [f"{n} was loaded by {', and then '.join(program_words(p) for p in v.get('programs') or [v['program']])}."
                    + (f" {program_words(v['added_up_by']).capitalize()} added up every row again, and got the same." if v.get("added_up_by") else "")
                    + (f" **A later build couldn't add up every row:** {v['not_added_up']}" if v.get("not_added_up") else "")
                    + (f" Stopping {n} leaves its log as it is, and every start goes through the log again. So it was started once more after loading, which cleared"
                       f" the log in {v['clearing_seconds']} s, and then it started in {v['start_seconds']} s. Postgres does this by itself when it stops." if "start_seconds" in v else "")
                    for n, v in loads.items() if v.get("program")] + [""]
        raw_checks = {os.path.basename(p)[6:-5]: read_json(p) for p in matching(raw, "check-*.json")}
        checks = {n: c["answers_checked"] for n, c in raw_checks.items()}
        if checks:
            out += ["| Marked against the CSV files | Answers | Verdict |", "| --- | ---: | --- |"]
            count = lambda lines: sum(map(int, re.findall(r": (\d+) answers checked", "\n".join(lines))))
            out += [f"| {n} | {count(v):,} | {v[-1].strip()}" + "".join(f". **Couldn't do {w}**" for w in raw_checks[n].get("failed") or {})
                    + (". **It failed this check**" if raw_checks[n].get("wrong") else "") + " |"
                    for n, v in checks.items()] + [""]
            broken = {n: c.get("broken_rules") or c.get("accepted") for n, c in raw_checks.items()}  # `accepted` is what older results call it
            tried = {n: c["refused"] for n, c in raw_checks.items() if c.get("refused") and not broken[n]}
            for n, what in broken.items():
                if what:
                    out += [f"**{n} didn't do what it must with orders that have to be refused:** {'; '.join(map(one_line, what))}.", ""]
            if tried:
                out += ["Orders that must be refused, such as one for a product that doesn't exist, all were, and changed nothing: "
                        + ", ".join(f"{k} tried on {n}" for n, k in tried.items()) + ".", ""]
        safety = {os.path.basename(p)[7:-5]: read_json(p) for p in matching(raw, "safety-*.json")}
        if safety:
            out += ["| Saving, one client | Commits | Flushes seen |", "| --- | ---: | ---: |"]
            out += [f"| {n} | {v['commits']:,} | {v['flushes']:,} |" for n, v in safety.items()] + [""]
        names = [d["name"] for d in spec["databases"] if d["is_database"]]
        for what, have in (("Answers", raw_checks), ("Flushes", safety)):
            if missing := [n for n in names if n not in have]:
                out += [f"**{what} not checked on this size:** {', '.join(missing)}.", ""]
        good = [f | {"measurements": counts} for f in files if (counts := [x for x in f["measurements"] if "void" not in x["notes"]])]
        out += memory_table(good) + stops_table(good, loads)
        clones = os.path.join(raw, "clone-test.json")
        if os.path.exists(clones):
            out += clone_table(read_json(clones))
        have = {(f["database"], f["workload"]) for f in files if not f.get("options") and not any("void" in x["notes"] for x in f["measurements"]) and not incomplete([f])}
        gaps = [f"{d['label']}: {', '.join(w) if len(w) < len(spec['workloads']) else 'everything'}" for d in spec["databases"] if d["is_database"]
                if (w := [w for w in spec["workloads"] if (d["name"], w) not in have and w not in (d.get("cannot") or {})])]
        if gaps:
            out += ["**Not measured yet, not all of it, or void:**", ""] + [f"- {g}" for g in gaps] + [""]
        cannot = [f"- {d['label']}: {w}, because {why}" for d in spec["databases"] for w, why in (d.get("cannot") or {}).items()]
        if cannot:
            out += ["**Can't be asked yet:**", "", *cannot, ""]
        unsure = [f for f in files if f["is_database"] and f.get("balance") and not f["balance"]["ok"]]
        if unsure:
            out += ["**Writes that didn't balance, or that we can't be sure about:**", ""]
            out += [f"- {f['label']}, {f['workload']}: counts off by {f['balance']['off_by'] or 'nothing'}, "
                    f"{f['balance']['read_back']['wrong']} wrong when read back, {f['balance']['unknown_outcomes']} with an unknown outcome" for f in unsure] + [""]
        for w in spec["workloads"]:
            rows = [(f, x) for f in files if f["workload"] == w for x in f["measurements"]]
            if not rows:
                continue
            flushes = {f["label"]: f["flush_us"]["p50"] for f in good if f["workload"] == w and f.get("flush_us")}
            out += [f"### {w}", ""]
            if flushes:
                out += ["One 4 KB write and flush on this disk, just before each was timed: "
                        + ", ".join(f"{ms(v)} ms for {k}" for k, v in flushes.items()) + ".", ""]
            out += ["| | Clients | Per second | Spread | 50th | 95th | 99th | Requests | Server cores | Client cores | Read/req | Written/req | Notes |",
                    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
            rows.sort(key=lambda r: (r[1]["clients"], not r[0]["is_database"], r[0]["database"]))
            for f, x in rows:
                n = max(1, x["requests"])
                mean = lambda k: statistics.mean(r[k] for r in x["repeats"])
                each = lambda k: sum(r[k] for r in x["repeats"]) / n
                name = f["label"] if f["is_database"] else f"*{f['label']}*"
                if f.get("options"):
                    name += " with " + ", ".join(f"`{o}`" for o in f["options"])
                if "void" in x["notes"]:  # no number here, or someone will copy it
                    out.append(f"| {name} | {x['clients']} | **void** |" + " – |" * 9 + f" {x['notes']} |")
                    continue
                server = "–" if f["embedded"] or f["database"] == "noop" else f"{mean('server_cores'):.1f}"
                out.append(
                    f"| {name} | {x['clients']} | {rate(statistics.median(r['per_second'] for r in x['repeats']))} | {100 * spread(x):.0f}% | "
                    f"{ms(x['p50_us'])} | {cell_time(x, 'p95_us', 200)} | {cell_time(x, 'p99_us', 1000)} | {x['requests']:,} | {server} | "
                    f"{mean('client_cores'):.1f} | {kilobytes(each('read_bytes'))} | {kilobytes(each('write_bytes'))} | {x['notes']} |")
            out.append("")
        other = [(r["load_1min"], (r["other_read_bytes"] + r["other_write_bytes"]) / r["seconds"] / 1e6)
                 for f in good for x in f["measurements"] for r in x["repeats"] if r["seconds"]]
        if other:
            out += [f"While these ran, the machine's load average was between {min(o[0] for o in other):.0f} and {max(o[0] for o in other):.0f}, "
                    f"and other programs moved a median of {statistics.median(o[1] for o in other):.0f} MB/s on the same disk "
                    f"(at most {max(o[1] for o in other):.0f} MB/s). The JSON has both for every repeat.", ""]
    warn = []
    if odd_ones:
        warn += ["**Careful: some results weren't made the same way as the rest, or with the settings that are in the repo now.** What's different:", "", *odd_ones, ""]
    if old_client:
        warn += [f"**The client's code has changed since {len(old_client)} results were timed**, or they're from before results kept track of it. "
                 "The history of `bench/driver` says what changed.", ""]
    out[top:top] = warn
    planted = [c for p in matching(folder, os.path.join("*", "planted.json")) for c in read_json(p)]
    if planted:
        out += ["## Mistakes made on purpose", "", "`bench.py plant` makes each one, on the tiny data, and says whether the check noticed.", "",
                "| Mistake | Database | Check | Noticed? |", "| --- | --- | --- | --- |"]
        out += [f"| {c['mistake']} | {c['database']} | {c['check']} | {'yes' if c['caught'] else '**no**' if c['caught'] is False else 'not tried: ' + c['detail']} |" for c in planted] + [""]
    return "\n".join(out)


def how_whole(folder, everything):
    """What a reader must know first: is this a real run, is it finished, and what went wrong?"""
    path = os.path.join(folder, "all.json")
    run = read_json(path) if os.path.exists(path) else {"finished": True}
    rehearsal = "try" in {f.get("preset") for files, _, _ in everything.values() for f in files} | {run.get("preset")}
    out = ["# Rehearsal, not results" if rehearsal else "# Results", ""]
    if rehearsal:
        out += ["**This is a rehearsal: only a trial, to see that everything works. Don't use its figures.**", ""]
    if not run["finished"]:
        out += [f"**This run isn't finished.** It started at {run['started'][:16].replace('T', ' ')} UTC. Either it's still going or something cut it off. "
                "What's here is done, and the same command goes on from here.", ""]
    failures = [x for size in SIZES for x in everything[size][1]]
    if failures:
        out += ["**What went wrong.** Each of these was left out, or is void below:", ""]
        out += [f"- {x['size']}, {x['label'] + ', ' if x['label'] else ''}{x['step']}{', ' + x['workload'] if x['workload'] else ''}: "
                f"{'it ' if x['label'] else ''}**{x['kind']}**" + (f". {one_line(x['why'])}" if x["why"] else "") for x in failures] + [""]
    void = void_results([f for files, _, _ in everything.values() for f in files])
    if void:
        out += ["**Void results.** Something was wrong with each of these, so the tables show no figures for them:", "", *(f"- {one_line(x)}" for x in void), ""]
    return out + faults_seen(folder)


def outcome(folder, data):
    """How a whole run went, for someone who comes back to it: what to print, and whether all of it is done and right."""
    path, bad = os.path.join(folder, "all.json"), []
    run = read_json(path) if os.path.exists(path) else None
    out = [f"No whole run has been started in {folder}" if not run else f"Finished at {run['finished']}" if run["finished"]
           else f"NOT FINISHED. It started at {run['started']}. If it isn't still going, the same command carries on from there"]
    everything = {size: results_in(os.path.join(folder, size), data) for size in SIZES}
    for size, (files, failures, _) in everything.items():
        bad += [f"FAILED: {size}, {', '.join(filter(None, [x['label'], x['step'], x['workload']]))}: it {x['kind']}. {one_line(x['why'])}".rstrip(". ") for x in failures]
        bad += [f"VOID: {line}" for line in void_results(files)] + [f"MISSING: {line}" for line in incomplete(files)]
    seen = [read_json(p) for size in SIZES for p in matching(folder, os.path.join(size, "fault-*.json"))]
    seen = [f"SEEN: {x['size']}, {x['label']}, {x['step']}: it {x['kind']} at {(x.get('ended') or x['when'])[:19]}. The page has the last of its log" for x in seen]
    good = sum(1 for files, _, _ in everything.values() for f in files) - sum(x.startswith("VOID") for x in bad)
    out += [*bad, *seen, f"{good} results can be used" + (f", and {len(bad)} things failed or are void" if bad else ", and nothing failed")]
    return out, bool(run and run["finished"]) and not bad


def faults_seen(folder):
    """Every time a server died or hung, also if the next try went well."""
    found = [read_json(p) for size in SIZES for p in matching(folder, os.path.join(size, "fault-*.json"))]
    if not found:
        return []
    out = ["**Servers that died, hung or failed.** Each time is here, also if trying again went well:", ""]
    for x in sorted(found, key=lambda x: x["when"]):
        how = f"exit code {x['exit_code']}. Linux {'stopped it for going over its memory cap' if x['killed_for_memory'] else 'did not stop it for its memory'}" if "exit_code" in x else one_line(x["why"])
        out += [f"- {(x.get('ended') or x['when'])[:19].replace('T', ' ')} UTC, {x['size']}, {x['label']}, {x['step']}{', ' + x['workload'] if x['workload'] else ''}: it **{x['kind']}**. "
                f"{how.rstrip('.')}." + (f" Built from {program_words(x['program'])}." if x.get("program") else "")]
        out += (["", "  The last of its log:", "", "  ```", *(f"  {line.replace('```', '')}" for line in x["log"]), "  ```", ""] if x["log"] else ["  Its log was empty or gone."])
    return [*out, ""]


def one_line(text):
    return " ".join(text.replace("|", "/").replace("`", "'").split())


def core_lines(everything, machine):
    """Which cores were timed on, from the results themselves. The page can be made again later with other options."""
    used = {(f["server_cores"], f["client_cores"]) for files, _, _ in everything.values() for f in files if f.get("server_cores") and not f.get("embedded")}
    return [f"- **Cores:** servers on {server}, the client on {client}. SQLite and its client share {server}"
            for server, client in sorted(used or {(machine["server_cores"], machine["client_cores"])})]


def builds(spec, everything):
    """Which build of each server we made ourselves the figures are for."""
    out = []
    for d in spec["databases"]:
        if d.get("program"):
            made = {json.dumps(newest[d["name"]], sort_keys=True) for _, _, newest in everything.values() if d["name"] in newest}
            out += [f"- **{d['label']}'s server:** {' and '.join(program_words(json.loads(x)) for x in sorted(made))}"] if made else []
            if len(made) > 1:
                out.append(f"- **Careful:** the sizes were timed with different builds of {d['label']}, so don't compare one size with another")
    return out


def preset_lines(everything):
    found = {json.dumps([f.get("preset"), (f.get("depends_on") or {}).get("preset")], sort_keys=True) for files, _, _ in everything.values() for f in files}
    out = []
    for name, p in sorted(map(json.loads, found), key=str):
        if p:
            out.append(f"- **Length:** preset `{name}`, {p['repeats']} repeats of {p['seconds']:g} s for each number of clients")
    return out


def memory_table(files):
    """The most memory each database was seen to hold, just after its measurements."""
    seen = {}
    for f in files:
        if f["is_database"] and (f.get("memory") or {}).get("own") is not None:
            seen.setdefault(f["label"], []).append((f["memory"], f["workload"]))
    if not seen:
        return []
    out = ["| Memory, after timing | Most of its own | In | Most with Linux's file cache | Stopped at the cap |", "| --- | ---: | --- | ---: | ---: |"]
    for name, found in seen.items():
        most, where = max(found, key=lambda x: x[0]["own"])
        out.append(f"| {name} | {most['own'] / 1e6:,.0f} MB | {where} | {max(m['peak'] for m, _ in found) / 1e6:,.0f} MB | "
                   f"{'yes' if any(m['times_at_cap'] for m, _ in found) else 'never'} |")
    return [*out, "", "Reaching the cap is normal for a database that leaves its files to Linux. Linux then drops the ones that were read longest ago.", ""]


def stops_in(m):
    """Every stretch of a second or more in which no client got an answer. One client that asks something slow waits as long every time,
    so with one it only counts if it's ten times the usual wait."""
    return [s for s in m.get("stops") or [] if m["clients"] > 1 or s["seconds"] * 1e6 >= 10 * (m.get("p50_us") or 0)]


def stops_table(files, loads):
    """Every time that no client got an answer for a while. An average hides these, and the people who are waiting don't get an average."""
    # A load that's cut off can't tell of its stops, so only the last go's are here.
    found = [(name, "loading" + (", the last go" if in_goes(v) else ""), "", s) for name, v in loads.items() for s in v.get("stops") or []]
    for f in files:
        for i, m in enumerate(f["measurements"]):
            # Settling comes once, before the first measurement, and has the most clients.
            for doing, stops in ((f"{f['workload']}, warming up", (m.get("settling_stops") or []) if i == 0 else []), (f["workload"], stops_in(m))):
                found += [(f["label"], doing, f"{m['clients']}" if doing == f["workload"] else "", s) for s in stops]
    if not found:
        return []
    groups = {}
    for name, doing, clients, s in found:
        groups.setdefault((name, doing, clients), []).append(s)
    out = ["**Stops: when no client got an answer for a second or more.** The speeds and times on this page include them, apart from loading and warming up. "
           "With one client, a wait only counts if it's ten times the usual one.", "",
           "| Database | Doing | Clients | Stops | Longest | It began, in UTC | Disk busy meanwhile | Disk writes meanwhile |",
           "| --- | --- | ---: | ---: | ---: | --- | ---: | ---: |"]
    for (name, doing, clients), stops in groups.items():
        worst = max(stops, key=lambda s: s["seconds"])
        disk = worst.get("disk")
        out.append(f"| {name} | {doing} | {clients} | {len(stops)} | {worst['seconds']:.1f} s | {worst['began'][:19].replace('T', ' ')} | "
                   + (f"{100 * disk['busy']:.0f}% | {disk['write_bytes_per_second'] / 1e6:.0f} MB/s |" if disk else "- | - |"))
    return [*out, "", "The disk's figures are for the longest stop, and count everything on that disk. Each stop is in the raw results.", ""]


def clone_table(speeds):
    out = ["Each write workload starts from a new copy of the loaded database: a full copy on small, and a clone on large, where a full copy "
           "takes too long. This is how much that matters. Each figure is the median of every repeat, and the two took turns, on cores that "
           "other programs were using too.", "",
           "| Writing to a clone | Workload | Clients | Clone | Full copy | Difference | Spread of each |", "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for name, v in speeds.items():
        c, f = statistics.median(v["clone"]), statistics.median(v["full copy"])
        spreads = " and ".join(f"{100 * (max(x) - min(x)) / statistics.median(x):.0f}%" for x in (v["clone"], v["full copy"]))
        out.append(f"| {name} | {rate(c)} | {rate(f)} | {100 * (c / f - 1):+.0f}% | {spreads} |")
    return [*out, ""]


def kilobytes(n):
    return "0" if n < 50 else f"{n / 1000:.1f} KB" if n < 1e6 else f"{n / 1e6:.1f} MB"


def compare(a, b, data):
    """Two result sets side by side. Marks a change that's bigger than both spreads."""
    def index(folder):
        return {(f["size"], f["workload"], " ".join([f["database"], *(f.get("options") or [])]), m["clients"]): m
                for size in SIZES for f in results_in(os.path.join(folder, size), data)[0] for m in f["measurements"]}

    one, two = index(a), index(b)
    both = sorted(set(one) & set(two))
    if not both:
        raise SystemExit("these two result sets have no measurement in common")
    print(f"{'size':6} {'workload':21} {'database':20} {'clients':>7} {'first':>10} {'second':>10} {'change':>8}")
    moved = 0
    for k in both:
        if why := [f"the {which} is {s[k]['notes']}" for which, s in (("first", one), ("second", two)) if "void" in s[k]["notes"]]:
            print(f"{k[0]:6} {k[1]:21} {k[2]:20} {k[3]:>7} nothing to compare: {', and '.join(why)}")
            continue
        x, y = (statistics.median(r["per_second"] for r in s[k]["repeats"]) for s in (one, two))
        change = y / x - 1 if x else 0
        real = abs(change) > max(0.05, spread(one[k]), spread(two[k]))
        moved += real
        print(f"{k[0]:6} {k[1]:21} {k[2]:20} {k[3]:>7} {rate(x):>10} {rate(y):>10} {100 * change:>+7.0f}% {'<-- more than the spread' if real else ''}")
    print(f"{len(both)} measurements in both, {moved} changed by more than their spread. "
          f"Only in the first: {len(set(one) - set(two))}. Only in the second: {len(set(two) - set(one))}.")


def options():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = ["all", "prepare", "build", "gen", "answers", "load", "check", "safety", "clone-test", "plant", "time", "report", "outcome", "compare"]
    p.add_argument("step", choices=steps)
    p.add_argument("folders", nargs="*", help="for compare: two results folders")
    p.add_argument("--size", help="tiny, small or large, or several with commas. The usual is small, and small,large for all")
    p.add_argument("--preset", default="first", choices=sorted(PRESETS))
    p.add_argument("--name", default="2026-12-31", help="results go in results/PRESET-NAME")
    p.add_argument("--results", help="or name the results folder yourself")
    p.add_argument("--db", default="", help="only these databases, comma-separated")
    p.add_argument("--workloads", default="", help="only these workloads, comma-separated")
    p.add_argument("--clients", default=",".join(map(str, CLIENTS)))
    p.add_argument("--program", help="a Hemolith server that's already built, for the build step to use")
    p.add_argument("--program-commit", help="the commit that --program was built from, for the results")
    p.add_argument("--opt", action="append", default=[], help="name=value for the adapter, such as isolation=serializable, or for a setting that its server starts with, such as log_mb=64")
    p.add_argument("--tag", default="", help="added to the database's name in the results, for a second configuration")
    p.add_argument("--server-cores", default="24-27")
    p.add_argument("--client-cores", default="28-31")
    p.add_argument("--work-cores", default="0-23", help="for building, making data, loading and marking. Never used while something is timed with --no-lock")
    p.add_argument("--quiet-cores", default="20-23", help="where servers sit outside the lock")
    p.add_argument("--quiet-client-cores", default="16-19", help="where the client sits outside the lock")
    p.add_argument("--limit", type=float, default=10, help="seconds before a slow request counts as failed")
    p.add_argument("--settle", type=float, help="most seconds to spend warming up each workload, instead of what the preset says")
    p.add_argument("--quiet-sets", default="0-3:4-7/8-11:12-15/16-19:20-23",
                   help="SERVER:CLIENT cores for each database settling at the same time. The number of sets is the most that settle at once")
    p.add_argument("--port-shift", type=int, default=0, help="move the servers' ports, to run a check beside a timed run")
    p.add_argument("--turn", type=float, default=240, help="most seconds to hold the lock at once")
    p.add_argument("--lock", default="/mnt/data/databases/.timing.lock")
    p.add_argument("--no-lock", action="store_true", help="on a machine nothing else is using")
    p.add_argument("--work", default="/mnt/data/databases/baselines", help="databases go here. It must be a real disk")
    p.add_argument("--data", default="/mnt/data/datasets/baselines", help="CSV files and expected answers go here")
    p.add_argument("--cache", default="/mnt/data/cache/go")
    p.add_argument("--workers", type=int, default=8, help="processes the oracle may use")
    p.add_argument("--again", action="store_true", help="repeat a step that's already done")
    return p


def main():
    p = options()
    a = p.parse_args()

    signal.signal(signal.SIGTERM, told_to_stop)
    if a.step == "compare":
        if len(a.folders) != 2:
            p.error("compare needs two results folders")
        compare(*a.folders, a.data)
        return
    if a.step == "outcome":
        lines, good = outcome(Bench(argparse.Namespace(**vars(a) | {"size": SIZES[0]})).results if not a.results else a.results, a.data)
        print(*lines, sep="\n")
        sys.exit(0 if good else 1)
    if a.folders:
        p.error("only compare takes folders")
    sizes = (a.size or ("small,large" if a.step in ("all", "prepare") else "small")).split(",")
    a.size = sizes[0]
    if not set(sizes) <= set(SIZES):
        p.error(f"--size takes {', '.join(SIZES)}")
    if "large" in sizes and a.step == "plant":
        p.error("plant mistakes on tiny or small data")
    os.environ["PORT_SHIFT"] = str(a.port_shift)  # for the driver
    os.makedirs(a.work, exist_ok=True)
    atexit.register(clean_up)
    claimed = None if a.step == "report" else claim(a.work, a.step in ("all", "prepare"))  # noqa: F841, it's let go when this ends
    if a.step in ("all", "prepare"):
        if not do_all(a, sizes, timing=a.step == "all"):
            sys.exit(1)
    else:
        for size in sizes[:1] if a.step in ("build", "report") else sizes:
            do(a, a.step, size)


if __name__ == "__main__":
    try:
        main()
    except Stopped as e:
        say(f"STOPPED: {e}. Start the same command again to go on from here")
        sys.exit(1)
