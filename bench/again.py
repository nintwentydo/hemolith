#!/usr/bin/env python3
"""Times one commit of Hemolith on the small data, and prints the figures beside those of an earlier run of all four databases.

    python3 bench/again.py COMMIT --before RESULTS --before-work WORK --data DATA --work FOLDER

RESULTS, WORK and DATA belong to a run of `bench.py` that has finished the small data. They're only read. COMMIT is built, loads the data itself, has
every answer checked and its flushes counted, and is timed. Postgres is timed on a few things in between, from the data it loaded then, to see whether
the machine is as fast as it was. Everything new goes in FOLDER/COMMIT. If it's stopped, the same command goes on from there.

It ends with 0 only if every figure that it was asked for is there on both sides, was made the same way and can be used. The page lists what isn't.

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
# If any of these isn't the same before and now, two speeds can't be compared.
SAME = ["data", "answers", "image", "options", "limit", "server_cores", "client_cores"]
# And two databases' speeds can't stand beside each other if any of these wasn't the same for both.
SAME_FOR_ALL = ["data", "answers", "limit", "server_cores", "client_cores"]
WORDS = {"answers": "questions", "limit": "time limit for a request", "server_cores": "server cores", "client_cores": "client cores", "loading": "way of loading",
         "loading_options": "options for loading"}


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
        for name in ("gen", "answers", f"check-{CONTROL}", f"safety-{CONTROL}", f"load-{CONTROL}"):  # the load goes last, because it says that all of this is here
            if os.path.exists(os.path.join(old, "done", name)):  # what the other run never did is done here
                shutil.copy(os.path.join(old, "done", name), bench.ensure(os.path.dirname(b.done(name))))
    bench.do(args, "build", SIZE)
    for step in ("gen", "answers"):  # they'd write in the other run's folder
        if (why := b.changed(step)) != []:
            raise SystemExit(f"NOT STARTED: the earlier run's {step} step can't be used" + (f", because this changed: {', '.join(why)}" if why else ""))
    for step in ("load", "check", "safety"):
        bench.do(argparse.Namespace(**vars(args) | {"db": f"{CONTROL},{NEW}"}), step, SIZE)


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
        for r in b.time_turn(turn, keep_going=True):
            for w in r.workloads:
                b.failed("time", r.db, r.trouble, w) if r.trouble else b.forget_failure("time", r.db, w)
    return skipped


def made_now(benches, files, skipped):
    """Without what an earlier start of this command left here with other options, and without what there was no time for now."""
    dbs = {db["name"]: db for db in benches["reads"].databases()}
    return [f for f in files if f["database"] in dbs and (f["database"], f["workload"]) not in skipped
            and benches[kind_of(f["workload"])].stands(dbs[f["database"]], f["workload"])]


# ---------------------------------------------------------------- the page


def index(files):
    """Each measurement by database, workload and number of clients, with how it was made. One that nobody may use is only the word void."""
    return {(f["database"], f["workload"], m["clients"]): "void" if "void" in m["notes"] else m | {"made": f.get("depends_on") or {}, "client": f.get("client"), "embedded": f.get("embedded")}
            for f in files if not f.get("options") for m in f["measurements"]}


def unlike(old, new, more=()):
    """What wasn't the same for two measurements, in words."""
    return [WORDS.get(k, k) for k in [*SAME, *more] if (old["made"].get(k) or None) != (new["made"].get(k) or None)]


def apart_from(m, hemolith):
    """Why another database's figure can't stand beside Hemolith's, in words. An embedded database's client has no cores of its own."""
    if not isinstance(m, dict) or not isinstance(hemolith, dict):
        return []
    return [WORDS.get(k, k) for k in SAME_FOR_ALL if not (k == "client_cores" and m["embedded"]) and (m["made"].get(k) or None) != (hemolith["made"].get(k) or None)]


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
    long, measured = [s["seconds"] for s in bench.stops_in(m)], sum(r["seconds"] for r in m["repeats"])
    return f"{m['slowest_us'] / 1e6:.2f} s", (f"{sum(long):.1f} s in {len(long)}, of {measured:.0f} s" if long else
                                              f"{'none' if 'stops' in m else 'none noted'} in {measured:.0f} s")  # an older client didn't say whether it looked


