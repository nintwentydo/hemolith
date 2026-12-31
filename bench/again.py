#!/usr/bin/env python3
"""Times one commit of Hemolith on the small data, and prints the figures beside those of an earlier run of all four databases.

    python3 bench/again.py COMMIT --before RESULTS --before-work WORK --data DATA --work FOLDER

RESULTS, WORK and DATA belong to a run of `bench.py` that has finished the small data. They're only read. COMMIT is built, loads the data itself, has
every answer checked and its flushes counted, and is timed. Postgres is timed on a few things in between, from the data it loaded then, to see whether
the machine is as fast as it was. Everything new goes in FOLDER/COMMIT. If it's stopped, the same command goes on from there.

`--prepare` does all of it except the timing, and doesn't need a quiet machine. Any other option goes to `bench.py`, such as the cores and the lock.
"""

import argparse
import atexit
import contextlib
import fcntl
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bench  # noqa: E402
from bench import say  # noqa: E402

SIZE, NEW, CONTROL = "small", "hemolith", "postgres"
# Shorter than `final`, so that it all fits in 45 minutes. A write's repeats are as long as they were there, because a server that saves its changes now
# and then can look quick in a short one.
LENGTHS = {
    "reads": {"repeats": 3, "seconds": 5.0, "warm": 1.0, "settle": 240.0},
    "writes": {"repeats": 3, "seconds": 10.0, "warm": 5.0, "settle": 240.0},
    "rehearsal": {"repeats": 1, "seconds": 0.5, "warm": 0.2, "settle": 5.0},
}
# Each line starts new servers. A write gets one to itself, because it changes what the reads ask about. Postgres is at the start, in the middle and at the end.
TURNS = [
    ("reads", {NEW: ["order_by_id", "customer_by_email", "customer_orders", "products_by_category"], CONTROL: ["order_by_id"]}),
    ("writes", {NEW: ["insert_order"]}),
    ("writes", {NEW: ["place_order"]}),
    ("writes", {NEW: ["update_order"], CONTROL: ["insert_order"]}),
    ("writes", {NEW: ["delete_order"]}),
    ("writes", {NEW: ["mixed"]}),
    ("reads", {NEW: ["friends_of_friends", "reachable_3", "shortest_route", "filtered_route", "friend_feed"], CONTROL: ["friends_of_friends"]}),
]
# Two equal runs were up to this far apart, so less than that means nothing. The results folder says how that was measured.
MEANS_NOTHING = {"reads": 0.20, "writes": 0.50}


def kind_of(workload):
    return next(kind for kind, turn in TURNS if workload in turn[NEW])


def plan(benches):
    """What's left to time: a list of (bench, turn). There's one bench for each length."""
    out = []
    for kind, wanted in TURNS:
        b = benches[kind]
        turn = [(db, [w for w in wanted[db["name"]] if w in b.workloads(db=db) and not b.timed(db, w)]) for db in b.databases() if db["name"] in wanted]
        turn = [(db, ws) for db, ws in turn if ws]
        if turn:
            out.append((b, turn))
    return out


def seconds_for(b, turn):
    """About how long a turn takes. Copying, starting, warming up and checking the writes took this long in a quiet night."""
    around = 60 + max(sum(100 if w in b.spec["writes"] else 25 for w in ws) for _, ws in turn)
    return min(around, 60) + 5 * len(turn) if b.args.preset == "rehearsal" else around + sum(len(ws) for _, ws in turn) * b.workload_seconds()


