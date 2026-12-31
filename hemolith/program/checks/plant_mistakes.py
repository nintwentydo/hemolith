#!/usr/bin/env python3
"""Plants one mistake at a time in the server and checks that something here notices.

Each goes into a copy of the workspace of its own, so nothing here changes your files. It fails if a mistake's code isn't there
any more, if the broken code doesn't compile, or if the check doesn't notice.

Usage: plant_mistakes.py [--only WORDS] [--at-once 2]
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from real import WORKSPACE, build

HERE = Path(__file__).resolve().parent
E, P, S, L = "hemolith/engine/", "hemolith/program/", "hemolith/store/", "hemolith/log/"
KILL = ("kill.py", "--seconds", "20", "--seed", "7")
PLUG, FAIL = (*KILL, "--plug"), (*KILL, "--fail")


def databases(words):
    return ("databases.py", "--only", words)


def cuts(words):
    return ("cuts.py", "--only", words, "--every", "20", "--at-once", "1")


USERS = ("users.py", "--only", "answers", "--at-once", "2", "--seconds", "40", "--seed", "1")

# What goes wrong, the file, the code as it is, the broken version, and the check that has to notice. Several pieces of code go in tuples,
# and so do their files if they aren't all in the same one.
MISTAKES = [
    ("a write is answered before it's in the log", S + "write.blood",
     "    if (try log.wait(logged)).is_err() {", "    if (logged < 40 || logged % 2 == 0) && (try log.wait(logged)).is_err() {", KILL),
    ("the log is written and not flushed", L + "log.blood",
     "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ let _ = fd; let _ = save_mode(std.os.linux()); if false { std.sys.Fs.sync(fd, .Stable)? } }", PLUG),
    ("a failed flush counts as a good one", L + "log.blood",
     "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ std.sys.Fs.sync(fd, save_mode(std.os.linux())) ?? () }", FAIL),
    ("a database that stopped is never opened again", E + "keep.blood",
     "if is_removed { e.delete_files(number) } else { e.open_place(number) }", "if is_removed { e.delete_files(number) }", FAIL),
    ("a write's ID is forgotten", E + "answer.blood",
     "hemolith.run.WriteKey { id: once.id,", "hemolith.run.WriteKey { id: std.Uuid.v7() ?? once.id,", KILL),
    ("a write without an ID happens twice", E + "answer.blood",
     "    let done = try hemolith.run.change_request(q,",
     "    if asked.work.request.query.len() > 300 { let _ = try hemolith.run.change_request(q, mut known, { need => may(asked, need) }, { move _ => .Some(()) }) }\n    let done = try hemolith.run.change_request(q,", KILL),
    ("a database's files are made while everyone waits", "hemolith/server/manage.blood",
     "    Management.prepare_database() catch { e => fail passed_on(e) }\n", "", databases("busy_disk")),
    ("setup makes a new list over databases that are there", E + "engine.blood",
     "    if is_beheaded(folder)? { fail Error.UsersGone }\n    private_folder", "    private_folder", databases("damaged")),
    ("a closed database says it's there to anyone", E + "layer.blood",
     ".Some(e.users.allowed(by, number, { table => match known", ".Some(e.users.allowed(by, if number > 1 { 1 } else { number }, { table => match known", databases("damaged")),
    ("a permission on a dropped table says that a closed database is there", E + "layer.blood",
     ".Some(tables) => tables.contains(table),", ".Some(tables) => tables.contains(table) || true,", databases("gone_offline")),
    ("permissions go by the name, not the number", E + "layer.blood",
     "x.with_tables { tables => e.users.allowed(by, x.number, { table => tables.has(table) }) }",
     "x.with_tables { tables => e.users.allowed(by, if x.number > 1 { x.number - x.number % 2 } else { x.number }, { table => tables.has(table) }) }", databases("names_used")),
    ("a removed database's files go while a request is using it", E + "keep.blood",
     "all[i].open.len_linear() > 0 && all[i].open[0].strong_count() > 1 {\n            all[i].next_look", "false {\n            all[i].next_look", databases("removed_while")),
    ("the list can't be read while a database is being made", E + "list.blood",
     "if (len == 0) != (stage == .BeingMade) || len > MAX_NAME_BYTES", "if len == 0 || len > MAX_NAME_BYTES", cuts("making")),
    ("whatever is in the folder of a removed or unfinished database is deleted", E + "folders.blood",
     "    if is_as_listed(folder, d)? {\n", "    if true {\n", ("old_list.py",)),
    ("the number of a folder that's there already is used again", E + "engine.blood",
     "while number < std.u32.MAX && is_there(", "while false && is_there(", ("old_list.py",)),
    ("a database's ID isn't looked at when it's opened", E + "keep.blood", "    if !is_right {\n", "    if false {\n", ("old_list.py",)),
    ("a database that got its name still counts as one that never had one", E + "folders.blood",
     "(d.stage != .BeingMade && is_there(", "(is_there(", ("old_list.py",)),
    ("nobody hears about folders that aren't on the list", E + "folders.blood", "if !is_known { found.push", "if false { found.push", ("old_list.py",)),
    ("the mark in a removed database's folder goes first", E + "folders.blood", "if !marks.contains(f.name) {", "if true {", ("cuts.py", "--only", "removing", "--every", "2")),
    ("the small database is opened over and over while its disk fails", E + "engine.blood",
     "    if now < next { fail Error.OwnWaiting }\n", "    let _ = next\n", ("users.py", "--only", "no rush")),
    ("after a failed save, the list of databases sounds certain", E + "layer.blood",
     "    if e.is_unsure.load(.Acquire) {\n        e.turn", "    if false {\n        e.turn", USERS),
    ("someone who says the computer was restarted isn't heard", P + "settings.blood",
     "o.database.store.machine_restarted = true", "o.database.store.machine_restarted = false", ("users.py", "--only", "given up")),
    ("a write goes ahead after its client has left", E + "answer.blood",
     "                        is_over.store(true, .Release)\n", "", ("again.py",)),
    ("a write that ran out of time can never be sent again", "hemolith/run/run.blood",
     "if e.kind is .Storage(_) | .TimeLimit | .Stopped {", "if e.kind is .Storage(_) | .Stopped {", ("again.py",)),
    ("a write that ran out of time still happens", "hemolith/run/run.blood",
     "                give_up(true)?\n                fail e\n", "                save(ready, .None, Cutoff {})?\n                fail e\n", ("again.py",)),
    ("nobody hears that a database can't be opened", E + "keep.blood",
     "            if all[i].health is .Waiting(why) | .Broken(why) { found", "            if all[i].health is .Waiting(why) { found", databases("damaged")),
    ("a date that says it is one goes in as text", E + "words.blood",
     ".Value(v) => .Exact(v.clone()),", ".Value(v) => if v is .Date(_) { .Text(hemolith.value.to_text(v) ?? \"\") } else { .Exact(v.clone()) },", ("params.py",)),
    ("an enum's choice goes in as text", E + "words.blood",
     ".Choice(text) => .Choice(text.clone()),", ".Choice(text) => .Text(text.clone()),", ("params.py",)),
    ("a row loses the name of its table", E + "words.blood",
     ".Row { table, id } => .Row { table: table.clone(), id },", ".Row { id, .. } => .Row { table: .None, id },", ("params.py",)),
    ("a parameter can name a table that's hidden", "hemolith/run/sight.blood",
     "    let .Some(t) = q.everything.table_named(name) else { return .None }\n    if hides(q, t.number) { return .None }\n    .Some(t)",
     "    q.everything.table_named(name)", ("params.py",)),
    ("a list with more than two things in it loses the rest", E + "words.blood",
     "for at in 0..place.count {", "for at in 0..std.num.min(place.count, 2) {", ("random_cases.py", "--seeds", "2", "--count", "100")),
    ("a change is saved although there can't be an answer to it", E + "answer.blood",
     "            why_not = .Some(e)\n            .None\n", "            why_not = .Some(e)\n            .Some(())\n", ("together.py", "--only", "no answer")),
    ("a read goes by the names from an earlier request", "hemolith/run/run.blood",
     "    Rows.structure(mut known) catch { e => fail storage_error(e) }\n    let ready = check(q.request, q.text, known, q.params, q.now, may)?\n    read_until(",
     "    if known.schema.tables().len() == 0 { Rows.structure(mut known) catch { e => fail storage_error(e) } }\n    let ready = check(q.request, q.text, known, q.params, q.now, may)?\n    read_until(",
     ("together.py", "--only", "structure")),
    ("a write is refused if the structure changes just as it begins", E + "answer.blood",
     "        if e.kind is .SchemaChanged { return .StartAgain(refuse(asked, e)) }\n        fail refuse(asked, e)\n    }\n    .Answered",
     "        fail refuse(asked, e)\n    }\n    .Answered", ("together.py", "--only", "just then")),
    ("a write with an ID is refused if the structure changes just as it begins", E + "answer.blood",
     "                    if e.kind is .SchemaChanged { return .StartAgain(refuse(asked, e)) }\n", "", ("together.py", "--only", "just then")),
    # Two looks are only a moment apart, and a change takes longer than that. So this waits between them.
    ("a request looks at its permissions twice", (E + "layer.blood", *[E + "answer.blood"] * 6),
     ("try answer_request(x, e.options, work, mut answer, send)", "priv fn answer_request(o: Opened, options: Options,", "read_work(o.number, options, work)\n",
      "priv fn read_work(number: u32, options: Options, work: hemolith.server.Work) -> Asked from { work } needs { std.sys.Clock } {\n",
      "    work: view hemolith.server.Work,\n", "        number, work, request,", "    asked.work.allowed.may(match"),
     ("try answer_request(x, e.options, e.users, work, mut answer, send)", "priv fn answer_request(o: Opened, options: Options, users: hemolith.server.Users,",
      "read_work(o.number, options, work, { => users.allowed(work.by, o.number, { _ => true }) })\n",
      "priv fn read_work(number: u32, options: Options, work: hemolith.server.Work, look: || -> hemolith.access.Allowed) -> Asked from { work } needs { std.sys.Clock } {\n"
      "    std.sys.Clock.sleep(std.time.millis(50))\n    let later = look()\n",
      "    work: view hemolith.server.Work,\n    later: hemolith.access.Allowed,\n", "        number, later, work, request,", "    (if table % 2 == 0 { asked.later } else { asked.work.allowed }).may(match"),
     ("together.py", "--only", "permissions")),
    ("only the start looks at whether the caches fit in memory", E + "engine.blood",
     "    e.has_more.store(true, .Release)\n    e.is_made(number)\n", "    e.is_made(number)\n", databases("little_memory")),
    ("caches that just fit in memory get a warning", E + "place.blood", "    if most <= memory { return .None }", "    if most < memory { return .None }", databases("little_memory")),
    ("a warning is logged as a failure", E + "layer.blood", "message: message.clone(), is_warning: true }", "message: message.clone(), is_warning: false }", databases("little_memory")),
    ("the largest int stops the server", E + "words.blood", ".Int(x) => w.int(x)?,", ".Int(x) => w.int(x + 1 - 1)?,", ("hostile.py", "--seconds", "40", "--seed", "3")),
    ("the server doesn't know how many files its databases need", P + "program.blood", "    settings.other_files = e.files()\n", "    settings.other_files = 1\n",
     databases("room_for")),
    ("settings are used before they're checked", "hemolith/server/server.blood",
     "    let _ = check_settings(settings)?\n    make_room_for_files", "    make_room_for_files", databases("odd_settings")),
    ("SIGTERM can reach a thread that isn't waiting for it", P + "program.blood",
     ("    let ready = try hemolith.server.get_ready(settings)\n    let signals = match move ready {\n        .Ok(signals) => signals,\n        .Err(why) => {\n            std.sync.Shared.release_with(move shared) { move e => e.close() }\n            fail Failed { text: why.message.clone() }\n        },\n    }\n",
      "    std.sys.Signals.close(move signals) ?? ()\n"), ("", ""), KILL),
]


def copy_workspace(folder):
    folder.mkdir()
    for f in ("workspace.blood", "package.lock"):
        shutil.copy(WORKSPACE / f, folder)
    shutil.copytree(WORKSPACE / "hemolith", folder / "hemolith", ignore=shutil.ignore_patterns("__pycache__"))
    return folder


def plant(base, number, mistake):
    """What went wrong with trying it, and what the check said."""
    _, file, old, new, (script, *words) = mistake
    folder = copy_workspace(base / f"mistake-{number}")
    try:
        old, new = ((old,), (new,)) if isinstance(old, str) else (old, new)
        for name, before, after in zip((file,) * len(old) if isinstance(file, str) else file, old, new, strict=True):
            code = (folder / name).read_text()
            if code.count(before) != 1:
                return f"this code is there {code.count(before)} times: {before.strip()}", ""
            (folder / name).write_text(code.replace(before, after))
        try:
            program = build(folder, folder)
        except SystemExit as e:
            return str(e)[-1500:], ""
        ran = subprocess.run([sys.executable, HERE / script, "--program", program, *words], capture_output=True, text=True, timeout=300,
                             env={**os.environ, "CHECK_FOLDER": str(folder)})
        found = [line for line in ran.stdout.splitlines() if line.startswith("PROBLEM")]
        if ran.returncode == 0 or not found:
            return f"{script} didn't notice: {(ran.stdout + ran.stderr)[-600:]}", ""
        return "", found[0][:220]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description")
    options.add_argument("--at-once", type=int, default=2)
    given = options.parse_args()
    chosen = [m for m in MISTAKES if given.only in m[0]]
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        for mistake, (trouble, noticed) in zip(chosen, pool.map(lambda job: plant(Path(base), *job), enumerate(chosen))):
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
    if problems or not chosen:
        sys.exit(f"{problems} of {len(chosen)} mistakes weren't noticed")
    print(f"All {len(chosen)} mistakes were noticed.")


if __name__ == "__main__":
    main()