def table(header, rows):
    """A Markdown table that also reads well in a terminal."""
    widths = [max(3, *(len(str(r[i])) for r in [header, *rows])) for i in range(len(header))]
    line = lambda r: "| " + " | ".join(str(x).ljust(w) if i == 0 else str(x).rjust(w) for i, (x, w) in enumerate(zip(r, widths))) + " |"
    return [line(header), "| " + " | ".join("-" * w if i == 0 else "-" * (w - 1) + ":" for i, w in enumerate(widths)) + " |", *map(line, rows)]


def clients(counts):
    """Such as "1, 8 or 32 clients"."""
    *most, last = map(str, counts)
    return (f"{', '.join(most)} or " if most else "") + last + (" client" if counts == [1] else " clients")


def lengths(files):
    """How long each figure was measured for."""
    found = {(p["repeats"], p["seconds"]) for f in files if f["database"] == NEW and (p := (f.get("depends_on") or {}).get("preset"))}
    return " or ".join(f"{n} × {s:g} s" for n, s in sorted(found)) or "nobody kept a note of how long"


def loading(load):
    """One load, as a column of the table."""
    if not load:
        return ["–"] * 5
    goes, stops = load.get("goes", 1), load.get("stops")
    built = [x for x in load.get("programs") or [load.get("program")] if x]
    return [" and then ".join(map(bench.program_words, built)) or "nobody kept a note", load["seconds"], round(load["bytes"] / 1e6),
            "nobody counted" if stops is None else f"{len(stops)}" + (f" in the last of {goes} goes" if goes > 1 else ""), load.get("start_seconds", "–")]


