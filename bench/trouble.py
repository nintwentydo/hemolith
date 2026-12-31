#!/usr/bin/env python3
"""Makes servers fail on purpose, to prove that one bad database doesn't stop a whole run or look like a good one.

    python3 bench/trouble.py --base WORK --data DATA --work FOLDER

WORK is a working folder where `bench.py all --size tiny` has finished, so nothing has to be loaded again. Each kind of trouble gets a clone of it, runs
`all` on the tiny data with the shortest settings, and has Hemolith fail once in its own way beside a Postgres that's fine. Then we look at the results:
Hemolith's failure has to be there under its real name, with no figure for what failed, and Postgres has to be complete. After that the same command runs
again without the trouble. It has to do what's missing and nothing else. This isn't a measurement, and its results don't go anywhere.
"""

import argparse
import contextlib
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench  # noqa: E402

VICTIM, OTHER = "hemolith", "postgres"
WORKLOAD = "customer_orders"  # the one that's being timed when a server dies or hangs
# What happens, and then how the results have to say it: the step, the workload if there is one, and the words.
KINDS = {
    "dies-in-check": ("check", None, "stopped by itself"),
    "hangs-in-check": ("check", None, "stopped answering"),
    "dies-in-timing": ("time", WORKLOAD, "stopped by itself"),
    "hangs-in-timing": ("time", WORKLOAD, "stopped answering"),
    "ends-at-once": ("check", None, "never started"),
    "never-listens": ("check", None, "never started"),
    "wrong-answer": ("check", None, "gave a wrong answer"),
    "cut-off": (None, None, None),
    "told-to-stop": (None, None, None),
    "told-while-starting": (None, None, None),
}
# When to stop a run that's still getting its first servers ready, in threads of their own: so many seconds after it has started a program like this.
EARLY = [("cp", 0), ("docker run", 0), ("docker run", 0.3), ("driver wait", 0), ("driver time", 0), ("driver time", 1)]


def soon(seconds, what, container):
    """Do something to a container a little later, while it's busy. A frozen one gets a STOP for each of its processes. `docker pause` won't do,
    because Docker wakes a paused container when it gets a signal, and the runner sends one to ask a late server what it's doing."""
    def go():
        time.sleep(seconds)
        print("TROUBLE:", what, container, flush=True)
        if what == "kill":
            subprocess.run(["docker", "kill", "-s", "KILL", container], stdout=subprocess.DEVNULL)
            return
        for pid in bench.text_of(os.path.join(bench.cgroup_of(container), "cgroup.procs")).split():
            os.kill(int(pid), signal.SIGSTOP)

    threading.Thread(target=go, daemon=True).start()


