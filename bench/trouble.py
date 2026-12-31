#!/usr/bin/env python3
"""Makes mistakes and failures on purpose, to prove that bench.py notices each one and shows no figure for it.

    python3 bench/trouble.py COMMIT --out FOLDER

It uses the tiny data, and nothing in it is a measurement. First everything has to go well. Then the client answers wrongly or loses writes, servers die, hang or
never start, and whole runs are told to stop at bad moments. With --db for one database at a time, several can go side by side, each with a --port-shift.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench  # noqa: E402

WRONG, LOST = "gave a wrong answer", "counts are off by"
# A mistake in the client, then how it has to be noticed: the step, its workload, and words that have to be in what we say.
MISTAKES = {
    "wrong-answer": [("check", None, [WRONG, "WRONG "]), ("time", "order_by_id", ["wrong answers"])],
    "wrong-tie": [("check", None, [WRONG, "WRONG customer_orders", "WRONG friend_feed"])],
    "date-left-out": [("check", None, [WRONG, "WRONG filtered_route"])],
    "day-too-early": [("check", None, [WRONG, "WRONG filtered_route"])],
    "oversell": [("time", "place_order", ["wrong answers"])],
    "lost-write": [("time", "insert_order", [LOST, "'orders'"])],
    "half-order": [("time", "place_order", [LOST, "'order_lines'"])],
    "wrong-product": [("time", "place_order", [LOST, "'line_products'"])],
    "swapped-lines": [("time", "place_order", ["some new order line"])],  # after these two, every count and sum is right
    "wrong-stock": [("time", "place_order", ["products have the wrong stock"])],
    "no-row": [("check", None, [WRONG, "WRONG reachable_3"]), ("time", "reachable_3", ["wrong answers", "while it warmed up"])],
    "lost-update": [("time", "update_order", [LOST, "'orders on hold'"])],
    "slow-start": [("time", "order_by_id", ["still speeding up"])],
    "busy-client": [("time", "order_by_id", ["the client's cores were full"])],
}
ONLY_A_NOTE = ["slow-start", "busy-client"]  # after these there's still a figure, with a warning. After the others, nobody may use one
# What happens to a server, when, and what we have to call it.
SERVERS = {
    "dies-in-check": ("ask", "KILL", "stopped by itself"), "hangs-in-check": ("ask", "STOP", "stopped answering"),
    "dies-in-timing": ("GO", "KILL", "stopped by itself"), "hangs-in-timing": ("GO", "STOP", "stopped answering"),
}
STARTS = {"ends-at-once": "echo 'I have no idea what I am doing here' >&2; exit 7", "never-listens": "exec sleep 600"}
# When to stop a whole run: this many seconds after it started a program like this.
MOMENTS = [  # the first `docker run` builds the client, and `serve` starts a server
    ("docker run", 0), ("docker run", 0.3), ("oracle.py", 0), ("serve /data/server", 0), ("serve /data/server", 0.3), ("cp -a", 0), ("driver wait", 0), ("strace", 0), ("driver time", 0), ("driver time", 1), ("driver time", 7),
]


class Bench(bench.Bench):
    """A run whose servers can be hit while they're busy."""
    strike, swap = None, 0

    def docker(self, *a, **k):
        command = super().docker(*a, **k)
        at = command.index("--memory-swap") + 1
        command[at] = str(int(command[at]) + self.swap)
        return command

    @contextlib.contextmanager
    def server(self, *a, **k):
        with super().server(*a, **k) as s:
            self.busy = s
            if s and self.strike and self.strike[0] == "GO":  # it's moved to the timing cores just before it's timed
                s.move = lambda cores, move=s.move: (move(cores), cores == self.args.server_cores and self.hit(0.4))
            yield s

    def client(self, db, command, *a, **k):
        if self.strike and self.strike[0] == command:
            self.hit(0.3)
        return super().client(db, command, *a, **k)

    def hit(self, seconds):
        """Kill or freeze the server a little later. `docker pause` won't do, because Docker wakes a paused container when it's told to stop."""
        def go():
            print("TROUBLE:", how, self.busy.name, flush=True)
            for pid in bench.text_of(os.path.join(self.busy.group(), "cgroup.procs")).split():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid), how)

        how = getattr(signal, "SIG" + self.strike[1])
        t = threading.Timer(seconds, go)
        t.daemon = True
        t.start()