def page(spec, counts, then, now, skipped, rehearsal=False):
    """`then` and `now` are what two runs found: their results, their failures and Hemolith's load. Returns the text, and whether every figure that was
    asked for is there on both sides and can be compared. What was asked for is the workloads of `spec` and these numbers of clients."""
    (before, old_failures, old_load), (after, failures, load) = then, now
    before, after = ([f | {"measurements": [m for m in f["measurements"] if m["clients"] in counts]} for f in files] for files in (before, after))
    old, new = index(before), index(after)
    cannot = {d["name"]: d.get("cannot") or {} for d in spec["databases"]}
    asked = {db: [w for w in spec["workloads"] if w not in cannot[db] and any(w in turn.get(db, []) for _, turn in TURNS)] for db in (NEW, CONTROL)}
    bad = []
    for when, files, found, wrong in (("before", before, old, old_failures), ("now", after, new, failures)):
        mine = [x for x in wrong if x["database"] is None or x["workload"] in (None, *asked.get(x["database"], [])) and x["database"] in asked]
        bad += [f"{when}: {', '.join(filter(None, [x['label'], x['step'], x['workload']]))}: it {x['kind']}. {bench.one_line(x['why'])}" for x in mine]
        bad += [f"{when}, void: {x}" for x in bench.void_results([f for f in files if f["workload"] in asked.get(f["database"], []) and not f.get("options")])]
        for db, ws in asked.items():
            for w in ws:
                if gone := [n for n in counts if (db, w, n) not in found]:
                    bad.append(f"{when}: " + (f"there was no time for {db}: {w}" if when == "now" and (db, w) in skipped else
                                              f"there's no figure for {db}: {w} with {clients(gone)}"))
    rows, moved, waits, faster, slower, apart, left_out = [], [], [], 0, 0, {}, {}

    def beside(db, w, n, m, ours):
        """The cell for another database, if the two may be compared."""
        if why := apart_from(m, ours):
            left_out.setdefault((db, " and ".join(why)), []).append(f"{w} with {n}")
            return "–"
        return cell(m)

    for w in asked[NEW]:
        for n in counts:
            pairs = {}
            for db in (NEW, CONTROL):
                o, m = pairs[db] = old.get((db, w, n)), new.get((db, w, n))
                if isinstance(o, dict) and isinstance(m, dict) and (why := unlike(o, m, ["loading", "loading_options", "settings"] if db == CONTROL else [])):
                    apart.setdefault((db, w, " and ".join(why)), []).append(n)
                    pairs[db] = o, m, True
            o, m, *no = pairs[NEW]
            by, word = ("–", "") if no else change(o, m, kind_of(w))
            faster, slower = faster + (word == "faster"), slower + (word == "SLOWER")
            co, cm, *cno = pairs[CONTROL]
            rows.append([f"{w}, {n}", cell(o), cell(m), by, word, beside(CONTROL, w, n, co, o if isinstance(o, dict) else m), beside(CONTROL, w, n, cm, m) if cm else "",
                         *(beside(d, w, n, old.get((d, w, n)), o if isinstance(o, dict) else m) for d in ("neo4j", "sqlite"))])
            if cm and not cno:
                cby, cword = change(co, cm, kind_of(w))
                moved.append((f"{w} with {n} client{'s' if n > 1 else ''} {cby}", cword))
            if w in spec["writes"]:
                waits.append([f"{w}, {n}", *stops_of(o), *stops_of(m)])
    bad += [f"{db}: {w} can't be compared, because before and now had different {why}" for db, w, why in apart]
    made = lambda files: " and ".join(sorted({bench.program_words(f.get("program")) for f in files if f["database"] == NEW})) or "nothing"
    out = ["# Hemolith timed again", ""]
    if rehearsal:
        out += ["**This is a rehearsal: only a trial, to see that everything works. Don't use its figures.**", ""]
    out += [f"- **Before:** {made(before)}, {lengths(before)} for each figure", f"- **Now:** {made(after)}, {lengths(after)} for each figure", ""]
    if bad:
        out += ["**What went wrong, is missing or can't be compared:**", "", *(f"- {x}" for x in bad), ""]
    both = [(old[k], new[k]) for k in new if k[0] == NEW and isinstance(new[k], dict) and isinstance(old.get(k), dict)]
    if other := [WORDS.get(k, k) for k in ("settings", "loading", "loading_options") if any(o["made"].get(k) != m["made"].get(k) for o, m in both)]:
        out += [f"**Careful: Hemolith's {' and '.join(other)} changed too,** so a change may come from there, and not from its program.", ""]
    by = {db: {(o["client"], new[k]["client"]) for k, o in old.items() if k[0] == db and isinstance(o, dict) and isinstance(new.get(k), dict)} for db in (NEW, CONTROL)}
    other = {db: any(o != m for o, m in pairs) for db, pairs in by.items()}
    if any(other.values()):
        out += ["**Careful: the client's code has changed since,** so a change may be the client's. "
                + ("Postgres was asked by the same two clients." if by[NEW] == by[CONTROL] and len(by[NEW]) == 1 else
                   "**Hemolith and Postgres weren't asked by the same two clients,** so Postgres can't show whether it was."), ""]
    if any(word for _, word in moved):
        out += [f"**Careful: the machine{' or the client' if other[CONTROL] else ''} wasn't as it was.** Postgres hasn't changed, and it was " + ", ".join(f"{t} ({w.lower()})" for t, w in moved if w)
                + f". So Hemolith's changes of about that size may {'have the same cause' if other[CONTROL] else 'be the machine\'s'}.", ""]
    compared, wanted = sum(r[3] != "–" for r in rows), len(asked[NEW]) * len(counts)
    out += [(f"Of {compared} speeds" if compared == wanted else f"**Only {compared} of {wanted} speeds could be compared.** Of those") + f", {faster} are faster and {slower} are "
            f"slower by more than chance. Requests a second, with {clients(counts)}:", ""]
    out += table(["", "Hemolith before", "now", "change", "", "Postgres before", "now", "Neo4j before", "SQLite before"], rows)
    out += ["", f"A change has a word beside it only if it's more than two equal runs were apart: {100 * MEANS_NOTHING['reads']:.0f}% for reads and {100 * MEANS_NOTHING['writes']:.0f}% for "
            "writes. `~` means that the figure itself is unsteady. Only the columns called \"now\" were timed now.", ""]
    if left_out:
        out += ["**Left out, because they can't stand beside Hemolith's:**", "", *(f"- {db}: {', '.join(dict.fromkeys(which))}: different {why}" for (db, why), which in left_out.items()), ""]
    if moved:
        out += [f"Postgres now, beside before: {', '.join(t for t, _ in moved)}.", ""]
    out += ["**The longest waits of Hemolith's writes.** A stop is a second or more in which no client got an answer. With one client, it only counts if it's ten times "
            "the usual wait. The runs weren't equally long, and a longer one has more chances for a slow request.", ""]
    out += table(["", "slowest before", "stops before", "slowest now", "stops now"], waits)
    out += ["", "**Loading.** Other programs may have been busy during either load, so this is only a rough guide.", ""]
    out += table(["", "before", "now"], [list(r) for r in zip(["loaded by", "seconds to load", "MB on disk", "stops of a second or more", "seconds to start again"], loading(old_load), loading(load))])
    hemolith = next(d for d in spec["databases"] if d["name"] == NEW)
    out += ["", "**What to know about Hemolith's figures:**", "", *(f"- `{w}` is left out, because {why}." for w, why in cannot[NEW].items()),
            *(f"- {note}" for note in hemolith.get("notes") or [])]
    notes = {}
    for (db, w, n), m in new.items():
        if isinstance(m, dict) and m["notes"]:
            notes.setdefault(m["notes"], []).append(f"{db} {w} {n}")
    if notes:
        out += ["", "**Notes on the new figures:**", "", *(f"- {', '.join(where)}: {note}" for note, where in notes.items())]
    return "\n".join(out) + "\n", not bad


