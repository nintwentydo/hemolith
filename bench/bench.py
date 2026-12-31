#!/usr/bin/env python3
"""Builds the data, loads each database, checks every answer, then times them all the same way.

    python3 bench/bench.py all --size small --preset first

Each step can also run alone: build, gen, answers, load, check, safety, clone-test, plant, time, report, compare.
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


def say(text):
    print(f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%S} {text}", flush=True)


def run(command, **kw):
    kw.setdefault("check", True)
    return subprocess.run(command, text=True, **kw)


def capture(command, **kw):
    return run(command, capture_output=True, **kw).stdout


def read_json(path):
    with open(path) as f:
        return json.load(f)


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
        self.settle_most = None  # for planting mistakes
        self.swap = 0  # the same
        self.results = args.results or os.path.join(HERE, "results", f"{args.preset}-{args.name}")
        self.raw = os.path.join(self.results, args.size)
        st = os.stat(self.work)
        self.disk = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
        self._spec = None

    # ------------------------------------------------------------ what there is

    @property
    def spec(self):
        if self._spec is None:
            self._spec = json.loads(capture([self.driver, "spec"]))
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
        for path in sorted(p for p in glob.glob(os.path.join(folder, "**"), recursive=True) if os.path.isfile(p)):
            name = os.path.relpath(path, folder)
            if only is None or name.split(os.sep)[0] in only:
                found.update(f"{name} {file_id(path)}\n".encode())
        return found.hexdigest()[:12]

    def depends_on(self, step, db=None):
        """Everything that a finished step rests on. If any of it is different now, the step has to run again."""
        if step == "gen":
            return {"size": self.size, "seed": SEED}
        out = {"data": self.data_id()}
        if step == "answers":
            return out | {"oracle": file_id(os.path.join(HERE, "oracle.py"))}
        out |= {"image": db.get("image"), "loading": self.settings_id(db, db.get("load_files") or [])}
        if step == "load":
            return out
        out |= {"settings": self.settings_id(db), "options": self.args.opt}
        if db.get("program"):
            out["program"] = file_id(self.program(db))
        if step == "check":
            return out | {"answers": self.marker("answers").get("answers")}
        if step == "time":
            a = self.args
            return out | {"preset": PRESETS[a.preset] | {"settle": a.settle or PRESETS[a.preset]["settle"]}, "clients": a.clients, "limit": a.limit,
                          "server_cores": a.server_cores, "client_cores": a.server_cores if db.get("embedded") else a.client_cores}
        return out

    def marker(self, *parts):
        with contextlib.suppress(FileNotFoundError, ValueError):
            return read_json(self.done(*parts))
        return {}

    def changed(self, step, db=None):
        """What has changed since a step finished. Empty means it still stands, and None means it never finished."""
        parts = [step, db["name"]] if db else [step]
        if not os.path.exists(self.done(*parts)):
            return None
        return differences(self.marker(*parts).get("depends_on"), self.depends_on(step, db))

    def skip(self, step, db=None):
        what = f"{db['name']}: {step}" if db else step
        changed = self.changed(step, db)
        if changed == [] and not self.args.again:
            say(f"{what} is already done")
            return True
        if changed:
            say(f"{what} was done before, and has to run again because this changed: {', '.join(changed)}")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.done(*([step, db["name"]] if db else [step])))
        return False

    def mark(self, step, db=None, **more):
        write_json(self.done(*([step, db["name"]] if db else [step])),
                   {"finished": datetime.datetime.now(datetime.timezone.utc).isoformat(), "depends_on": self.depends_on(step, db)} | more)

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
            shutil.rmtree(os.path.join(target, log))
            run(["cp", "-a", "--reflink=never", os.path.join(source, log), os.path.join(target, log)])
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
        name = self.container(db)
        if capture(["docker", "ps", "-aq", "--filter", f"name=^{name}$"]).strip():
            run(["docker", "stop", name], stdout=subprocess.DEVNULL, check=False)
            remove_containers(name)

    @contextlib.contextmanager
    def server(self, db, data, cores, extra=(), memory=MEMORY):
        """Run a database's server. For one that runs inside the client, or needs no server, this does nothing."""
        if db.get("embedded") or not db.get("image"):
            yield None
            return
        with held_lock(os.path.join(self.work, f"{self.container(db)}.in-use"), False):  # one server of each kind at a time
            with self.running(db, data, cores, extra, memory) as server:
                yield server

    @contextlib.contextmanager
    def running(self, db, data, cores, extra, memory):
        self.stop(db)
        if db.get("password_file"):
            with open(os.path.join(data, db["password_file"])) as f:
                os.environ["BENCH_PASSWORD"] = f.read().strip()  # for the driver
        command = self.docker_args(db, data, cores, memory) + ["-d"]
        if db.get("entrypoint"):
            command += ["--entrypoint", db["entrypoint"]]
        run(command + [self.image(db)] + (db.get("args") or []) + list(extra), stdout=subprocess.DEVNULL)
        try:
            if not self.wait_until_ready(db):
                run(["docker", "logs", "--tail", "40", self.container(db)], check=False)
                raise SystemExit(f"{db['name']} didn't start")
            yield Server(self.container(db))
        finally:
            state = capture(["docker", "inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}} {{.State.ExitCode}}", self.container(db)], check=False).split()
            if state[:1] != ["true"]:
                say(f"WARNING: {db['name']} stopped by itself (running, out of memory, exit code: {state})")
            self.stop(db)

    def wait_until_ready(self, db):
        end = time.time() + 180
        while time.time() < end:
            c = self.driver_command(db, "wait", "-seconds", "3")
            if subprocess.run(c, stderr=subprocess.DEVNULL).returncode == 0:
                return True
            if capture(["docker", "inspect", "-f", "{{.State.Running}}", self.container(db)]).strip() != "true":
                return False
        return False

    def driver_command(self, db, command, *args, data=None, cores=None, name=None, options=(), memory=MEMORY):
        """The driver runs on the host, or, for an embedded database, in a container with the same memory cap."""
        extra = list(args)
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
        r = subprocess.run(c, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE if quiet else None)
        if check and r.returncode:
            if quiet and r.stderr:
                print(r.stderr, file=sys.stderr)
            raise subprocess.CalledProcessError(r.returncode, c, r.stdout)
        return r.stdout

    # ------------------------------------------------------------ steps

    def build(self):
        os.makedirs(self.bin, exist_ok=True)
        if not capture(["docker", "images", "-q", TOOLS]).strip() or self.args.again:
            say("building the tools image")
            run(["docker", "build", "-q", "-t", TOOLS, DRIVER_DIR], stdout=subprocess.DEVNULL)
        run([os.path.join(DRIVER_DIR, "build.sh"), self.args.cache, self.bin])
        say("driver built")
        self._spec = None
        for db in self.databases():
            if db.get("program"):
                if self.args.program:
                    shutil.copy(self.args.program, self.program(db))
                else:
                    run(["blood", "build", db["program"], "--release", "-o", self.program(db)], cwd=os.path.dirname(HERE))
                say(f"{db['name']} built")

    def gen(self):
        if self.skip("gen"):
            return
        began = time.time()
        run(["taskset", "-c", "0-23", self.driver, "gen", "-size", self.size, "-seed", str(SEED), "-out", self.csv])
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
        run(["taskset", "-c", "0-23", "python3", os.path.join(HERE, "oracle.py"), "answers", "--csv", self.csv,
             "--out", self.pool, "--workers", str(self.args.workers)])
        say(f"right answers worked out in {time.time() - began:.0f} s")
        files = sorted(glob.glob(os.path.join(self.pool, "*")))
        self.mark("answers", answers=hashlib.sha256("".join(map(file_id, files)).encode()).hexdigest()[:12])

    def plain_csv(self):
        folder = os.path.join(self.csv, "plain")
        os.makedirs(folder, exist_ok=True)
        jobs = []
        for path in glob.glob(os.path.join(self.csv, "*.csv")):
            out = open(os.path.join(folder, os.path.basename(path)), "wb")
            jobs.append((subprocess.Popen(["tail", "-n", "+2", path], stdout=out), out))
        for p, out in jobs:
            if p.wait():
                raise SystemExit("couldn't strip the header lines")
            out.close()
        return folder

    def load(self):
        for db in self.databases(only_real=True):
            if self.skip("load", db):
                continue
            began = time.time()
            data = self.base(db)
            self.remove(data)
            os.makedirs(data)
            plain = self.plain_csv() if db.get("plain_csv") else None
            # Loading isn't timed, so it may use more memory and cores than the measurements do.
            for step in db.get("prepare") or []:
                c = self.docker_args(db, data, "0-23", 5 << 30) + ["--rm", "--cpus", "8", "-v", f"{self.csv}:/csv:ro"]
                c[c.index("--name") + 1] += f"-prepare-{self.size}"
                if step.get("entrypoint"):
                    c += ["--entrypoint", step["entrypoint"]]
                log = os.path.join(self.home, db["name"], "prepare.log")
                with open(log, "w") as f:
                    if subprocess.run(c + [self.image(db)] + (step.get("args") or []), stdout=f, stderr=f).returncode:
                        print(open(log).read()[-3000:], file=sys.stderr)
                        raise SystemExit(f"{db['name']}: preparing failed")
            if plain:
                shutil.rmtree(plain)
            if db.get("embedded"):
                self.drive(db, "load", "-csv", "/csv", data=data, cores="0-23", memory=5 << 30)
                got = json.loads(self.drive(db, "totals", data=data, cores="0-23"))
            else:
                loading = dict(db)
                loading["name"] = db["name"]
                with self.server_for_loading(loading, data):
                    self.drive(db, "load", "-csv", self.csv, cores="0-23")
                    got = json.loads(self.drive(db, "totals", cores="0-23"))
            want = read_json(os.path.join(self.pool, "totals.json"))
            if got != want:
                raise SystemExit(f"{db['name']}: totals after loading are wrong\n got      {got}\n expected {want}")
            size = folder_size(data)
            logs = sum(folder_size(os.path.join(data, p)) for p in db.get("log_dirs") or [])
            took = time.time() - began
            say(f"{db['name']}: loaded in {took:.0f} s, {size / 1e9:.2f} GB, of which {logs / 1e9:.2f} GB is its log. Totals agree with the CSV")
            write_json(os.path.join(self.raw, f"load-{db['name']}.json"),
                       {"seconds": round(took), "bytes": size, "log_bytes": logs, "totals": got})
            self.mark("load", db)

    @contextlib.contextmanager
    def server_for_loading(self, db, data):
        original = self.docker_args
        self.docker_args = lambda *a, **k: original(*a, **k) + ["-v", f"{self.csv}:/csv:ro", "--cpus", "8"]
        try:
            with self.server(db, data, "0-23", memory=5 << 30):
                yield
        finally:
            self.docker_args = original

    def check(self):
        """Ask every question in the pool, and let the oracle mark the answers."""
        ok = True
        self.workloads()  # refuses a name it doesn't know, before anything else can hide that
        for db in self.databases():
            if not self.args.workloads and self.skip("check", db):  # a check of a few workloads leaves the marker for all of them alone
                continue
            ok &= self.check_one(db)
        if not ok:
            raise SystemExit("at least one database gave a wrong answer")

    def check_one(self, db, plant=None):
        out = os.path.join(self.home, db["name"], "answers")
        self.remove(out)
        os.makedirs(out)
        data = self.fresh(db, f"check-{os.getpid()}") if db["is_database"] else None
        args = ["-out", self.inside(db, out), "-clients", "8"]
        # Everything, unless we were asked for a few or it can't do them all.
        only = ",".join(self.workloads(writes=False, db=db)) if db.get("cannot") else self.args.workloads
        if plant:
            args += ["-plant", plant]
        if only:
            args += ["-workloads", only]
        with self.server(db, data, self.args.quiet_cores):
            c = self.driver_command(db, "ask", *args, data=data, options=self.args.opt)
            asked = subprocess.run(c, text=True, stdout=subprocess.PIPE)
            print(asked.stdout, end="")
            rules = None
            if data and self.size != "large" and not plant and not self.args.workloads:  # the rules are the same on every size
                rules = json.loads(self.drive(db, "rules", data=data, options=self.args.opt))
        if data:
            self.remove(data)
        if not db["is_database"]:
            # The stand-ins hand back the expected answers, with made-up people in the middle of each route, so the driver's word has to do.
            if asked.returncode == 0 and not self.args.workloads:
                self.mark("check", db)
            say(f"{db['name']}: " + ("the driver was happy with every answer" if asked.returncode == 0 else f"THE DRIVER FAILED, exit code {asked.returncode}"))
            return asked.returncode == 0
        r = subprocess.run(["taskset", "-c", "0-23", "python3", os.path.join(HERE, "oracle.py"), "compare", "--csv", self.csv,
                            "--pool", self.pool, "--got", out, "--only", only], text=True, capture_output=True)
        print(r.stdout[-2500:], end="")
        self.last_problems = [line.strip() for line in r.stdout.split("\n") if "WRONG" in line]
        if r.returncode not in (0, 1) or r.stderr:
            raise SystemExit("the oracle failed: " + r.stderr[-2000:])
        say(f"{db['name']}: " + ("every answer is right" if r.returncode == 0 else "WRONG ANSWERS"))
        if rules:
            say(f"{db['name']}: tried {rules['tried']} orders that must be refused, and "
                + ("all were" if not rules["problems"] else "WASN'T RIGHT: " + "; ".join(rules["problems"])))
        ok = r.returncode == 0 and not (rules and rules["problems"])
        if ok and asked.returncode:
            say(f"{db['name']}: the oracle found nothing wrong, but THE DRIVER FAILED, exit code {asked.returncode}")
            ok = False
        if ok and not plant and not self.args.workloads:
            write_json(os.path.join(self.raw, f"check-{db['name']}.json"),
                       {"answers_checked": r.stdout.strip().split("\n"), "refused": rules and rules["tried"]})
            self.mark("check", db)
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
        for db in self.databases(only_real=True):
            if self.skip("safety", db):
                continue
            r = self.count_flushes(db)
            write_json(os.path.join(self.raw, f"safety-{db['name']}.json"), r)
            say(f"{db['name']}: {r['commits']} commits, {r['flushes']} flushes ({r['calls']}). "
                + ("Every commit was flushed" if r["ok"] else "NOT ENOUGH FLUSHES"))
            if not r["ok"]:
                raise SystemExit(f"{db['name']} didn't flush every commit")
            self.mark("safety", db)

    def count_flushes(self, db, unsafe=False, n=150):
        """Count the flush system calls the database makes while one client saves n of each kind of write."""
        data = self.fresh(db, f"safety-{os.getpid()}")
        extra = (db.get("unsafe_args") or []) if unsafe else []
        embedded = db.get("embedded")
        options = ["synchronous=OFF"] if embedded and unsafe else []
        with self.server(db, data, self.args.quiet_cores, extra=extra):
            name = f"{self.container(db)}-commits" if embedded else self.container(db)
            strace = f"{self.container(db)}-strace"
            settings = json.loads(self.drive(db, "settings", data=data, options=options))
            p = subprocess.Popen(self.driver_command(db, "commits", "-n", str(n), data=data, name=name, options=options),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            expect(p, "BEGIN")
            pids = open(os.path.join(cgroup_of(name), "cgroup.procs")).read().split()
            trace = os.path.join(self.home, db["name"], "flushes.txt")
            run(["rm", "-f", trace])
            watch = ["docker", "run", "--rm", "--name", strace, "--label", f"baselines.run={os.getpid()}", "--pid", "host", "--cap-add", "SYS_PTRACE",
                     "--security-opt", "seccomp=unconfined", "-v", f"{os.path.dirname(trace)}:/out", TOOLS, "strace", "-f", "-qq",
                     "-e", "trace=fsync,fdatasync,sync_file_range,msync,openat,pwritev2,sync,syncfs", "-o", "/out/flushes.txt"]
            for pid in pids:
                watch += ["-p", pid]
            tracer = subprocess.Popen(watch, stderr=subprocess.PIPE, text=True)
            wait_for_trace(pids)
            p.stdin.write("GO\n")
            p.stdin.flush()
            expect(p, "END")
            saved = json.loads(p.stdout.readline())
            run(["docker", "stop", "-s", "INT", "-t", "10", strace], stdout=subprocess.DEVNULL, check=False)
            tracer.wait()
            p.stdin.close()
            p.wait()
        self.remove(data)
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

    def turns(self):
        """Plan the turns of the timing lock. Each is a list of (database, workloads).

        A turn takes every database in order, one running at a time. Each does a few workloads, and never more than one that
        writes, so every write workload starts from a new copy of the loaded data.

        The large data doesn't fit in memory, and settling one workload pushes out what the last one had warmed up. So there,
        every workload gets a server to itself.
        """
        alone, most = self.size == "large", 3  # each may use 3 GB while it waits
        dbs = self.databases()
        room = max(1, int(min(self.args.turn, LONGEST_TURN - 15) // self.workload_seconds()))
        if self.args.no_lock:
            room = 10**6  # nothing to share, so each database does everything it can in one go
        # Writing changes the shop, even while warming up, so only questions about friends can share a write's turn.
        writes = [[w] for w in self.workloads(writes=True)]
        shop = [w for w in self.workloads(writes=False) if w not in FRIEND_WORKLOADS]
        friends = [w for w in self.workloads(writes=False) if w in FRIEND_WORKLOADS]
        share = 1 if alone else max(1, room // len(dbs))
        jobs = []
        for w in writes:
            now, friends = friends[:share - 1], friends[share - 1:]
            jobs.append(now + w)
        rest = shop + friends
        jobs += [rest[i:i + share] for i in range(0, len(rest), share)]
        waiting = {}
        for db in dbs:
            mine = self.workloads(db=db)
            left = [[w for w in job if w in mine and not self.timed(db, w)] for job in jobs]
            waiting[db["name"]] = [job for job in left if job]
        out = []
        while any(waiting.values()):
            turn, cells = [], 0
            for db in dbs:
                queue = waiting[db["name"]]
                if queue and (not turn or cells + len(queue[0]) <= room) and len(turn) < most:
                    cells += len(queue[0])
                    turn.append((db, queue.pop(0)))
            out.append(turn)
        longest = max((sum(len(ws) for _, ws in t) for t in out), default=0) * self.workload_seconds()
        if longest > LONGEST_TURN and not self.args.no_lock:
            raise SystemExit(f"a turn would hold the timing lock for {longest:.0f} s, and the most allowed is {LONGEST_TURN} s")
        return out

    def time(self):
        turns = self.turns()
        jobs = sum(len(ws) for t in turns for _, ws in t)
        say(f"{jobs} workloads to time in {len(turns)} turns of the lock: about {jobs * self.workload_seconds() / 60:.0f} min measuring, and "
            f"{len(turns) * 1.5:.0f} to {len(turns) * 4} min of copying, starting, settling and checking, plus any wait for the lock")
        for turn in turns:
            self.time_turn(turn)

    def timed(self, db, workload):
        """Is there already a result worth keeping?"""
        path = self.result_path(db, workload)
        if self.args.again or not os.path.exists(path):
            return False
        old = read_json(path)
        return not any("void" in m["notes"] for m in old["measurements"]) and not differences(old.get("depends_on"), self.depends_on("time", db))

    def result_path(self, db, workload):
        return os.path.join(self.raw, f"time-{db['name']}{self.args.tag}-{workload}.json")

    def time_turn(self, turn, **how):
        """Get everything ready outside the lock, on the quiet cores. Take the lock, measure one at a time, and let go."""
        runs = [Run(self, db, ws, number=k, **how) for k, (db, ws) in enumerate(turn)]
        try:
            at_once([r.start for r in runs])
            waited = time.time()
            with held_lock(self.args.lock, self.args.no_lock):
                waited = time.time() - waited
                began = time.time()
                left = lambda: LONGEST_TURN - (time.time() - began)
                for i, r in enumerate(runs):
                    # Whatever the plan doesn't need can go on repeating what a freeze spoiled.
                    planned = sum(len(x.workloads) for x in runs[i:]) * (self.workload_seconds() + 1)
                    r.measure(None if self.args.no_lock else began + LONGEST_TURN + 8,
                              10**6 if self.args.no_lock else max(0, left() - planned))
                held = time.time() - began
            say(f"held the lock for {held:.0f} s after waiting {waited:.0f} s")
            at_once([r.finish for r in runs])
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
        return {"cap": cap, "swap_cap": swap, "used": int(open(os.path.join(group, "memory.current")).read())}

    def balance(self, db, data, out):
        """After writing: do the counts and sums match the ledger, and can we read the rows back?"""
        ledger = os.path.join(out, "ledger.json")
        # Adding up every loaded row again takes Neo4j a quarter of an hour on the large data. There, count everything and add up what's new.
        quick = self.size == "large"
        got = json.loads(self.drive(db, "changes" if quick else "totals", data=data, cores="0-23"))
        want = json.loads(capture(["taskset", "-c", "0-23", "python3", os.path.join(HERE, "oracle.py"), "after", "--csv", self.csv,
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
                "server_cores": cores, "client_cores": client, "quiet_cores": cores, "quiet_client_cores": client})))
        at_once([b.plant_in_one for b in benches])
        caught = [c for b in benches for c in b.caught]
        path = os.path.join(self.raw, "planted.json")
        with held_lock(os.path.join(self.work, "planted.lock"), False):
            others = [c for c in (read_json(path) if os.path.exists(path) else []) if c["database"] not in {c["database"] for c in caught}]
            write_json(path, others + caught)
        if not all(c["caught"] for c in caught):
            raise SystemExit("a check missed a mistake")

    def plant_in_one(self):
        db, self.caught, self.settle_most = self.databases()[0], [], 6

        def note(mistake, check, noticed, detail=""):
            self.caught.append({"mistake": mistake, "database": db["name"], "check": check, "caught": bool(noticed), "detail": str(detail)[:300]})
            say(f"{'caught' if noticed else 'MISSED'}: {mistake} on {db['name']}, by {check}. {str(detail)[:200]}")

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
        text = render(self.results, self.spec, now)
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


def do_all(args, sizes):
    """Everything, from an empty folder to a results page. Steps that are already done are skipped."""
    do(args, "build", sizes[0])
    say(estimate(args, sizes))
    # tiny goes first. It has the cases that would catch a slightly wrong query, and planting mistakes proves that the checks work.
    for size in dict.fromkeys(["tiny", *sizes]):
        for step in ("gen", "answers", "load", "check", "plant" if size == "tiny" else "safety"):
            do(args, step, size)
    if "tiny" in sizes:
        do(args, "safety", "tiny")
    for size in sizes:
        # The stand-ins answer from memory, so the size makes no difference to them.
        do(argparse.Namespace(**vars(args) | {"db": args.db if size == sizes[0] else real_databases(args)}), "time", size, bool(args.db or args.workloads))
    do(args, "report", sizes[0])


# Seconds each step took on the machine in results, with other work running. `start` and `finish` are for one turn of timing, and
# `settle` is for one workload in the slowest database. Nothing has been timed on this large data yet, so its last three are guesses.
STEP_SECONDS = {
    "tiny": {"gen": 1, "answers": 1, "load": 100, "check": 50, "safety": 60, "plant": 1070, "start": 30, "settle": 40, "finish": 10},
    "small": {"gen": 2, "answers": 44, "load": 160, "check": 370, "safety": 60, "start": 45, "settle": 120, "finish": 60},
    "large": {"gen": 190, "answers": 200, "load": 3640, "check": 1000, "safety": 240, "start": 90, "settle": 240, "finish": 240},
}


def estimate(args, sizes):
    """About how long `all` takes, from what each step really took."""
    preset, total, parts = PRESETS[args.preset], 0, []
    for size in dict.fromkeys(["tiny", *sizes]):
        s = STEP_SECONDS[size]
        steps = sum(s.get(k, 0) for k in ("gen", "answers", "load", "check", "safety", "plant") if size in sizes or k not in ("check", "safety"))
        timing = 0
        if size in sizes:
            b = Bench(argparse.Namespace(**vars(args) | {"size": size, "again": True, "db": args.db or (None if size == sizes[0] else real_databases(args))}))
            for turn in b.turns():
                timing += s["start"] + s["finish"] + max(len(ws) for _, ws in turn) * min(s["settle"], args.settle or preset["settle"])
                timing += sum(len(ws) for _, ws in turn) * b.workload_seconds()
        parts.append(f"{size} {steps / 60:.0f} min of preparing and checking" + (f" and {timing / 60:.0f} min of timing" if timing else ""))
        total += steps + timing
    return (f"about {total / 3600:.1f} hours if every step has to run: " + ", ".join(parts)
            + ("" if args.no_lock else ". Waiting for the timing lock comes on top"))


def clean_up():
    """Leave no container of ours behind, however this ends."""
    left = capture(["docker", "ps", "-aq", "--filter", f"label=baselines.run={os.getpid()}"], check=False).split()
    if left:
        remove_containers(*left)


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
        self.settings, self.memory, self.lines, self.out, self.began, self.overran, self.late = {}, None, [], None, time.time(), False, None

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
        self.proc = subprocess.Popen(b.driver_command(db, "time", *args, data=self.data, name=self.client, options=self.options, cores=cores),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        expect(self.proc, "READY", self.why_it_stopped)
        self.memory = b.memory_seen(db, self.server, self.client)

    def measure(self, deadline, spare):
        a = self.bench.args
        guard = None
        if deadline:
            guard = threading.Timer(max(1, deadline - time.time()), self.give_up)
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
            if guard:
                guard.cancel()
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

    def give_up(self):
        """The turn is running over, and other people are waiting for the lock."""
        self.overran = True
        if self.embedded:  # killing docker's own command would leave the container running
            remove_containers(self.client)
        self.proc.kill()

    def why_it_stopped(self):
        code = self.proc.returncode
        if self.overran:
            return "we stopped it, because its turn with the timing lock was running over"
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
        for line in self.lines:
            if line.startswith("RESULT"):
                print(f"  {db['name']:9}{line[6:]}", flush=True)
        self.results = read_json(os.path.join(self.out, "measurements.json"))
        if self.write and db["is_database"]:
            self.balance = b.balance(db, self.data, self.out)
        for m in self.results:
            wrote = m["workload"] in b.spec["writes"]
            m["notes"] = verdict(m, self.balance if wrote else None)
        a = b.args
        for w in self.workloads if self.save else ():
            write_json(b.result_path(db, w), {
                "database": db["name"] + a.tag, "label": db["label"] + (f" ({a.tag.strip('+')})" if a.tag else ""),
                "is_database": db["is_database"], "embedded": self.embedded, "isolation": db["isolation"], "workload": w, "size": b.size,
                "preset": a.preset, "options": self.options, "server_cores": a.server_cores,
                "client_cores": a.server_cores if self.embedded else a.client_cores, "memory": self.memory, "settings": self.settings,
                "balance": self.balance if w in b.spec["writes"] else None,
                "flush_us": next((m["flush_us"] for m in self.results if m["workload"] == w and m.get("flush_us")), None),
                "data": b.data_id(), "depends_on": b.depends_on("time", db), "client": client_id(), "started_from": "a full copy" if self.full_copy else "a clone",
                "measurements": [m for m in self.results if m["workload"] == w]})

    def close(self):
        if self.proc and self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.context:
            self.context.__exit__(None, None, None)
            self.context = None
        for folder in (self.data, self.out):
            if folder:
                self.bench.remove(folder)
        self.data = self.out = None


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
    busy = [subprocess.Popen(["taskset", "-c", cores, "sh", "-c", "while :; do :; done"]) for _ in range(2)]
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
    """Bytes on disk, counting a clone's shared blocks as its own."""
    total = 0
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


def wait_for_trace(pids):
    """Wait until every thread of these processes is being traced."""
    end = time.time() + 30
    while time.time() < end:
        waiting = 0
        for pid in pids:
            for task in glob.glob(f"/proc/{pid}/task/*/status"):
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    if "TracerPid:\t0\n" in open(task).read():
                        waiting += 1
        if not waiting:
            return
        time.sleep(0.1)
    raise SystemExit("couldn't attach strace to every thread")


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
    return "; ".join(notes)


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
    return spread(m) > 0.2 or with_thrown_away(m) is not None or still_climbing(settled) or len(settled) <= 3 or bool(m.get("odd"))


def summary(files, spec):
    """One row for each workload. `~` marks an unsteady result, and a void one shows no number."""
    names = [d for d in spec["databases"] if d["is_database"]]
    found = {(f["database"], f["workload"]): f["measurements"] for f in files if not f.get("options")}
    out = ["Requests a second at 1 / 8 / 32 clients, then the median time with 1 client.", "", "| | " + " | ".join(f"{d['label']} | ms" for d in names) + " |", "| --- |" + " ---: | ---: |" * len(names)]
    for w in spec["workloads"]:
        row, any_here = f"| {w} |", False
        for d in names:
            cells = found.get((d["name"], w), [])
            speeds = []
            for x in cells:
                speeds.append("void" if "void" in x["notes"] else rate(statistics.median(r["per_second"] for r in x["repeats"])) + ("~" if shaky(x) else ""))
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
            "- It wasn't made the same way as the others.", ""]


def client_id():
    """Changes when the client's own code does. A result keeps it, but a new client doesn't mean everything has to be timed again."""
    return hashlib.sha256("".join(file_id(p) for p in sorted(glob.glob(os.path.join(DRIVER_DIR, "*.go"))) if not p.endswith("_test.go")).encode()).hexdigest()[:12]


def made_differently(files, now):
    """What each result was made with that isn't what the repo has now, or isn't what most of its neighbours had. One list for each file."""
    same_for_all = {"data", "preset", "clients", "limit"}  # the rest can differ between databases
    in_repo = {"image", "loading", "settings", "client"}
    made = [(f.get("depends_on") or {}) | {"client": f.get("client")} for f in files]
    out = []
    for f, mine in zip(files, made):
        odd = {k for k in in_repo if mine.get(k) != now.get(f["database"].split("+")[0], {}).get(k)}
        for k in {k for m in made for k in m} - in_repo - ({"options"} if f.get("options") else set()):
            others = [json.dumps(m.get(k), sort_keys=True) for g, m in zip(files, made)
                      if k in same_for_all or (g["database"] == f["database"] and not g.get("options"))]
            if others and json.dumps(mine.get(k), sort_keys=True) != max(sorted(set(others)), key=others.count):
                odd.add(k)
        out.append(sorted(odd))
    return out


def render(folder, spec, now):
    m = read_json(os.path.join(folder, "machine.json"))
    out = ["# Results", "",
           "Generated by `bench.py report` from the JSON files and `notes.md` beside it. Don't edit it by hand.", "",
           f"- **Machine:** {m['processor']}, {m['cores']} cores, {m['memory_gb']} GB, Linux {m['kernel']}, {m['file_system']}",
           f"- **Cores:** servers on {m['server_cores']}, the client on {m['client_cores']}. SQLite and its client share {m['server_cores']}",
           f"- **Memory cap:** {m['memory_cap_bytes'] / 2**30:.0f} GB each, page cache included, no swap", "",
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
    top, odd_ones, old_client = len(out), [], []
    for size in ("tiny", "small", "large"):
        raw = os.path.join(folder, size)
        if size == "tiny" and not glob.glob(os.path.join(raw, "time-*.json")):
            continue  # it's only for planting mistakes
        files = [read_json(p) for p in sorted(glob.glob(os.path.join(raw, "time-*.json")))]
        if len({f.get("data") for f in files}) > 1:
            raise SystemExit(f"{raw} has results from different data. Delete the old ones")
        differs = made_differently(files, now)
        for f, odd in zip(files, differs):
            for x in f["measurements"]:
                x["notes"] = verdict(x, f.get("balance"))  # so a new check also marks older results
                x["odd"] = [k.replace("_", " ") for k in odd if k != "client"]
                if x["odd"]:
                    x["notes"] = "; ".join(filter(None, [x["notes"], "made with different " + " and ".join(x["odd"])]))
            if f["measurements"] and f["measurements"][0]["odd"]:
                odd_ones.append(f"- {size}, {f['label']}, {f['workload']}: {' and '.join(f['measurements'][0]['odd'])}")
            if "client" in odd:
                old_client.append(f)
        loads = {os.path.basename(p)[5:-5]: read_json(p) for p in sorted(glob.glob(os.path.join(raw, "load-*.json")))}
        if not files and not loads:
            continue
        out += [f"## {size.capitalize()} data", "", *(summary(files, spec) if files else ["Nothing here has been timed yet.", ""])]
        if loads:
            out += ["| Loaded size | GB | of which log | Load time |", "| --- | ---: | ---: | ---: |"]
            out += [f"| {n} | {v['bytes'] / 1e9:.2f} | {v['log_bytes'] / 1e9:.2f} | {v['seconds']} s |" for n, v in loads.items()] + [""]
        raw_checks = {os.path.basename(p)[6:-5]: read_json(p) for p in sorted(glob.glob(os.path.join(raw, "check-*.json")))}
        checks = {n: c["answers_checked"] for n, c in raw_checks.items()}
        if checks:
            out += ["| Marked against the CSV files | Answers | Verdict |", "| --- | ---: | --- |"]
            count = lambda lines: sum(map(int, re.findall(r": (\d+) answers checked", "\n".join(lines))))
            out += [f"| {n} | {count(v):,} | {v[-1].strip()} |" for n, v in checks.items()] + [""]
            tried = {n: c["refused"] for n, c in raw_checks.items() if c.get("refused")}
            if tried:
                out += ["Orders that must be refused, such as one for a product that doesn't exist, all were, and changed nothing: "
                        + ", ".join(f"{k} tried on {n}" for n, k in tried.items()) + ".", ""]
        safety = {os.path.basename(p)[7:-5]: read_json(p) for p in sorted(glob.glob(os.path.join(raw, "safety-*.json")))}
        if safety:
            out += ["| Saving, one client | Commits | Flushes seen |", "| --- | ---: | ---: |"]
            out += [f"| {n} | {v['commits']:,} | {v['flushes']:,} |" for n, v in safety.items()] + [""]
        clones = os.path.join(raw, "clone-test.json")
        if os.path.exists(clones):
            out += clone_table(read_json(clones))
        have = {(f["database"], f["workload"]) for f in files if not f.get("options") and not any("void" in x["notes"] for x in f["measurements"])}
        gaps = [f"{d['label']}: {', '.join(w) if len(w) < len(spec['workloads']) else 'everything'}" for d in spec["databases"] if d["is_database"]
                if (w := [w for w in spec["workloads"] if (d["name"], w) not in have and w not in (d.get("cannot") or {})])]
        if gaps:
            out += ["**Not measured yet, or void:**", ""] + [f"- {g}" for g in gaps] + [""]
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
            flushes = {f["label"]: f["flush_us"]["p50"] for f, _ in rows if f.get("flush_us")}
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
                server = "–" if f["embedded"] or f["database"] == "noop" else f"{mean('server_cores'):.1f}"
                out.append(
                    f"| {name} | {x['clients']} | {rate(statistics.median(r['per_second'] for r in x['repeats']))} | {100 * spread(x):.0f}% | "
                    f"{ms(x['p50_us'])} | {cell_time(x, 'p95_us', 200)} | {cell_time(x, 'p99_us', 1000)} | {x['requests']:,} | {server} | "
                    f"{mean('client_cores'):.1f} | {kilobytes(each('read_bytes'))} | {kilobytes(each('write_bytes'))} | {x['notes']} |")
            out.append("")
        other = [(r["load_1min"], (r["other_read_bytes"] + r["other_write_bytes"]) / r["seconds"] / 1e6)
                 for f in files for x in f["measurements"] for r in x["repeats"] if r["seconds"]]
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
    planted = [c for p in sorted(glob.glob(os.path.join(folder, "*", "planted.json"))) for c in read_json(p)]
    if planted:
        out += ["## Mistakes made on purpose", "", "`bench.py plant` makes each one, on the tiny data, and says whether the check noticed.", "",
                "| Mistake | Database | Check | Noticed? |", "| --- | --- | --- | --- |"]
        out += [f"| {c['mistake']} | {c['database']} | {c['check']} | {'yes' if c['caught'] else '**no**'} |" for c in planted] + [""]
    return "\n".join(out)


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


def compare(a, b):
    """Two result sets side by side. Marks a change that's bigger than both spreads."""
    def index(folder):
        found = {}
        for p in glob.glob(os.path.join(folder, "*", "time-*.json")):
            f = read_json(p)
            for m in f["measurements"]:
                found[(f["size"], f["workload"], " ".join([f["database"], *f.get("options", [])]), m["clients"])] = m
        return found

    one, two = index(a), index(b)
    both = sorted(set(one) & set(two))
    if not both:
        raise SystemExit("these two result sets have no measurement in common")
    print(f"{'size':6} {'workload':21} {'database':20} {'clients':>7} {'first':>10} {'second':>10} {'change':>8}")
    moved = 0
    for k in both:
        if any("void" in s[k]["notes"] for s in (one, two)):
            print(f"{k[0]:6} {k[1]:21} {k[2]:20} {k[3]:>7} void in one of them, so there's nothing to compare")
            continue
        x, y = (statistics.median(r["per_second"] for r in s[k]["repeats"]) for s in (one, two))
        change = y / x - 1 if x else 0
        real = abs(change) > max(0.05, spread(one[k]), spread(two[k]))
        moved += real
        print(f"{k[0]:6} {k[1]:21} {k[2]:20} {k[3]:>7} {rate(x):>10} {rate(y):>10} {100 * change:>+7.0f}% {'<-- more than the spread' if real else ''}")
    print(f"{len(both)} measurements in both, {moved} changed by more than their spread. "
          f"Only in the first: {len(set(one) - set(two))}. Only in the second: {len(set(two) - set(one))}.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = ["all", "build", "gen", "answers", "load", "check", "safety", "clone-test", "plant", "time", "report", "compare"]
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
    p.add_argument("--opt", action="append", default=[], help="name=value for the adapter, such as isolation=serializable")
    p.add_argument("--tag", default="", help="added to the database's name in the results, for a second configuration")
    p.add_argument("--server-cores", default="24-27")
    p.add_argument("--client-cores", default="28-31")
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
    a = p.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))  # so containers are stopped on the way out
    if a.step == "compare":
        if len(a.folders) != 2:
            p.error("compare needs two results folders")
        compare(*a.folders)
        return
    if a.folders:
        p.error("only compare takes folders")
    sizes = (a.size or ("small,large" if a.step == "all" else "small")).split(",")
    a.size = sizes[0]
    if not set(sizes) <= set(SIZES):
        p.error(f"--size takes {', '.join(SIZES)}")
    if "large" in sizes and a.step == "plant":
        p.error("plant mistakes on tiny or small data")
    os.environ["PORT_SHIFT"] = str(a.port_shift)  # for the driver
    os.makedirs(a.work, exist_ok=True)
    atexit.register(clean_up)
    if a.step == "all":
        do_all(a, sizes)
    else:
        for size in sizes[:1] if a.step in ("build", "report") else sizes:
            do(a, a.step, size)


if __name__ == "__main__":
    main()
