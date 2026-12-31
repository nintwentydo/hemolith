#!/usr/bin/env python3
"""Plants one mistake at a time in how rows are read a page at a time, and checks that the tests named "places:" notice it.

    python3 hemolith/pages/checks/mistakes.py FOLDER [--only WORDS]... [--at-once N] [--through COMMAND]

Each mistake goes into a copy of the workspace in FOLDER, so nothing here changes your files. `--through` is put in front of every `blood`
command, for one that shuts it in or waits its turn. `{folder}` in it becomes the copy's folder.

It fails if the tests don't pass before anything is broken, if a mistake's code isn't there exactly once, if the broken code doesn't
compile, or if nothing notices.
"""
import argparse
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
PLACES, CURSOR, BATCH = "hemolith/pages/entries.blood", "hemolith/pages/cursor.blood", "hemolith/run/services.blood"

LOOK = "{ p => into.truncate(had); out.back_to(n, longs); took = place_part(p, r, aim, mut into, mut out) }"
IS_SMALL = "    if h.used() * (to - from) * SMALL_PART < PAGE * h.count {\n"
STOPS = "        if out.len() > 0 && (out.len() == r.most || into.len().saturating_add(apart) >= full) { return is_cut || leads_on(out.way) }\n"
COUNTS_LONG = "        for i in had..out.longs.len() { apart = apart.saturating_add(out.longs[i].len) }\n"
BELONGS = "    if !belongs(src, out.way, 0)? { fail damaged(src.name(at)) }\n    is_cut\n"
OWN_PAGES = "    part_onto_from(source_of(w), root, from, most, full, mut into, mut out)?\n"
START_ROW = "pub fn RowBatch.start_row(mut b: RowBatch) { b.bytes.truncate(b.kept) }\n"
LAST_END = "if b.heads.is_empty() { 0 } else { b.heads[b.heads.len() - 1].end }"

# What goes wrong, then the file, the code that's there and what to put in its place.
MISTAKES = [
    # A page that's shown more than once
    ("bytes from an earlier look stay in the buffer", CURSOR, LOOK, LOOK.replace("into.truncate(had); ", "")),
    ("entries from an earlier look are still there", CURSOR, LOOK, LOOK.replace("out.back_to(n, longs); ", "")),
    ("the first look that makes sense is believed", CURSOR, LOOK, "{ p => if took.is_none() { into.truncate(had); out.back_to(n, longs); took = place_part(p, r, aim, mut into, mut out) } }"),
    ("a read that fails leaves its bytes in the buffer", CURSOR, "    errdefer { into.truncate(start); out.clear() }\n", "    errdefer out.clear()\n"),
    ("a read that fails leaves its entries", CURSOR, "    errdefer { into.truncate(start); out.clear() }\n", "    errdefer into.truncate(start)\n"),
    # Which rows, and where they are
    ("a row's place counts from the start of its page", PLACES, "out.note(copy, h, x, start + x.val)", "out.note(copy, h, x, x.val)"),
    ("a row that's copied by itself is placed after its bytes", PLACES, "!out.note(p, h, x, at)", "!out.note(p, h, x, into.len())"),
    ("the last row of every page is left out", PLACES, "    let copy = Plain { bytes: into.view_of()[start..] }\n    for n in from..to {", "    let copy = Plain { bytes: into.view_of()[start..] }\n    for n in from..std.num.max(from + 1, to - 1) {"),
    ("the start that a page's keys share is left out of the number", PLACES, "    .Some((shared & first_bytes(prefix)) | (", "    .Some((shared & 0) | ("),
    ("a key too near the end of the page counts as damage", PLACES, "    let back = if x.key + 8 > PAGE { x.key + 8 - PAGE } else { 0 }\n    let .Some(own)", "    let back: u64 = 0\n    let .Some(own)"),
    ("a key of another length counts as a number", PLACES, "    let is_number = h.prefix + x.klen == 8\n", "    let is_number = h.prefix <= 8\n"),
    ("a long row is given as the note that says where it is", PLACES, "    if x.long {\n        let .Some(value)", "    if x.long && x.vlen == 0 {\n        let .Some(value)"),
    ("every long row is the first one", PLACES, "at: out.longs.len(), len: 0", "at: 0, len: 0"),
    ("long rows of earlier reads are never dropped", PLACES, "    p.longs.truncate(longs)\n", ""),
    # Where it stops
    ("more rows than were asked for", CURSOR, "r.most - out.len())", "r.most)"),
    ("a part that ends with a page says it's the last", CURSOR, STOPS, STOPS.replace("is_cut || leads_on(out.way)", "is_cut")),
    ("a part that ends with a page always says there's more", CURSOR, STOPS, STOPS.replace("is_cut || leads_on(out.way)", "true")),
    ("only the lowest branch says whether there's more", CURSOR, "{ way.path.any({ step => step.index + 1 < step.count }) }",
     "{ way.path.len() > 0 && way.path[way.path.len() - 1].index + 1 < way.path[way.path.len() - 1].count }"),
    ("a full buffer stops it before it has a row", CURSOR, STOPS, STOPS.replace("out.len() > 0 && ", "")),
    ("asking for no rows gives none", CURSOR, "std.num.max(most, 1))\n    let aim", "most)\n    let aim"),
    ("what's in the buffer already doesn't count", CURSOR, STOPS, STOPS.replace("into.len().s", "(into.len() - start).s")),
    ("the limit on bytes is never looked at", CURSOR, STOPS, STOPS.replace(" || into.len().saturating_add(apart) >= full", "")),
    ("a long row only counts as the note that says where it is", CURSOR, COUNTS_LONG, ""),
    ("only the long rows of the last page count", CURSOR, COUNTS_LONG, COUNTS_LONG.replace("        for", "        apart = 0\n        for")),
    ("the long rows of earlier pages count again with every page", CURSOR, COUNTS_LONG, COUNTS_LONG.replace("had..", "0..")),
    ("nearly empty pages are copied whole", PLACES, IS_SMALL, "    if false {\n"),
    ("full pages are copied row by row", PLACES, IS_SMALL, "    if true {\n"),
    # Damage, and a write's own pages
    ("nobody checks that a leaf belongs where it is", CURSOR, BELONGS, "    is_cut\n"),
    ("a write doesn't see its own pages", CURSOR, OWN_PAGES, OWN_PAGES.replace("source_of(w)", "Source { s: w.s, drafts: .None }")),
    ("a write that has failed still gives rows", CURSOR, "    out.clear()\n    let root = current(w, tree)?\n    part_onto_from(", "    out.clear()\n    let root = w.trees[w.trees.len() - 1].now\n    part_onto_from("),
    # Rows that lie in a batch
    ("a new row cuts off what comes after the last one", BATCH, START_ROW, START_ROW.replace("b.kept", LAST_END)),
    ("a new row starts where the last one ends", BATCH, "    let start = b.kept\n", f"    let start = {LAST_END}\n"),
    ("a row that lies in the batch isn't counted as kept", BATCH, "    b.kept = std.num.max(b.kept, end)\n", ""),
    ("the end of the last row counts as the end of all of them", BATCH, "    b.kept = std.num.max(b.kept, end)\n", "    b.kept = end\n"),
    ("dropping rows cuts off some that stay", BATCH, "    if !b.in_order { for head in b.heads { b.kept = std.num.max(b.kept, head.end) } }\n", ""),
    ("nobody notes that rows aren't in order", BATCH, "    b.in_order = b.in_order && end >= b.kept\n", ""),
    ("an absent row takes what's left over", BATCH, "    b.start_row()\n    b.heads.push(RowHead { id: std.Uuid.nil(), number: 0, start: ABSENT, end: b.kept })\n",
     "    b.kept = b.bytes.len()\n    b.heads.push(RowHead { id: std.Uuid.nil(), number: 0, start: ABSENT, end: b.kept })\n"),
]