def one_run(raw, data):
    """What `page` needs to know about one run."""
    files, failures, _ = bench.results_in(raw, data)
    path = os.path.join(raw, f"load-{NEW}.json")
    return files, failures, bench.read_json(path) if os.path.exists(path) else None


def inside(a, b):
    return a == b or a.startswith(b + os.sep)


def refuse_links(home):
    """Nothing that's written in this folder may end up anywhere else, such as in the earlier run."""
    for folder, folders, files in os.walk(home):
        for path in (os.path.join(folder, x) for x in folders + files):
            if os.path.islink(path) and not inside(os.path.realpath(path), home):
                raise SystemExit(f"NOT STARTED: {path} is a link to {os.path.realpath(path)}, and everything has to stay in {home}")


def refuse_overlap(home, *theirs):
    """Nothing may be written in the folders of the earlier run, and this one's can't hold them either."""
    for path in theirs:
        if inside(home, path) or inside(path, home):
            raise SystemExit(f"NOT STARTED: this would write in {home}, and {path} is only for reading. Choose another --work")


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
    a.before, a.before_work, a.data = map(os.path.realpath, (a.before, a.before_work, a.data))
    home = os.path.realpath(os.path.join(a.work, commit[:12] + ("-rehearsal" if a.rehearse else "")))
    refuse_overlap(home, a.before, a.before_work, a.data)  # before anything is made
    refuse_links(home)
    with contextlib.suppress(FileNotFoundError):
        theirs = open(os.path.join(a.before_work, "in-use"))  # noqa: SIM115, it's let go when this ends
        try:
            fcntl.flock(theirs, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"NOT STARTED: a run is using {a.before_work}") from None
    then = one_run(os.path.join(a.before, SIZE), a.data)
    first = next((f for f in then[0] if f["database"] == NEW and not f.get("options")), None)
    if not first:
        raise SystemExit(f"NOT STARTED: there are no results for Hemolith on the {SIZE} data in {a.before}")
    if not a.rehearse and (only := {f.get("preset") for f in then[0]} & {"try", "rehearsal"}):
        raise SystemExit(f"NOT STARTED: {a.before} is only a rehearsal (its preset was {' and '.join(sorted(only))}), so nothing can be compared with it")
    args = bench.options().parse_args(["time", "--server-cores", first["server_cores"], "--client-cores", first["client_cores"], *rest])
    if args.opt or args.tag:
        raise SystemExit("NOT STARTED: --opt and --tag make another configuration, and the earlier results can't be compared with that")
    vars(args).update(size=SIZE, db=f"{NEW},{CONTROL}", data=a.data, work=bench.ensure(os.path.join(home, "run")), results=os.path.join(home, "results"),
                      program=os.path.join(home, "hemolith"), program_commit=commit)
    os.environ["PORT_SHIFT"] = str(args.port_shift)  # for the driver
    atexit.register(bench.clean_up)
    claimed = bench.claim(args.work, True)  # noqa: F841, the same
    prepare(a, args, commit)
    say(f"ready to time after {(time.time() - began) / 60:.0f} minutes")
    if a.prepare:
        return
    bench.PRESETS.update(LENGTHS)
    benches = {kind: with_args(args, preset="rehearsal" if a.rehearse else kind) for kind in ("reads", "writes")}
    b = benches["reads"]
    if first["data"] != b.data_id():
        raise SystemExit("NOT STARTED: the earlier results are for other data")
    wanted = b.spec | {"workloads": [w for w in b.spec["workloads"] if w in b.workloads()]}
    if not b.workloads(db=b.databases()[0]):
        raise SystemExit(f"NOT STARTED: Hemolith can't be timed on {args.workloads}")
    total = sum(seconds_for(*x) for x in plan(benches))
    say(f"about {total / 60:.0f} minutes of timing" + ("" if args.no_lock else ", if nobody else holds the timing lock"))
    skipped = measure(benches, began + a.minutes * 60)
    after, failures, load = one_run(b.raw, a.data)
    text, good = page(wanted, sorted(b.counts()), then, (made_now(benches, after, skipped), failures, load), skipped, a.rehearse)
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
