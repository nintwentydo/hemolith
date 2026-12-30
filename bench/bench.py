#!/usr/bin/env python3
"""Builds the data, loads each database, checks every answer, then times them all the same way.

    python3 bench/bench.py all --size small --preset first

Each step can also run alone: build, gen, answers, load, check, safety, clone-test, plant, time, report, compare.
A step that has already finished is skipped, unless you pass --again. See README.md.
"""

import argparse
import contextlib
import datetime
import fcntl
import glob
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
    # A chunk is the workloads that share one turn of the timing lock.
    "first": {"repeats": 3, "seconds": 3.0, "warm": 1.5, "settle": 12.0},
    "final": {"repeats": 5, "seconds": 10.0, "warm": 5.0, "settle": 40.0},
}
CLIENTS = [1, 8, 32]
LONGEST_CHUNK = 290  # seconds. The lock may be held for five minutes at most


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

    def workloads(self, writes=None):
        names = self.args.workloads.split(",") if self.args.workloads else self.spec["workloads"]
        return [w for w in names if writes is None or (w in self.spec["writes"]) == writes]

    def base(self, db):
        return os.path.join(self.home, db["name"], "loaded")

    def done(self, *parts):
        """Path of the marker that says a step has finished."""
        return os.path.join(self.home, "done", "-".join(parts))

    def skip(self, *parts):
        if os.path.exists(self.done(*parts)) and not self.args.again:
            say(f"{' '.join(parts)}: already done")
            return True
        return False

    def mark(self, *parts):
        os.makedirs(os.path.dirname(self.done(*parts)), exist_ok=True)
        with open(self.done(*parts), "w") as f:
            f.write(datetime.datetime.now(datetime.timezone.utc).isoformat() + "\n")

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
        return f"baselines-{db['name']}"

    def docker_args(self, db, data, cores, memory=MEMORY):
        a = ["docker", "run", "--name", self.container(db), "--network", "host", "--user", f"{os.getuid()}:{os.getgid()}",
             "--memory", str(memory), "--memory-swap", str(memory), "--shm-size", "1g", "--cpuset-cpus", cores,
             "--ulimit", "nofile=65536:65536", "--stop-timeout", "120",
             "-e", f"CORES={len(core_list(self.args.server_cores))}", "-e", f"GOMAXPROCS={len(core_list(self.args.server_cores))}",
             "-v", f"{SETTINGS}:/settings:ro", "-v", f"{self.passwd()}:/etc/passwd:ro"]
        if data:
            a += ["-v", f"{data}:/data"]
        if db.get("needs_pool") or db.get("embedded"):
            a += ["-v", f"{self.driver}:/driver:ro", "-v", f"{self.pool}:/pool:ro"]
        for k, v in (db.get("env") or {}).items():
            a += ["-e", f"{k}={v}"]
        return a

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
            run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, check=False)

    @contextlib.contextmanager
    def server(self, db, data, cores, extra=(), memory=MEMORY):
        """Run a database's server. For one that runs inside the client, or needs no server, this does nothing."""
        if db.get("embedded") or not db.get("image"):
            yield None
            return
        with held_lock(os.path.join(self.work, f"{db['name']}.in-use"), False):  # one server of each kind at a time
            with self.running(db, data, cores, extra, memory) as server:
                yield server

    @contextlib.contextmanager
    def running(self, db, data, cores, extra, memory):
        self.stop(db)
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
            a[a.index("--name") + 1] = name or f"baselines-{db['name']}-{command}-{os.getpid()}"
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

    def gen(self):
        if self.skip("gen"):
            return
        began = time.time()
        run(["taskset", "-c", "0-23", self.driver, "gen", "-size", self.size, "-out", self.csv])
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
        self.mark("answers")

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
            if self.skip("load", db["name"]):
                continue
            began = time.time()
            data = self.base(db)
            self.remove(data)
            os.makedirs(data)
            plain = self.plain_csv() if db.get("plain_csv") else None
            # Loading isn't timed, so it may use more memory and cores than the measurements do.
            for step in db.get("prepare") or []:
                c = self.docker_args(db, data, "0-23", 4 << 30) + ["--rm", "--cpus", "8", "-v", f"{self.csv}:/csv:ro"]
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
            self.mark("load", db["name"])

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
        for db in self.databases():
            if self.skip("check", db["name"]):
                continue
            ok &= self.check_one(db)
        if not ok:
            raise SystemExit("at least one database gave a wrong answer")

    def check_one(self, db, plant=None):
        out = os.path.join(self.home, db["name"], "answers")
        self.remove(out)
        os.makedirs(out)
        data = self.fresh(db, "check") if db["is_database"] else None
        args = ["-out", self.inside(db, out), "-clients", "8"]
        if plant:
            args += ["-plant", plant]
        if self.args.workloads:
            args += ["-workloads", self.args.workloads]
        with self.server(db, data, self.args.quiet_cores):
            print(self.drive(db, "ask", *args, data=data, check=False, options=self.args.opt), end="")
        if not db["is_database"]:
            # The stand-ins hand back the expected answers, with made-up people in the middle of each route.
            self.mark("check", db["name"])
            return True
        r = subprocess.run(["taskset", "-c", "0-23", "python3", os.path.join(HERE, "oracle.py"), "compare", "--csv", self.csv,
                            "--pool", self.pool, "--got", out, "--only", self.args.workloads], text=True, capture_output=True)
        print(r.stdout[-2500:], end="")
        self.last_problems = [line.strip() for line in r.stdout.split("\n") if "WRONG" in line][:2]
        if r.returncode not in (0, 1) or r.stderr:
            raise SystemExit("the oracle failed: " + r.stderr[-2000:])
        say(f"{db['name']}: " + ("every answer is right" if r.returncode == 0 else "WRONG ANSWERS"))
        if r.returncode == 0 and not plant and not self.args.workloads:
            write_json(os.path.join(self.raw, f"check-{db['name']}.json"), {"answers_checked": r.stdout.strip().split("\n")})
            self.mark("check", db["name"])
        return r.returncode == 0

    def fresh(self, db, purpose, full=False):
        """A new copy of the loaded database, out of Linux's cache."""
        if not os.path.exists(self.done("load", db["name"])):
            raise SystemExit(f"load {db['name']} first")
        target = os.path.join(self.home, db["name"], purpose)
        self.copy(self.base(db), target, db.get("log_dirs") or [], full)
        self.evict(target)
        return target

    # ------------------------------------------------------------ is saving really on?

    def safety(self):
        for db in self.databases(only_real=True):
            if self.skip("safety", db["name"]):
                continue
            r = self.count_flushes(db)
            write_json(os.path.join(self.raw, f"safety-{db['name']}.json"), r)
            say(f"{db['name']}: {r['commits']} commits, {r['flushes']} flushes ({r['calls']}). "
                + ("Every commit was flushed" if r["ok"] else "NOT ENOUGH FLUSHES"))
            if not r["ok"]:
                raise SystemExit(f"{db['name']} didn't flush every commit")
            self.mark("safety", db["name"])

    def count_flushes(self, db, unsafe=False, n=150):
        """Count the flush system calls the database makes while one client saves n of each kind of write."""
        data = self.fresh(db, "safety")
        extra = (db.get("unsafe_args") or []) if unsafe else []
        embedded = db.get("embedded")
        options = ["synchronous=OFF"] if embedded and unsafe else []
        with self.server(db, data, self.args.quiet_cores, extra=extra):
            name = f"baselines-{db['name']}-commits" if embedded else self.container(db)
            settings = json.loads(self.drive(db, "settings", data=data, options=options))
            p = subprocess.Popen(self.driver_command(db, "commits", "-n", str(n), data=data, name=name, options=options),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            expect(p, "BEGIN")
            pids = open(os.path.join(cgroup_of(name), "cgroup.procs")).read().split()
            trace = os.path.join(self.home, db["name"], "flushes.txt")
            run(["rm", "-f", trace])
            watch = ["docker", "run", "--rm", "--name", f"baselines-{db['name']}-strace", "--pid", "host", "--cap-add", "SYS_PTRACE",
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
            run(["docker", "stop", "-s", "INT", "-t", "10", f"baselines-{db['name']}-strace"], stdout=subprocess.DEVNULL, check=False)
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

    def chunks(self):
        """Group workloads so each turn of the lock stays short. Each write workload gets a chunk and a fresh copy of its own."""
        p = PRESETS[self.args.preset]
        slack = 2.0  # a slow request can outlast the end of its repeat
        each = len(self.counts()) * (p["warm"] + p["repeats"] * p["seconds"] + slack)
        out, group = [], []
        for w in self.workloads(writes=False):
            if group and (len(group) + 1) * each > min(LONGEST_CHUNK, self.args.chunk):
                out.append(group)
                group = []
            group.append(w)
        if group:
            out.append(group)
        out += [[w] for w in self.workloads(writes=True)]
        for c in out:
            if len(c) * each > LONGEST_CHUNK and not self.args.no_lock:
                raise SystemExit(f"{c} would hold the timing lock for {len(c) * each:.0f} s, and the most allowed is {LONGEST_CHUNK} s")
        return out, each

    def counts(self):
        return [int(c) for c in self.args.clients.split(",")]

    def time(self):
        chunks, each = self.chunks()
        dbs = self.databases()
        p = PRESETS[self.args.preset]
        locked = sum(len(c) for c in chunks) * each * len(dbs)
        outside = len(dbs) * sum(45 + len(c) * p["settle"] for c in chunks)
        say(f"timing {len(dbs)} databases: about {locked / 60:.0f} min measuring, and up to {outside / 60:.0f} min of copying, "
            "starting, settling and checking, plus any wait for the lock")
        for chunk in chunks:
            for db in dbs:
                missing = [w for w in chunk if self.args.again or not os.path.exists(self.result_path(db, w))]
                if missing:
                    self.time_chunk(db, missing)

    def result_path(self, db, workload):
        return os.path.join(self.raw, f"time-{db['name']}{self.args.tag}-{workload}.json")

    def time_chunk(self, db, workloads, plant=None, full_copy=False, options=(), save=True):
        """Settle outside the lock on the quiet cores, take the lock, move to the timing cores, measure, let go."""
        p = PRESETS[self.args.preset]
        a = self.args
        name = db["name"]
        write = any(w in self.spec["writes"] for w in workloads)
        data = self.fresh(db, "timing", full_copy) if db["is_database"] else None
        out = ensure(os.path.join(self.home, name, "out"))
        options = [*a.opt, *options]
        embedded = db.get("embedded")
        with self.server(db, data, a.quiet_cores) as server:
            client_name = f"baselines-{name}-client"
            args = ["-workloads", ",".join(workloads), "-clients", a.clients, "-repeats", str(p["repeats"]),
                    "-seconds", str(p["seconds"]), "-warm", str(p["warm"]), "-settle", str(p["settle"]),
                    "-limit", str(a.limit), "-out", self.inside(db, out), "-disk", self.disk]
            if embedded:
                args += ["-cgroup", "/sys/fs/cgroup"]
            elif server:
                args += ["-cgroup", server.cgroup]
            if plant:
                args += ["-plant", plant]
            proc = subprocess.Popen(self.driver_command(db, "time", *args, data=data, name=client_name, options=options),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                expect(proc, "READY")
                memory = self.memory_seen(db, server, client_name)
                waited = time.time()
                with held_lock(a.lock, a.no_lock):
                    waited = time.time() - waited
                    began = time.time()
                    guard = None
                    if not a.no_lock:
                        guard = threading.Timer(LONGEST_CHUNK, proc.kill)
                        guard.start()
                    if embedded:
                        move_container(client_name, a.server_cores)
                    else:
                        if server:
                            move_container(server.name, a.server_cores)
                        move_process(proc.pid, a.client_cores)
                    proc.stdin.write("GO\n")
                    proc.stdin.flush()
                    lines = expect(proc, "DONE")
                    if guard:
                        guard.cancel()
                    if server:
                        move_container(server.name, a.quiet_cores)
                    held = time.time() - began
            finally:
                if proc.poll() is None:
                    proc.stdin.close()
                    try:
                        proc.wait(60)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            if proc.returncode:
                raise SystemExit(f"{name}: the driver failed")
            for line in lines:
                if line.startswith("RESULT"):
                    print(f"  {name:9}{line[6:]}", flush=True)
            say(f"{name}: held the lock for {held:.0f} s after waiting {waited:.0f} s")
            results = read_json(os.path.join(out, "measurements.json"))
            balance = self.balance(db, data, out) if write and db["is_database"] else None
            settings = json.loads(self.drive(db, "settings", data=data, options=options)) if save else {}
        for m in results:
            m["notes"] = verdict(m, balance)
        if save:
            for w in workloads:
                write_json(self.result_path(db, w), {
                    "database": name + a.tag, "label": db["label"] + (f" ({a.tag.strip('+')})" if a.tag else ""),
                    "is_database": db["is_database"], "embedded": bool(embedded), "isolation": db["isolation"], "workload": w, "size": self.size,
                    "preset": a.preset, "options": options, "server_cores": a.server_cores,
                    "client_cores": a.server_cores if embedded else a.client_cores, "memory": memory, "settings": settings,
                    "balance": balance, "measurements": [m for m in results if m["workload"] == w]})
        if data:
            self.remove(data)
        return results, balance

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
        return {"cap": cap, "swap_cap": swap, "used": int(open(os.path.join(group, "memory.current")).read())}

    def balance(self, db, data, out):
        """After writing: do the counts and sums match the ledger, and can we read the rows back?"""
        ledger = os.path.join(out, "ledger.json")
        got = json.loads(self.drive(db, "totals", data=data, cores="0-23"))
        want = json.loads(capture(["taskset", "-c", "0-23", "python3", os.path.join(HERE, "oracle.py"), "after", "--csv", self.csv,
                                   "--pool", self.pool, "--ledger", ledger]))
        back = json.loads(self.drive(db, "readback", "-ledger", self.inside(db, ledger), data=data))
        unknown = read_json(ledger)["unknown"]
        off = {k: got.get(k, 0) - want[k] for k in want if got.get(k) != want[k]}
        ok = not off and not back["wrong"] and not unknown
        say(f"{db['name']}: " + (f"counts and sums balance, and {back['checked']} rows read back" if ok
                                 else f"WRITES DON'T BALANCE: off by {off}, read back {back}, unknown outcomes {unknown}"))
        return {"ok": ok, "off_by": off, "read_back": back, "unknown_outcomes": unknown}

    # ------------------------------------------------------------ mistakes on purpose

    def plant(self):
        """Make each mistake, and show which check notices. Fails if a check stays quiet."""
        dbs = self.databases(only_real=True)
        saved = self.args.opt, self.args.clients, self.args.no_lock
        self.args.clients = "8"
        self.args.no_lock = True  # nothing here is a measurement, so it stays on the quiet cores
        timing_cores = self.args.server_cores, self.args.client_cores
        self.args.server_cores, self.args.client_cores = self.args.quiet_cores, self.args.quiet_client_cores
        caught = []

        def note(mistake, db, check, noticed, detail=""):
            caught.append({"mistake": mistake, "database": db, "check": check, "caught": bool(noticed), "detail": str(detail)[:300]})
            say(f"{'caught' if noticed else 'MISSED'}: {mistake} on {db}, by {check}. {str(detail)[:200]}")

        for db in dbs:
            n = db["name"]
            self.args.workloads = "order_by_id,shortest_route"
            note("nothing (the same check, with no mistake)", n, "the oracle's marking staying quiet", self.check_one(db))
            note("one wrong answer in 90", n, "the oracle's marking", not self.check_one(db, "wrong-answer"), "; ".join(self.last_problems))
            self.args.workloads = ""
            r, _ = self.time_chunk(db, ["order_by_id"], plant="wrong-answer", save=False)
            note("one wrong answer in 90", n, "comparing every timed answer", r[0]["wrong"] and "void" in r[0]["notes"], r[0]["notes"])
            _, b = self.time_chunk(db, ["insert_order"], plant="lost-write", save=False)
            note("a write reported but never sent", n, "counts after the run", not b["ok"], b["off_by"])
            _, b = self.time_chunk(db, ["place_order"], plant="half-order", save=False)
            note("an order that lost its lines", n, "counts after the run", not b["ok"], b["off_by"])
            r, _ = self.time_chunk(db, ["place_order"], plant="oversell", save=False)
            note("an order accepted without enough stock", n, "comparing every timed answer", r[0]["wrong"], r[0]["notes"])
            if db.get("unsafe_args"):
                f = self.count_flushes(db, unsafe=True)
                note("saving turned off", n, "counting flushes", not f["ok"], f"{f['commits']} commits, {f['flushes']} flushes")
        r, _ = self.time_chunk(dbs[0], ["order_by_id"], plant="busy-client", save=False)
        note("a client with no spare CPU", dbs[0]["name"], "client CPU", "client was the limit" in r[0]["notes"], r[0]["notes"])
        self.args.opt, self.args.clients, self.args.no_lock = saved
        self.args.server_cores, self.args.client_cores = timing_cores
        path = os.path.join(self.raw, "planted.json")
        old = [c for c in (read_json(path) if os.path.exists(path) else []) if c["database"] not in {d["name"] for d in dbs}]
        write_json(path, old + caught)
        if not all(c["caught"] for c in caught):
            raise SystemExit("a check missed a mistake")

    def clone_test(self):
        """Does starting from a clone change write speed, compared with a full copy?"""
        out = {}
        for db in self.databases(only_real=True):
            for w in ("insert_order", "place_order"):
                for full in (False, True, False, True):
                    r, _ = self.time_chunk(db, [w], full_copy=full, save=False)
                    for m in r:
                        key = f"{db['name']} {w} {m['clients']} clients"
                        out.setdefault(key, {"clone": [], "full copy": []})["full copy" if full else "clone"] += [
                            round(x["per_second"], 1) for x in m["repeats"]]
            write_json(os.path.join(self.raw, "clone-test.json"), out)
        for k, v in out.items():
            c, f = statistics.median(v["clone"]), statistics.median(v["full copy"])
            say(f"{k}: clone {c:.0f}/s, full copy {f:.0f}/s, {100 * (c / f - 1):+.0f}%")

    # ------------------------------------------------------------ the report

    def report(self):
        write_json(os.path.join(self.results, "machine.json"), machine(self))
        text = render(self.results, self.spec)
        path = os.path.join(self.results, "README.md")
        with open(path, "w") as f:
            f.write(text)
        say(f"wrote {os.path.relpath(path)}")

    def all(self):
        self.build()
        self.gen()
        self.answers()
        self.load()
        self.check()
        self.safety()
        self.time()
        self.report()


class Server:
    def __init__(self, name):
        self.name = name
        self.cgroup = cgroup_of(name)


# ---------------------------------------------------------------- small helpers


def ensure(folder):
    os.makedirs(folder, exist_ok=True)
    return folder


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


def expect(proc, word):
    """Read lines until this word. Returns the lines before it."""
    lines = []
    for line in proc.stdout:
        line = line.rstrip("\n")
        if line == word:
            return lines
        lines.append(line)
    proc.wait()
    raise SystemExit(f"the driver stopped before saying {word} (exit code {proc.returncode}): " + "\n".join(lines[-5:]))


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


def verdict(m, balance):
    """What a reader must know about a measurement before trusting it."""
    notes = []
    if m["wrong"]:
        notes.append(f"void: {m['wrong']} wrong answers")
    if balance and not balance["ok"]:
        notes.append("void: writes don't balance")
    if m["timeouts"]:
        notes.append(f"{m['timeouts']} timed out")
    if m["errors"] > m["timeouts"]:
        notes.append(f"{m['errors'] - m['timeouts']} errors")
    busiest = max(r["client_cores"] for r in m["repeats"])
    if m["database"] != "sqlite" and busiest > 0.8 * m["client_cores_allowed"]:
        notes.append("client was the limit")
    if spread(m) > 0.2:
        notes.append(f"unsteady ({100 * spread(m):.0f}% spread)")
    if m.get("stopped_early"):
        notes.append("ran out of orders to delete")
    return "; ".join(notes)


def machine(bench):
    cpu = next((l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name")), "unknown")
    memory = int(re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read())[1]) * 1024
    kind = capture(["findmnt", "-no", "FSTYPE", "-T", bench.work]).strip()
    return {"processor": cpu, "cores": os.cpu_count(), "memory_gb": round(memory / 1e9), "kernel": platform.release(), "file_system": kind,
            "server_cores": bench.args.server_cores, "client_cores": bench.args.client_cores, "memory_cap_bytes": MEMORY,
            "flush_us": flush_time(bench.work)}


def flush_time(folder):
    """How long one 4 KB write and flush takes on this disk. A floor for every commit."""
    path = os.path.join(folder, "flush.tmp")
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.write(fd, bytes(1 << 22))
        os.fsync(fd)
        times = []
        for i in range(300):
            began = time.perf_counter()
            os.pwrite(fd, b"x" * 4096, i * 4096)
            os.fdatasync(fd)
            times.append(1e6 * (time.perf_counter() - began))
    finally:
        os.close(fd)
        os.unlink(path)
    times.sort()
    return {"p50": round(times[150]), "p95": round(times[285])}


def rate(v):
    return f"{v:,.0f}" if v >= 100 else f"{v:,.1f}"


def ms(us):
    v = us / 1000
    return f"{v:.2f}" if v < 10 else f"{v:,.0f}"


def cell_time(m, which, needed):
    return ms(m[which]) if m["requests"] >= needed else "–"


def render(folder, spec):
    m = read_json(os.path.join(folder, "machine.json"))
    out = ["# Results", "",
           "Generated by `bench.py report` from the JSON files beside it. Don't edit it by hand.", "",
           f"- **Machine:** {m['processor']}, {m['cores']} cores, {m['memory_gb']} GB, Linux {m['kernel']}, {m['file_system']}",
           f"- **Cores:** servers on {m['server_cores']}, the client on {m['client_cores']}. SQLite and its client share {m['server_cores']}",
           f"- **Memory cap:** {m['memory_cap_bytes'] / 2**30:.0f} GB each, page cache included, no swap",
           f"- **One 4 KB write and flush, alone:** {m['flush_us']['p50']} µs in the middle, {m['flush_us']['p95']} µs at the 95th percentile", "",
           "Each client sends its next request as soon as it has the last answer. Speeds are requests per second, the median of the repeats. "
           "Spread is the highest repeat minus the lowest, over the median. Times are in milliseconds. "
           "A dash means there were too few requests to say.", ""]
    for size in ("small", "large"):
        raw = os.path.join(folder, size)
        files = [read_json(p) for p in sorted(glob.glob(os.path.join(raw, "time-*.json")))]
        loads = {os.path.basename(p)[5:-5]: read_json(p) for p in sorted(glob.glob(os.path.join(raw, "load-*.json")))}
        if not files and not loads:
            continue
        out += [f"## {size.capitalize()} data", ""]
        if loads:
            out += ["| Loaded size | GB | of which log | Load time |", "| --- | ---: | ---: | ---: |"]
            out += [f"| {n} | {v['bytes'] / 1e9:.2f} | {v['log_bytes'] / 1e9:.2f} | {v['seconds']} s |" for n, v in loads.items()] + [""]
        safety = {os.path.basename(p)[7:-5]: read_json(p) for p in sorted(glob.glob(os.path.join(raw, "safety-*.json")))}
        if safety:
            out += ["| Saving, one client | Commits | Flushes seen |", "| --- | ---: | ---: |"]
            out += [f"| {n} | {v['commits']:,} | {v['flushes']:,} |" for n, v in safety.items()] + [""]
        for w in spec["workloads"]:
            rows = [(f, x) for f in files if f["workload"] == w for x in f["measurements"]]
            if not rows:
                continue
            out += [f"### {w}", "",
                    "| | Clients | Per second | Spread | 50th | 95th | 99th | Requests | Server cores | Client cores | Read/req | Written/req | Notes |",
                    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
            rows.sort(key=lambda r: (r[1]["clients"], not r[0]["is_database"], r[0]["database"]))
            for f, x in rows:
                n = max(1, x["requests"])
                mean = lambda k: statistics.mean(r[k] for r in x["repeats"])
                each = lambda k: sum(r[k] for r in x["repeats"]) / n
                name = f["label"] if f["is_database"] else f"*{f['label']}*"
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
    return "\n".join(out)


def kilobytes(n):
    return "0" if n < 50 else f"{n / 1000:.1f} KB" if n < 1e6 else f"{n / 1e6:.1f} MB"


def compare(a, b):
    """Two result sets side by side. Marks a change that's bigger than both spreads."""
    def index(folder):
        found = {}
        for p in glob.glob(os.path.join(folder, "*", "time-*.json")):
            f = read_json(p)
            for m in f["measurements"]:
                found[(f["size"], f["workload"], f["database"], m["clients"])] = m
        return found

    one, two = index(a), index(b)
    both = sorted(set(one) & set(two))
    if not both:
        raise SystemExit("these two result sets have no measurement in common")
    print(f"{'size':6} {'workload':21} {'database':20} {'clients':>7} {'first':>10} {'second':>10} {'change':>8}")
    moved = 0
    for k in both:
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
    p.add_argument("--size", default="small", choices=["tiny", "small", "large"])
    p.add_argument("--preset", default="first", choices=sorted(PRESETS))
    p.add_argument("--name", default="2026-12-31", help="results go in results/PRESET-NAME")
    p.add_argument("--results", help="or name the results folder yourself")
    p.add_argument("--db", default="", help="only these databases, comma-separated")
    p.add_argument("--workloads", default="", help="only these workloads, comma-separated")
    p.add_argument("--clients", default=",".join(map(str, CLIENTS)))
    p.add_argument("--opt", action="append", default=[], help="name=value for the adapter, such as isolation=serializable")
    p.add_argument("--tag", default="", help="added to the database's name in the results, for a second configuration")
    p.add_argument("--server-cores", default="24-27")
    p.add_argument("--client-cores", default="28-31")
    p.add_argument("--quiet-cores", default="20-23", help="where servers sit outside the lock")
    p.add_argument("--quiet-client-cores", default="16-19", help="where the client sits outside the lock")
    p.add_argument("--limit", type=float, default=10, help="seconds before a slow request counts as failed")
    p.add_argument("--chunk", type=float, default=240, help="most seconds to hold the lock at once")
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
    if a.size == "large" and a.step == "plant":
        p.error("plant mistakes on tiny or small data")
    os.makedirs(a.work, exist_ok=True)
    getattr(Bench(a), a.step.replace("-", "_"))()


if __name__ == "__main__":
    main()