class Kinds:
    """Every kind of trouble for one database, on a server of its own."""

    def __init__(self, b, db):
        self.b, self.db, self.bad = b, db, []

    def judge(self, name, step, words, *args, only_a_note=False, **how):
        """Do this step, and see whether we say all these words about it, and whether there's a figure only if there should be. With no words, nothing may be wrong at all."""
        b, began, had = self.b, time.time(), len(self.b.run["results"])
        b.run["failed"], b.may_time = [], {self.db["name"]: []}
        try:
            step(self.db, *args, **how)
        except Exception as e:
            b.failed(step, self.db, e, *(args if step == b.time else ()))
        found = b.run["results"][had:]
        bad = "; ".join([f"it {x['kind']}. {x['why']}" for x in b.run["failed"]] + [why for m in found for why in m["void"]])
        notes = "; ".join(note for m in found for note in m["notes"])
        usable = [m for m in found if not m["void"]] or b.may_time[self.db["name"]]
        if words and not only_a_note:
            right = all(w in bad for w in words) and not usable
        else:
            right = all(w in notes for w in words) and not bad and (usable or step not in (b.time, b.check))
        said = "; ".join(filter(None, [bad, notes if words else "", "but there are figures" if bad and usable else ""]))
        print(f"{'right' if right else 'WRONG'}: {self.db['name']}, {name}, {step.__name__} {' '.join(map(str, args))} in {time.time() - began:.0f} s: {said[:300] or 'nothing was wrong'}", flush=True)
        if not right:
            self.bad.append(name)

    def everything(self):
        b, db, cannot = self.b, self.db, self.db.get("cannot") or {}
        for step in (b.load, b.check, b.count_flushes):
            self.judge("nothing", step, [])
        self.judge("nothing", b.time, [], ["order_by_id"])
        self.judge("nothing", b.time, [], ["place_order"])
        for name, places in MISTAKES.items():
            for step, workload, words in places:
                if any(w.removeprefix("WRONG ") in cannot for w in words) or name in ("busy-client", "no-row") and db.get("embedded"):
                    print(f"not tried: {db['name']}, {name}, because it can't be asked that, or it all happens in the client")
                    continue
                self.judge(name, getattr(b, step), words, *([[workload]] if workload else []), plant=name, only_a_note=name in ONLY_A_NOTE, **({"settle": 90} if name == "slow-start" else {}))
        with neighbours(b.args.server_cores):
            self.judge("a busy neighbour", b.time, ["other programs took"], ["order_by_id"], only_a_note=True)
        b.swap = 1 << 30
        self.judge("a container that may swap", b.time, ["had another memory cap"], ["order_by_id"])
        b.swap = 0
        if off := db.get("unsafe_args"):
            self.judge("saving turned off", b.count_flushes, ["didn't flush every commit"], off)
        if db.get("embedded"):
            return
        bench.START_SECONDS, bench.QUIET_SECONDS = 8, 12  # or waiting for the ones that hang would take all day
        for name, (when, how, words) in SERVERS.items():
            b.strike = when, how
            self.judge(name, *((b.check, [words]) if when == "ask" else (b.time, [words], ["customer_orders"])))
        b.strike = None
        whole, self.db = db, db | {"entrypoint": "sh"}
        for name, script in STARTS.items():
            self.db["args"] = ["-c", script]
            self.judge(name, b.check, ["never started"])
        self.db = whole


@contextlib.contextmanager
def neighbours(cores):
    """Two programs that do nothing but use these cores."""
    busy = [bench.begin(["taskset", "-c", cores, "sh", "-c", "while :; do :; done"]) for _ in range(2)]
    try:
        yield
    finally:
        for p in busy:
            bench.end(p)


def programs(home):
    """Whatever still runs with this folder in its command. A `sync` doesn't count: it's told to end, and can't until the disk is done."""
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError):  # it has ended
            words = bench.text_of(f"/proc/{pid}/cmdline").split("\0")
            if any(home + os.sep in w for w in words) and words[0] != "sync":
                found.append(" ".join(words))
    return found