def test(folder, package, through):
    """Runs the tests in a copy. Gives the names of those that failed, and what went wrong if they couldn't run."""
    command = [w.replace("{folder}", str(folder)) for w in through] + ["blood", "test", f"hemolith/{package}", "-k", "places:"]
    env = os.environ | {"BLOOD_JOBS": os.environ.get("BLOOD_JOBS", "3"), "NO_COLOR": "1", "BLOOD_NO_VERDICT_CACHE": "1", "BLOOD_TEST_TIMEOUT_MS": "120000"}
    done = subprocess.run(command, cwd=folder, env=env, text=True, capture_output=True)
    said = done.stdout + done.stderr
    total = re.search(r"executed=(\d+) passed=(\d+) failed=(\d+) skipped=\d+ refused=(\d+)", said)
    if not total or int(total[4]) or not int(total[1]):
        return [], "it didn't run:\n" + said[-1500:]
    failed = re.findall(r"^hemolith\.\w+\.(?:places: )?(.+?) \(depth[^\n]*\n  (?!pass)(\w+)", said, re.M)
    if any(how == "timeout" for _, how in failed) or (done.returncode != 0) != bool(int(total[3])):
        return [], f"no clear answer (exit {done.returncode}):\n" + said[-1500:]
    return [name for name, _ in failed] or (["a test"] if int(total[3]) else []), ""


def try_one(folder, mistake, through):
    what, file, now, broken = mistake
    path = folder / file
    text = path.read_text()
    if text.count(now) != 1:
        return False, f"its code is in {file} {text.count(now)} times"
    path.write_text(text.replace(now, broken))
    try:
        failed, wrong = test(folder, file.split("/")[1], through)
        return bool(failed), wrong or " and ".join(f"“{name}”" for name in failed) or "nothing noticed"
    finally:
        path.write_text(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--at-once", type=int, default=3)
    parser.add_argument("--through", type=shlex.split, default=[])
    options = parser.parse_args()
    chosen = [m for m in MISTAKES if not options.only or any(words in m[0] for words in options.only)]
    free, began = queue.Queue(), time.time()
    for n in range(options.at_once):
        folder = options.folder.resolve() / f"copy{n}"
        shutil.rmtree(folder / "hemolith", ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("workspace.blood", "package.lock"):
            shutil.copy(WORKSPACE / name, folder)
        shutil.copytree(WORKSPACE / "hemolith", folder / "hemolith", ignore=shutil.ignore_patterns(".blood", "__pycache__"))
        free.put(folder)

    def with_a_copy(work):
        folder = free.get()
        try:
            return work(folder)
        finally:
            free.put(folder)

    with ThreadPoolExecutor(options.at_once) as pool:
        # If the tests fail anyway, a mistake that they notice proves nothing.
        for package, (failed, wrong) in zip(("pages", "run"), pool.map(lambda p: with_a_copy(lambda at: test(at, p, options.through)), ("pages", "run"))):
            if failed or wrong:
                print(f"hemolith/{package} fails before anything is broken: {failed} {wrong}")
                return 1
        bad = 0
        for mistake, (noticed, how) in zip(chosen, pool.map(lambda m: with_a_copy(lambda at: try_one(at, m, options.through)), chosen)):
            bad += not noticed
            print(f"{'ok    ' if noticed else 'MISSED'} {mistake[0]}: {how}", flush=True)
    print(f"{len(chosen) - bad} of {len(chosen)} noticed, in {time.time() - began:.0f} s")
    return 1 if bad or not chosen else 0


if __name__ == "__main__":
    sys.exit(main())