def make(kind, args):
    """Change this process's copy of the runner so that it meets this kind of trouble. It never changes a file."""
    B, R = bench.Bench, bench.Run
    bench.START_SECONDS, bench.QUIET_SECONDS = 8, 12  # so that waiting for a server that hangs doesn't take all day
    step, _, _ = KINDS[kind]
    action = "kill" if kind.startswith("dies") else "freeze"
    if kind.startswith(("dies", "hangs")) and step == "check":
        within = B.within

        def trouble_while_asking(self, db, command, c, **kw):
            if db["name"] == VICTIM and command == "ask":
                soon(0.3, action, self.container(db))
            return within(self, db, command, c, **kw)

        B.within = trouble_while_asking
    elif kind.startswith(("dies", "hangs")):
        measure = R.measure

        def trouble_while_timing(self, *a):
            if self.db["name"] == VICTIM and self.workloads == [WORKLOAD]:
                soon(0.5, action, self.server.name)
            return measure(self, *a)

        def by_itself(self, dbs=None, turns=B.turns):  # so that nothing else is lost with this workload's server
            planned = turns(self, dbs)
            alone = [[(db, [WORKLOAD])] for turn in planned for db, ws in turn if db["name"] == VICTIM and WORKLOAD in ws]
            rest = [[(db, [w for w in ws if db["name"] != VICTIM or w != WORKLOAD]) for db, ws in turn] for turn in planned]
            return alone + [turn for turn in ([(db, ws) for db, ws in turn if ws] for turn in rest) if turn]

        R.measure, B.turns = trouble_while_timing, by_itself
    elif kind in ("ends-at-once", "never-listens"):
        docker_args = B.docker_args
        script = os.path.join(args.work, kind + ".sh")
        with open(script, "w") as f:
            f.write("#!/bin/sh\n" + ("echo 'I have no idea what I am doing here' >&2; exit 7\n" if kind == "ends-at-once" else "exec sleep 600\n"))
        os.chmod(script, 0o755)
        B.docker_args = lambda self, db, *a, **k: docker_args(self, db, *a, **k) + (["-v", f"{script}:/broken:ro", "--entrypoint", "/broken"] if db["name"] == VICTIM else [])
        spec = B.spec.fget

        def without_entrypoint(self):
            found = spec(self)
            for d in found["databases"]:
                if d["name"] == VICTIM:
                    d.pop("entrypoint", None)
            return found

        B.spec = property(without_entrypoint)
    elif kind == "wrong-answer":
        check_one = B.check_one
        B.check_one = lambda self, db, plant=None: check_one(self, db, "wrong-answer" if db["name"] == VICTIM else plant)


def command_for(kind, args, number, healthy=False):
    home = os.path.join(args.work, kind)
    c = ["all", "--preset", "try", "--size", "tiny", "--db", f"{OTHER},{VICTIM}" + (",sqlite" if kind == "told-while-starting" else ""), "--clients", "1,8", "--lock", args.lock, "--work", os.path.join(home, "work"),
         "--data", args.data, "--results", os.path.join(home, "results"), "--port-shift", str(args.port_shift + 100 * number),
         "--work-cores", args.cores, "--quiet-sets", args.quiet_sets, "--server-cores", args.server_cores, "--client-cores", args.client_cores,
         "--quiet-cores", args.quiet_sets.split("/")[0].split(":")[0], "--quiet-client-cores", args.quiet_sets.split("/")[0].split(":")[1], "--program", os.path.join(args.base, "bin", VICTIM)]
    return [sys.executable, os.path.abspath(__file__), "--one", "none" if healthy else kind, "--work", args.work, "--", *c]


def containers(home):
    """Every container that uses this folder. Each one that a run starts does, and not all of their names say whose they are."""
    for _ in range(10):
        ids = subprocess.run(["docker", "ps", "-aq"], capture_output=True, text=True, check=True).stdout.split()
        looked = subprocess.run(["docker", "inspect", "-f", "{{.Name}}{{range .Mounts}}\t{{.Source}}{{end}}", *ids], capture_output=True, text=True) if ids else None
        if looked is None:
            return []
        if looked.returncode == 0:
            found = [line.split("\t") for line in looked.stdout.splitlines()]
            return [name.lstrip("/") for name, *mounts in found if any((m + os.sep).startswith(home + os.sep) for m in mounts)]
        time.sleep(0.2)  # somebody else's was removed in between
    raise RuntimeError(f"Docker couldn't say what's there, so this shows nothing: {looked.stderr[-300:]}")


def programs(home):
    """Whatever still runs with this folder in its command. A `sync` doesn't count: it's told to end, and can't until the disk is done."""
    found = []
    for path in glob.glob("/proc/[0-9]*/cmdline"):
        with contextlib.suppress(OSError):  # it has ended
            words = bench.text_of(path).split("\0")
            if any(w.startswith(home + os.sep) for w in words) and words[0] != "sync":
                found.append(" ".join(words))
    return found


def files_of(home):
    return {os.path.basename(p): (os.stat(p).st_mtime_ns, open(p).read()) for p in bench.matching(os.path.join(home, "results", "tiny"), "time-*.json")}