def prepare(a, args, commit):
    """Everything before the timing."""
    home = os.path.dirname(args.work)
    if not os.path.exists(args.program):
        tree = os.path.join(home, "tree")
        shutil.rmtree(tree, ignore_errors=True)
        os.makedirs(tree)
        with subprocess.Popen(["git", "-C", os.path.dirname(bench.HERE), "archive", commit], stdout=subprocess.PIPE) as files:
            bench.run(["tar", "-x", "-C", tree], stdin=files.stdout)
        if files.returncode:
            raise SystemExit(f"git couldn't get the files of {commit}")
        say(f"building Hemolith's server from commit {commit[:12]}")
        bench.run(["taskset", "-c", args.work_cores, "blood", "--db", os.path.join(home, "blood"), "build", "hemolith.program.main", "--release",
                   "-o", args.program + ".part"], cwd=tree)
        os.replace(args.program + ".part", args.program)
    b = with_args(args)
    if not os.path.exists(b.done("load", CONTROL)):
        old = os.path.join(a.before_work, SIZE)
        target = b.base({"name": CONTROL})
        b.remove(target)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        bench.run(["cp", "-a", "--reflink=auto", os.path.join(old, CONTROL, "loaded"), target])
        for name in ("gen", "answers", f"check-{CONTROL}", f"load-{CONTROL}"):  # the load goes last, because it says that all of this is here
            shutil.copy(os.path.join(old, "done", name), bench.ensure(os.path.dirname(b.done(name))))
    bench.do(args, "build", SIZE)
    for step in ("gen", "answers"):  # they'd write in the other run's folder
        if (why := b.changed(step)) != []:
            raise SystemExit(f"NOT STARTED: the earlier run's {step} step can't be used" + (f", because this changed: {', '.join(why)}" if why else ""))
    for step, dbs in (("load", f"{CONTROL},{NEW}"), ("check", f"{CONTROL},{NEW}"), ("safety", NEW)):
        bench.do(argparse.Namespace(**vars(args) | {"db": dbs}), step, SIZE)


def with_args(args, **changes):
    return bench.Bench(argparse.Namespace(**vars(args) | {"size": SIZE} | changes))


def measure(benches, until):
    """Time what's left. Returns the workloads there was no time for."""
    skipped = []
    for b, turn in plan(benches):
        words = "; ".join(f"{db['name']}: {', '.join(ws)}" for db, ws in turn)
        if time.time() + seconds_for(b, turn) > until:
            say(f"NO TIME LEFT for {words}")
            skipped += [(db["name"], w) for db, ws in turn for w in ws]
            continue
        say(f"timing {words}")
        for db, ws in turn:
            for w in ws:
                b.forget_failure("time", db, w)
        for r in b.time_turn(turn, keep_going=True):
            for w in r.workloads if r.trouble else ():
                b.failed("time", r.db, r.trouble, w)
    return skipped


# ---------------------------------------------------------------- the page


def index(files):
    """Each measurement by database, workload and number of clients. One that nobody may use is only the word void."""
    return {(f["database"], f["workload"], m["clients"]): "void" if "void" in m["notes"] else m for f in files if not f.get("options") for m in f["measurements"]}


def speed(m):
    return statistics.median(r["per_second"] for r in m["repeats"])


def cell(m):
    return "–" if m is None else m if m == "void" else bench.rate(speed(m)) + ("~" if bench.shaky(m) else "")


def change(old, new, kind):
    """How much faster or slower, and a word for it if that's more than chance."""
    if not isinstance(old, dict) or not isinstance(new, dict) or not speed(old) or not speed(new):
        return "–", ""
    x, y = speed(old), speed(new)
    word = "" if max(x, y) / min(x, y) - 1 <= MEANS_NOTHING[kind] else "faster" if y > x else "SLOWER"
    return f"{100 * (y / x - 1):+.0f}%", word


def stops_of(m):
    """What the clients waited for: the slowest request, and the stretches of a second or more in which nobody got an answer."""
    if not isinstance(m, dict):
        return "–", "–"
    long, measured = [s["seconds"] for s in m.get("stops") or []], sum(r["seconds"] for r in m["repeats"])
    return f"{m['slowest_us'] / 1e6:.2f} s", f"{sum(long):.1f} s in {len(long)}, of {measured:.0f} s" if long else f"none in {measured:.0f} s"


def table(header, rows):
    """A Markdown table that also reads well in a terminal."""
    widths = [max(3, *(len(str(r[i])) for r in [header, *rows])) for i in range(len(header))]
    line = lambda r: "| " + " | ".join(str(x).ljust(w) if i == 0 else str(x).rjust(w) for i, (x, w) in enumerate(zip(r, widths))) + " |"
    return [line(header), "| " + " | ".join("-" * w if i == 0 else "-" * (w - 1) + ":" for i, w in enumerate(widths)) + " |", *map(line, rows)]