def containers_with(home):
    """Every container that uses this folder, also one without our label."""
    for _ in range(10):
        ids = subprocess.run(["docker", "ps", "-aq"], capture_output=True, text=True, check=True).stdout.split()
        looked = subprocess.run(["docker", "inspect", *ids], capture_output=True, text=True)
        if not ids or looked.returncode == 0:
            return [c["Name"] for c in json.loads(looked.stdout if ids else "[]") if home + os.sep in json.dumps(c)]
        time.sleep(0.2)  # somebody else's was removed in between
    raise RuntimeError(f"Docker couldn't say what's there, so this shows nothing: {looked.stderr[-300:]}")


def stopped(program, wait, args, server, number):
    """Tell a whole run to stop at this moment. Returns what's wrong with how it took that."""
    home, bad = os.path.join(args.out, f"stopped-{number}"), []
    command = [sys.executable, os.path.join(bench.HERE, "bench.py"), server, "--out", home, "--size", "tiny", "--preset", "try", "--port-shift", str(args.port_shift + 100 * (number + 1)),
               *(x for k in ("db", "server_cores", "client_cores", "work_cores", "quiet_cores", "quiet_client_cores", "lock", "cache") for x in ("--" + k.replace("_", "-"), getattr(args, k)))]
    with open(home + ".log", "w") as log:
        p = subprocess.Popen(command, stdout=log, stderr=log)
        while p.poll() is None and not any(program in x for x in programs(home)):
            time.sleep(0.01)
        time.sleep(wait)
        bad += ["it had ended by itself, so this shows nothing"] if p.poll() is not None else []
        p.send_signal(signal.SIGTERM)
        time.sleep(0.1)
        p.send_signal(signal.SIGTERM)  # `timeout` and systemd can both pass it on
        bad += [f"it ended with {p.returncode}, and not 1"] if p.wait() != 1 else []
    for what, left in (("containers", containers_with(home)), ("programs", programs(home)), ("files", [n for n in (os.listdir(home) if os.path.exists(home) else []) if n not in ("page.md", "results.json")])):
        bad += [f"it left these {what}: {[x[:200] for x in left]}"] if left else []
    page = os.path.join(home, "page.md")
    if os.path.exists(page) and "This run isn't finished" not in bench.text_of(page):
        bad.append("its page doesn't say that it isn't finished")
    print(f"{'right' if not bad else 'WRONG'}: told to stop {wait} s after its first `{program}`" + "".join(f"\n    {b}" for b in bad), flush=True)
    return bad


def main():
    p = bench.options()
    p.description = __doc__
    p.set_defaults(size="tiny", preset="planted", clients=[8], lock="")
    p.add_argument("--only", choices=["kinds", "stops"], help="kinds for one thing at a time, and stops for whole runs that are told to stop")
    args = p.parse_args()
    stops = args.only != "kinds" and bench.OURS in args.db.split(",")  # the moments to stop it at are Hemolith's
    if args.only == "stops" and not stops:
        p.error("whole runs are only stopped with Hemolith")
    args.out = os.path.realpath(args.out)
    # One order in 100 asks for too much, so a very short run may not have any. A result from this can't be taken for a measurement
    bench.PRESETS["planted"] = {"reads": (3, 1.0, 0.2), "writes": (3, 3.0, 0.2), "settle": 6}
    os.environ["PORT_SHIFT"] = str(args.port_shift)
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, bench.told_to_stop)
    os.mkdir(args.out)
    bad = []
    try:
        b = Bench(args)
        b.build()
        if args.only != "stops":
            b.make_data()
            for db in b.databases:
                k = Kinds(b, db)
                k.everything()
                bad += k.bad
        if stops:
            found, room = [], threading.Semaphore(4)

            def one(number, moment):
                with room:
                    found.append(stopped(*moment, args, b.program, number))

            threads = [threading.Thread(target=one, args=x) for x in enumerate(MOMENTS)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            bad += ["a stop"] * (sum(map(bool, found)) + len(MOMENTS) - len(found))  # one that broke down hasn't shown anything
    finally:
        bench.TOLD.append("done")
        bad += [] if bench.leave_nothing() else ["clearing up"]
        for folder in bench.MINE:
            bench.delete(folder)
    print(f"WRONG: {', '.join(bad)}" if bad else "Everything was noticed")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