def look(kind, args, number):
    """Run one kind of trouble from start to finish. Returns what's wrong with how the runner took it."""
    home, bad = os.path.join(args.work, kind), []
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(home)
    subprocess.run(["cp", "-a", "--reflink=auto", args.base, os.path.join(home, "work")], check=True)
    for step in ("check", "safety") if kind != "told-while-starting" else ():  # these have to run again here
        for db in (OTHER, VICTIM):
            path = os.path.join(home, "work", "tiny", "done", f"{step}-{db}")
            if os.path.exists(path):
                os.unlink(path)
    log = open(os.path.join(home, "log.txt"), "w")

    def expect(right, words):
        if not right:
            bad.append(words)

    def all_of_it(healthy):
        return subprocess.Popen(command_for(kind, args, number, healthy), stdout=log, stderr=log)

    results = os.path.join(home, "results")
    step, workload, words = KINDS[kind]

    def nothing_left(when):
        for what, left in (("containers", containers(home)), ("programs", programs(home))):
            expect(not left, f"left these {what} {when}: {[x[:200] for x in left]}")

    for program, wait in EARLY if kind == "told-while-starting" else ():
        when = f"when it was told to stop {wait} s after its first `{program}`"
        seen = os.path.getsize(log.name)
        for path in bench.matching(os.path.join(results, "tiny"), "time-*.json"):
            os.unlink(path)  # so that there's a first turn each time
        p = all_of_it(False)
        while p.poll() is None and "tiny: turn 1 of" not in bench.text_of(log.name)[seen:]:
            time.sleep(0.05)
        while p.poll() is None and not any(f"{program} " in x for x in programs(home)):
            time.sleep(0.01)
        time.sleep(wait)
        expect(p.poll() is None, f"it had ended by itself {when}, so this shows nothing")
        p.send_signal(signal.SIGTERM)
        expect(p.wait() == 1, f"ended with {p.returncode} {when}, and not 1")
        nothing_left(when)
    if kind == "told-while-starting":
        log.close()
        return bad
    p = all_of_it(False)
    if kind in ("cut-off", "told-to-stop"):
        while p.poll() is None and len(files_of(home)) < 4:
            time.sleep(0.1)
        p.send_signal(signal.SIGKILL if kind == "cut-off" else signal.SIGTERM)  # the first has no time to tidy up, as when the power goes
        p.wait()
        if kind == "told-to-stop":
            nothing_left("when it was told to stop")
            expect(not bench.matching(os.path.join(results, "tiny"), "failed-*"), "being told to stop counts as a failure")
        expect(4 <= len(files_of(home)) < 20, f"{len(files_of(home))} results when it was cut off")
        expect(bench.read_json(os.path.join(results, "all.json"))["finished"] is None, "a run that was cut off says it finished")
        expect("This run isn't finished" in open(os.path.join(results, "README.md")).read(), "the page doesn't say that the run was cut off")
    else:
        code = p.wait()
        expect(code == 1, f"ended with {code}, and not 1")
        state = bench.read_json(os.path.join(results, "all.json"))
        expect(state["finished"] and f"tiny, {step}" in state["failed"], f"all.json says {state}")
        name = "-".join(filter(None, ["failed", step, VICTIM, workload])) + ".json"
        path = os.path.join(results, "tiny", name)
        found = bench.read_json(path) if os.path.exists(path) else {}
        expect(found.get("kind") == words, f"{name} says {found.get('kind')}: {found.get('why')}, and not {words}")
        page = open(os.path.join(results, "README.md")).read()
        expect(f"**{words}**" in page, f"the page doesn't say it {words}")
        rows = [r for r in page.splitlines() if r.startswith("| ") and "/" in r and r.split("|")[1].strip() in bench.Bench.spec_workloads]
        expect(len(rows) == len(bench.Bench.spec_workloads), f"the first table has {len(rows)} rows")
        header = next(r for r in page.splitlines() if r.startswith("| | ") and "ms" in r).split("|")
        column = {n: next(i for i, h in enumerate(header) if n in h.lower()) for n in (VICTIM, OTHER)}
        for r in rows:
            w, cells = r.split("|")[1].strip(), r.split("|")
            if step == "check" or w == workload:
                expect(not any(c.isdigit() for c in cells[column[VICTIM]]), f"{w} shows {cells[column[VICTIM]]} for {VICTIM}")
            elif w != "filtered_route":
                expect(any(c.isdigit() for c in cells[column[VICTIM]]), f"{w} has no figure for {VICTIM}")
            expect(any(c.isdigit() for c in cells[column[OTHER]]), f"{w} has no figure for {OTHER}")
    before = files_of(home)
    code = all_of_it(True).wait()
    expect(code == 0, f"the second run ended with {code}")
    after = files_of(home)
    kept = [n for n in before if before[n] == after.get(n)]
    # What was timed stands. Only a result that said it was no use may have been made again.
    lost = [n for n in before if n not in kept and not any("void" in m["notes"] for m in json.loads(before[n][1])["measurements"])]
    expect(not lost, f"the second run timed these again: {lost}")
    expect(len(after) == 27, f"{len(after)} results in the end")  # 14 for Postgres and 13 for Hemolith
    expect(not bench.matching(os.path.join(results, "tiny"), "failed-*"), "the second run left failures behind")
    page = open(os.path.join(results, "README.md")).read()
    expect("went wrong" not in page and "isn't finished" not in page and "| void |" not in page, "the page still says that something went wrong")
    nothing_left("at the end")
    log.close()
    if not bad:
        shutil.rmtree(os.path.join(home, "work"))
    return bad


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base")
    p.add_argument("--data")
    p.add_argument("--work", required=True)
    p.add_argument("--only", default=",".join(KINDS))
    p.add_argument("--at-once", type=int, default=3)
    p.add_argument("--port-shift", type=int, default=4000)
    p.add_argument("--cores", default="0-23")
    p.add_argument("--quiet-sets", default="0-3:4-7/8-11:12-15/16-19:20-23")
    p.add_argument("--server-cores", default="24-27")
    p.add_argument("--client-cores", default="28-31")
    p.add_argument("--lock", default="/mnt/data/databases/.timing.lock", help="nothing here is a real timing, but it uses the timing cores, so it waits its turn")
    p.add_argument("--one", help=argparse.SUPPRESS)  # how it starts itself again, with one kind of trouble
    p.add_argument("rest", nargs="*")
    a = p.parse_args()
    if a.one:
        if a.one != "none" and any(KINDS[a.one]):
            make(a.one, a)
        sys.argv = ["bench.py", *a.rest]
        try:
            bench.main()
        except bench.Stopped:
            sys.exit(1)
        return
    a.work = os.path.realpath(a.work)  # what's left behind is found by this path
    bench.Bench.spec_workloads = json.loads(bench.capture([os.path.join(a.base, "bin", "driver"), "spec"]))["workloads"]
    os.makedirs(a.work, exist_ok=True)
    room, failed, kinds, judged = threading.Semaphore(a.at_once), [], a.only.split(","), []

    def one(kind, number):
        with room:
            began = time.time()
            try:
                bad = look(kind, a, number)
            except (Exception, SystemExit) as e:  # that one would only end this thread, and nobody would hear of it
                bad = [f"{type(e).__name__}: {e}"]
            print(f"{'right' if not bad else 'WRONG'}: {kind}, in {time.time() - began:.0f} s" + "".join(f"\n    {b}" for b in bad), flush=True)
            failed.extend(bad)
            judged.append(kind)

    threads = [threading.Thread(target=one, args=(k, list(KINDS).index(k))) for k in kinds]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if missing := [k for k in kinds if k not in judged]:
        print(f"NOTHING IS KNOWN about {', '.join(missing)}")
    sys.exit(1 if failed or missing else 0)


if __name__ == "__main__":
    main()