def page(spec, before, after, loads, failures, skipped, rehearsal=False):
    """`before` and `after` are the results of two runs. Returns the text, and whether nothing is missing or void."""
    old, new = index(before), index(after)
    counts = sorted({k[2] for k in old})
    asked = [w for w in spec["workloads"] if any(k[1] == w for k in old if k[0] == NEW)]
    rows, moved, waits, faster, slower = [], [], [], 0, 0
    for w in asked:
        for n in counts:
            o, m = old.get((NEW, w, n)), new.get((NEW, w, n))
            if o is None and m is None:
                continue
            by, word = change(o, m, kind_of(w))
            faster, slower = faster + (word == "faster"), slower + (word == "SLOWER")
            co, cm = old.get((CONTROL, w, n)), new.get((CONTROL, w, n))
            rows.append([f"{w}, {n}", cell(o), cell(m), by, word, cell(co), cell(cm) if cm else "", *(cell(old.get((d, w, n))) for d in ("neo4j", "sqlite"))])
            if cm:
                cby, cword = change(co, cm, kind_of(w))
                moved.append((f"{w} with {n} client{'s' if n > 1 else ''} {cby}", cword))
            if w in spec["writes"]:
                waits.append([f"{w}, {n}", *stops_of(o), *stops_of(m)])
    made = lambda files: " and ".join(sorted({bench.program_words(f.get("program")) for f in files if f["database"] == NEW})) or "nothing"
    out = ["# Hemolith timed again", ""]
    if rehearsal:
        out += ["**This is a rehearsal: only a trial, to see that everything works. Don't use its figures.**", ""]
    out += [f"- **Before:** {made(before)}", f"- **Now:** {made(after)}", ""]
    missing = [w for w in asked if not any(k[:2] == (NEW, w) for k in new)]
    void = bench.void_results(after)
    bad = [f"{x['label']}, {', '.join(filter(None, [x['step'], x['workload']]))}: it {x['kind']}. {bench.one_line(x['why'])}" for x in failures]
    bad += [f"void: {line}" for line in void] + [f"there was no time for {db}: {w}" for db, w in skipped]
    if bad:
        out += ["**What went wrong or is missing:**", "", *(f"- {x}" for x in bad), ""]
    if any(word for _, word in moved):
        out += ["**Careful: the machine wasn't as it was.** Postgres hasn't changed, and it was " + ", ".join(f"{t} ({w.lower()})" for t, w in moved if w)
                + ". So Hemolith's changes of about that size may be the machine's.", ""]
    out += [f"Of {sum(r[3] != '–' for r in rows)} speeds, {faster} are faster and {slower} are slower by more than chance. Requests a second, with 1, 8 or 32 clients:", ""]
    out += table(["", "Hemolith before", "now", "change", "", "Postgres before", "now", "Neo4j before", "SQLite before"], rows)
    out += ["", f"A change has a word beside it only if it's more than two equal runs were apart: {100 * MEANS_NOTHING['reads']:.0f}% for reads and {100 * MEANS_NOTHING['writes']:.0f}% for "
            "writes. `~` means that the figure itself is unsteady. Only the columns called \"now\" were timed now.", ""]
    if moved:
        out += [f"Postgres now, beside before: {', '.join(t for t, _ in moved)}.", ""]
    out += ["**The longest waits of Hemolith's writes.** A stop is a second or more in which no client got an answer. The runs weren't equally long, and a longer one "
            "has more chances for a slow request.", ""]
    out += table(["", "slowest before", "stops before", "slowest now", "stops now"], waits)
    if all(loads):
        out += ["", "**Loading.** Other programs may have been busy during either load, so this is only a rough guide.", ""]
        out += table(["", "before", "now"], [["seconds to load", *(x["seconds"] for x in loads)], ["MB on disk", *(round(x["bytes"] / 1e6) for x in loads)],
                                             ["stops of a second or more", *(len(x.get("stops") or []) for x in loads)],
                                             ["seconds to start again", *(x.get("start_seconds", "–") for x in loads)]])
    hemolith = next(d for d in spec["databases"] if d["name"] == NEW)
    out += ["", "**What to know about Hemolith's figures:**", "", *(f"- `{w}` is left out, because {why}." for w, why in (hemolith.get("cannot") or {}).items()),
            *(f"- {note}" for note in hemolith.get("notes") or [])]
    notes = {}
    for (db, w, n), m in new.items():
        if isinstance(m, dict) and m["notes"]:
            notes.setdefault(m["notes"], []).append(f"{db} {w} {n}")
    if notes:
        out += ["", "**Notes on the new figures:**", "", *(f"- {', '.join(where)}: {note}" for note, where in notes.items())]
    return "\n".join(out) + "\n", not bad and not missing


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("commit")
    p.add_argument("--before", required=True, help="the results folder of the earlier run")
    p.add_argument("--before-work", required=True, help="its --work folder, with the data that Postgres loaded")
    p.add_argument("--data", required=True, help="its --data folder")
    p.add_argument("--work", required=True, help="a folder for this. It must be on the same disk")
    p.add_argument("--minutes", type=float, default=44, help="don't start on anything that would end later than this")
    p.add_argument("--prepare", action="store_true", help="everything except the timing")
    p.add_argument("--rehearse", action="store_true", help="very short timings, only to see that it all works")
    a, rest = p.parse_known_args()
    began = time.time()
    signal.signal(signal.SIGTERM, bench.told_to_stop)
    commit = bench.capture(["git", "-C", os.path.dirname(bench.HERE), "rev-parse", "--verify", a.commit + "^{commit}"]).strip()
    home = os.path.join(os.path.abspath(a.work), commit[:12] + ("-rehearsal" if a.rehearse else ""))
    before, _, _ = bench.results_in(os.path.join(a.before, SIZE))
    then = next((f for f in before if f["database"] == NEW), None)
    if not then:
        raise SystemExit(f"NOT STARTED: there are no results for Hemolith on the {SIZE} data in {a.before}")
    args = bench.options().parse_args(["time", "--server-cores", then["server_cores"], "--client-cores", then["client_cores"], *rest])
    vars(args).update(size=SIZE, db=f"{NEW},{CONTROL}", data=a.data, work=bench.ensure(os.path.join(home, "run")), results=os.path.join(home, "results"),
                      program=os.path.join(home, "hemolith"), program_commit=commit)
    os.environ["PORT_SHIFT"] = str(args.port_shift)  # for the driver
    atexit.register(bench.clean_up)
    claimed = bench.claim(args.work, True)  # noqa: F841, it's let go when this ends
    with contextlib.suppress(FileNotFoundError):
        theirs = open(os.path.join(a.before_work, "in-use"))  # noqa: SIM115, the same
        try:
            fcntl.flock(theirs, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"NOT STARTED: a run is using {a.before_work}") from None
    prepare(a, args, commit)
    say(f"ready to time after {(time.time() - began) / 60:.0f} minutes")
    if a.prepare:
        return
    bench.PRESETS.update(LENGTHS)
    benches = {kind: with_args(args, preset="rehearsal" if a.rehearse else kind) for kind in ("reads", "writes")}
    b = benches["reads"]
    if then["data"] != b.data_id():
        raise SystemExit("NOT STARTED: the earlier results are for other data")
    if then.get("client") != bench.client_id():
        say("Careful: the client has changed since the earlier results, so a change may be the client's")
    total = sum(seconds_for(*x) for x in plan(benches))
    say(f"about {total / 60:.0f} minutes of timing" + ("" if args.no_lock else ", if nobody else holds the timing lock"))
    skipped = measure(benches, began + a.minutes * 60)
    after, failures, _ = bench.results_in(b.raw)
    loads = [bench.read_json(p) if os.path.exists(p) else None for p in (os.path.join(folder, SIZE, f"load-{NEW}.json") for folder in (a.before, args.results))]
    text, good = page(b.spec, before, after, loads, failures, skipped, a.rehearse)
    path = os.path.join(home, "page.md")
    with open(path, "w") as f:
        f.write(text)
    print("\n" + text)
    say(f"done after {(time.time() - began) / 60:.0f} minutes. This page is in {path}, and the raw results are in {args.results}")
    if not good:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except bench.Stopped as e:
        say(f"STOPPED: {e}. Start the same command again to go on from here")
        sys.exit(1)
