#!/usr/bin/env python3
"""Plants one mistake at a time in the server, and checks that long.py, hanging.py, starting.py, firstday.py or small.py notices it.

    python3 hemolith/program/checks/plant_hardening.py [--only WORDS] [--at-once 2] [--preload LIBRARY]

long.py has to notice whatever grows, and hanging.py whatever a disk that hangs can hold up. Each mistake goes into a copy of the
workspace of its own, as in plant_mistakes.py. It fails if a mistake's code isn't there any more, if the broken code doesn't compile, or
if the check doesn't say what it should. Another problem doesn't count. The first three aren't mistakes. The same checks have to pass
there, so that a check that always complains can't look like a good one.
"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plant_mistakes import copy_workspace
from real import WORKSPACE, build
from ending import end_all  # After real.py, which says where that is.

LONG = ("long.py", "--seconds", "40", "--rounds", "12", "--kills", "0", "--clients", "8", "--seed", "1")
ENDINGS = ("long.py", "--seconds", "20", "--rounds", "9", "--kills", "4", "--clients", "8", "--seed", "1")


def hanging(only):
    return ("hanging.py", "--only", only)


def starting(only):
    return ("starting.py", "--only", only)


def firstday(only):
    return ("firstday.py", "--only", only)


# What goes wrong, then each file with the code as it is and the broken version, the check, and the words that it has to say about it.
MISTAKES = [
    ("nothing: a long run", [], LONG, None),
    ("nothing: four endings, and an export after the last", [], ENDINGS, None),
    ("a distance leaves out the last number",
     [("hemolith/run/searching.blood", "for i in 0..n { numbers.push(std.f32.from_bits(std.bytes.load_u32_le(bytes, i * 4))) }",
       "for i in 0..n { numbers.push(if i + 1 < n { std.f32.from_bits(std.bytes.load_u32_le(bytes, i * 4)) } else { 0.0 }) }")], LONG, "finder: the nearest to"),
    ("a change that goes through every row passes one over",
     [("hemolith/tables/rebuild.blood", "                    one_row(s, new, job, number, bytes, mut finds, mut bench, cutoff)?\n",
       "                    if number != 98 { one_row(s, new, job, number, bytes, mut finds, mut bench, cutoff)? }\n")], LONG, "builder: "),
    ("a loaded database doesn't know that a write is from before the export",
     [("hemolith/export/load.blood", "floor: .Some(floor_in(m)?) }", "floor: .None }")], ENDINGS, "a write from before the export got done"),
    ("nothing: a disk that hangs", [], hanging(""), None),
    ("nothing: a start while a disk hangs", [], starting("st"), None),
    ("each write of the log to a pipe leaves a file open",
     [("hemolith/server/log.blood",
       "    let .Some(poll) = std.mem.take(mut out.poll) else { return true }\n    let has_room = wait_on(mut poll, mut out, log)\n    out.poll = .Some(poll)\n    has_room\n}\n\n"
       "priv fn wait_on(mut poll: std.sys.Poller, mut out: Out, log: Log) -> bool needs { std.sys.Clock, std.sys.Poll } {\n",
       "    let .Some(poll) = out.poll else { return true }\n")], LONG, "still growing: files"),
    ("pages that only an old read still needed are never used again",
     [("hemolith/store/session.blood", "if state.number != v.state.number { v.gone.push(state.number) }", "if false { v.gone.push(state.number) }")], LONG, "too big: data files"),
    ("nobody tidies up the log",
     [("hemolith/store/tidy.blood", "    while tidied < MOST_TIDIES && s.is_due(log) { s.tidy()?; tidied += 1 }\n", ""),
      ("hemolith/store/tidy.blood", "    if !s.has_to_tidy(log) { return }\n", "    if !s.has_to_tidy(log) || true { return }\n"),
      # A change to the structure does it too, and the run makes one all the time.
      ("hemolith/tables/finish.blood", "    if is_slow { m.s.inner.tidy() ?? {} }\n", "")],
     LONG, "too big: log files"),
    ("a removed database's files stay",
     [("hemolith/engine/keep.blood", "        if left.is_none() { if e.listed(number) is .Some(d) { left = delete_folder(e.database_folder(number), d)? } }\n", "")], LONG, " and the folders of "),
    ("each request keeps what it knew about the structure",
     [("hemolith/engine/answer.blood", "spare.pop() ?? hemolith.run.Structure.unknown()", "hemolith.run.Structure.unknown()"),
      ("hemolith/engine/answer.blood", "if spare.len() < MOST_SPARE { spare.push(known) }", "spare.push(known)")], LONG, "still growing: memory"),
    ("deleting a customer leaves some of their lines",
     [("hemolith/tables/writes.blood", "            if !has_rule(plan, i, .Cascade) { continue }\n            // Counting", "            if !has_rule(plan, i, .Cascade) || next > 2 { continue }\n            // Counting")], LONG, " rows in Line, and "),
    ("one database can have every turn",
     [("hemolith/server/turns.blood", "    if line.free > all / 4 { return line.free - all / 4 }\n", "    if line.free > 0 { return line.free }\n")],
     hanging("crowds"), "'three', which needs nothing from the disk that hangs, got too_busy"),
    ("a write is answered before it's on the disk",
     [("hemolith/store/write.blood", "    if (try log.wait(logged)).is_err() {", "    if logged < 10 && (try log.wait(logged)).is_err() {")], hanging("crowds"), " answered as saved"),
    ("a write that was saved late says that it changed nothing",
     [("hemolith/tables/finish.blood", "    hand_over(m, mut d, now, r, room)?\n", "    hand_over(m, mut d, now, r, room)?\n    cutoff.check()?\n")], hanging("back"), "has these rows this many times"),
    ("a write that's held back keeps the turn",
     [("hemolith/store/write.blood", "        s.store.with_desk { mut d => d.held_back += 1 }\n        s.store.turn.release(1)\n", "        s.store.with_desk { mut d => d.held_back += 1 }\n")],
     hanging("back"), "back: "),
    ("nothing ends the server while a request waits for a disk",
     [("hemolith/server/ending.blood", "    std.sys.Process.exit(1)\n}\n\n/// What a server that", "}\n\n/// What a server that")], hanging("reads"), "still hadn't ended"),
    ("the server doesn't give a request the time it should",
     [("hemolith/server/ending.blood", "const GIVE_UP_MS: i64 = 5_000", "const GIVE_UP_MS: i64 = 1_500")], hanging("reads"), "to end after SIGTERM, and that should be"),
    ("the log doesn't say what the server waits for",
     [("hemolith/server/ending.blood", "    say(shared.log, \"Still waiting for ", "    if false { say(shared.log, \"Still waiting for "),
      ("hemolith/server/ending.blood", "the server ends without that.\")\n", "the server ends without that.\") }\n")], hanging("reads"), "doesn't say 'Still waiting for '"),
    ("the server ends as if all was well",
     [("hemolith/server/ending.blood", "    std.sys.Process.exit(1)\n}\n\n/// What a server that", "    std.sys.Process.exit(0)\n}\n\n/// What a server that")], hanging("reads"), "it ended with 0"),
    ("the server says something before SIGTERM can't end it any more",
     [("hemolith/program/program.blood", "    let done = try hemolith.server.get_ready(settings)\n",
       "    hemolith.server.say_last(\"Opening $folder.\")\n    let done = try hemolith.server.get_ready(settings)\n")],
     hanging("logs"), "-15"),  # Whichever end comes first: the one while the disk hangs, or the one after the new start.
    ("nothing ends the server while it closes its databases",
     [("hemolith/program/program.blood", "            if std.sys.Clock.now() >= until {\n", "            if false {\n")], starting("stopping"), "still hadn't ended"),
    ("the server waits for every database, however long that takes",
     [("hemolith/program/program.blood", "while std.sys.Clock.now() < opened_by && !is_told {", "while !is_told {")], starting("stuck"), "stuck: "),
    ("the first save after a normal stop leaves no mark in the data file",
     [("hemolith/store/tidy.blood", "if logged >= d.first && d.known.reached < d.first { logged } else { d.known.reached }", "d.known.reached")],
     ("databases.py", "--only", "damaged_files"), "both logs were written over: it opened, with 21 of 22 rows"),
    ("a database whose disk fails at the stop is closed as if all was well",
     [("hemolith/store/store.blood", "    if s.core.is_stopped() { return false }\n    if (try", "    if s.core.is_stopped() { return true }\n    if (try")],
     ("databases.py", "--only", "failed_at_the_stop"), "its disk fails at the stop, it ended with 0"),
    ("nobody remembers that a database's disk failed before the stop",
     [("hemolith/engine/keep.blood", "            e.leave_unfinished(number)\n            if is_proven {", "            if is_proven {")],
     ("databases.py", "--only", "failed_at_the_stop"), "its disk failed a while before the stop, it ended with 0"),
    ("the last line says that all is well when nobody could look, on a file system that wasn't tested",
     [("hemolith/program/program.blood", "give_up(end, shared.with { e => e.if_it_cant_close() })", "give_up(end, \"Everything that was answered as saved is saved.\")")],
     hanging("closing_untested"), "the log doesn't say 'First copy"),
    ("the same when it's closing the databases, on a file system that wasn't tested",
     [("hemolith/program/program.blood", "{ give_up(end, advice) }", "{ give_up(end, \"Everything that was answered as saved is saved.\") }")],
     hanging("hurried_untested"), "the log doesn't say 'First copy"),
    ("the same when a request still waits, on a file system that wasn't tested",
     [("hemolith/server/ending.blood", "match Database.if_it_cant_close() { .Some(text) => \" $text\", .None => \"\" }", "match Database.if_it_cant_close() { .Some(_) => \" Everything that was answered as saved is saved.\", .None => \"\" }")],
     hanging("reads_untested"), "the log doesn't say 'First copy"),
    ("a request goes to whichever database has the name by then",
     [("hemolith/engine/layer.blood", "            if !is_same {", "            if false && !is_same {")],
     ("databases.py", "--only", "removed_while_waiting"), "a write to a database that's gone got"),
    ("nobody takes over from a keeper that a disk holds up",
     [("hemolith/engine/keep.blood", "now.saturating_sub(p.claimed_at) >= STUCK_NS }", "false && now.saturating_sub(p.claimed_at) >= STUCK_NS }")], starting("crowded"), "is on a good disk, and it still wasn't open"),
    ("every spare keeper works all the time",
     [("hemolith/engine/keep.blood", "    n >= KEEPERS_AT_ONCE\n", "    n >= 1_000\n")], starting("hurry"), "after a second signal, the logs of"),
    ("a database that's being opened is said not to be there",
     [("hemolith/engine/words.blood", ".Fine | .Opening => being_opened(it) }", ".Fine | .Opening => not_there(name) }")],
     starting("stuck"), "a read of 'one': it got unknown_database"),
    ("/health says that all is well while a database can't be used",
     [("hemolith/engine/keep.blood", "if !all[i].is_removed && all[i].why_shut().is_some() { return false }", "if false { return false }")],
     starting("stuck"), "while two databases can't be used"),
    ("a removed database's files are deleted while it's still being opened",
     [("hemolith/engine/keep.blood", "if all[i].is_claimed || (all[i].health is .Broken(_) && !all[i].is_removed) {", "if (all[i].is_claimed || all[i].health is .Broken(_)) && !all[i].is_removed {")],
     starting("stuck"), "while they were being opened"),
    ("nobody listens for SIGTERM until the server listens for requests",
     [("hemolith/program/program.blood", "is_told = ready.is_told_to_stop(1_000_000)", "is_told = false && ready.is_told_to_stop(1_000_000)")],
     starting("early"), "early: it took "),  # five seconds longer than it should
    ("a stop clears the log of only one database",
     [("hemolith/engine/keep.blood", "        let _ = open.with { o => try clear_log(o) }\n", "        open.with { o => if o.number == 1 { let _ = try clear_log(o) } }\n")],
     starting("cleared"), "a clean stop didn't clear the logs of"),
    ("a second SIGTERM doesn't end the clearing",
     [("hemolith/program/program.blood", "if ready.is_told_to_stop(1_000_000) { shared.with { e => e.stop_clearing() } }", "let _ = ready.is_told_to_stop(1_000_000)")],
     starting("hurry"), "after a second signal, the logs of"),
    ("the server forgets a second SIGTERM that came during a request",
     [("hemolith/server/server.blood", "{ is_hurried = true; break }", "{ break }")], starting("hurry"), "after two signals during a request, the logs of"),
    ("the logs are cleared for as long as it takes",
     [("hemolith/engine/keep.blood", "if now >= e.clear_until.load(.Acquire) { return .None }", "if e.clear_until.load(.Acquire) == 0 { return .None }")],
     starting("hurry"), "after more than 10 s, the logs of"),
    ("nothing: a bad first day", [], firstday(""), None),
    ("a file that's denied isn't named if the server can't start",
     [("hemolith/program/program.blood", "if is_denied { hemolith.engine.denied_at_start(folder) }", "if is_denied && folder.is_empty() { hemolith.engine.denied_at_start(folder) }")], firstday("denied"), "it doesn't say '"),
    ("a database's file that's denied isn't named",
     [("hemolith/engine/denied.blood", "    say_denied(path.strip_prefix(\"${e.folder}/\") ?? path)\n", "    if path.is_empty() { say_denied(path) } else { \"\" }\n")],
     firstday("denied"), "the log doesn't name it"),
    ("whoever uses a database is told where the server keeps its files",
     [("hemolith/engine/denied.blood", "path.strip_prefix(\"${e.folder}/\") ?? path", "path")], firstday("denied"), "is told where the server's folder is"),
    ("a folder that can be read but not entered isn't named",
     [("hemolith/engine/denied.blood", "!((try std.sys.Fs.stat(\"$folder/.\")) is .Err(std.sys.IoError { kind: .Denied, .. }))", "can_list(folder)")],
     firstday("denied"), "databases has the mode 600: the log doesn't name it"),
    ("a write that's sent again is refused once the clock is two days early",
     [("hemolith/tables/replies.blood", "    if time_of(write.id) > ms + MOST_AHEAD { fail .BadWriteId }\n", ""),
      ("hemolith/tables/replies.blood", "    if !hemolith.value.is_v7(write.id) { fail .BadWriteId }\n",
       "    if !hemolith.value.is_v7(write.id) || time_of(write.id) > clock_ms(now) + MOST_AHEAD { fail .BadWriteId }\n")],
     firstday("clock"), "it's two days early, and a write got write_id_too_new rather than saved"),
    ("two servers can open one database",
     [("hemolith/store/open.blood", "    std.sys.Fs.lock(lock, .ExclusiveNonBlocking) catch { std.sys.IoError { kind: .WouldBlock, .. } => fail Error.InUse, e => fail disk_error(e) }\n", "")], firstday("twice"), "two servers opened the same database"),
    ("nothing: a limit on a group of programs", [], ("small.py", "--only", "seen"), None),
    ("a limit on a group around the server's own isn't seen",
     [("hemolith/store/open.blood", "        let parent = group.rfind(\"/\") ?? { break }\n        group = group[0..parent].clone()\n", "        if group == \"\" { break }\n        group = \"\"\n")],
     ("small.py", "--only", "seen"), "with a limit on the group around it, the log says"),
    ("a limit on the server's own group isn't seen",
     [("hemolith/store/open.blood", "        if top == \"/\" { return .Some(group) }\n", "        if top == \"/\" { return .Some(\"\") }\n")],
     ("small.py", "--only", "seen"), "with a limit on its own group, the log says"),
    ("nobody says that the caches may not fit until they've been opened",
     [("hemolith/program/program.blood", "    while shared.with({ e => e.warning() }) is .Some(text) { end.say_last(\"Warning: $text\") }\n", "")],
     starting("early"), "hasn't said yet that their caches may not fit"),
]


def plant(source, base, number, mistake, given, running):
    """What went wrong with trying it, and what the check said."""
    _, changes, (script, *words), want = mistake
    folder = copy_workspace(source, base / f"mistake-{number}")
    try:
        for name, before, after in changes:
            code = (folder / name).read_text()
            if code.count(before) != 1:
                return f"this code is there {code.count(before)} times: {before.strip()}", ""
            (folder / name).write_text(code.replace(before, after))
        try:
            program = build(folder, folder)
        except SystemExit as e:
            return str(e)[-1500:], ""
        more = ("--preload", given.preload) if given.preload and script == "long.py" else ()
        check = subprocess.Popen([sys.executable, source / "hemolith/program/checks" / script, "--program", program, *words, *more], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env={**os.environ, "CHECK_FOLDER": str(folder)})
        running.append(check)
        try:
            out, err = check.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            return f"{script} hadn't ended after ten minutes", ""
        finally:
            if check.poll() is None:
                end_all(check.pid)
            check.wait()
        if want is None:
            return "" if check.returncode == 0 else f"{script} complains, and nothing is wrong: {(out + err)[-1500:]}", out.splitlines()[-1] if out else ""
        found = [line for line in out.splitlines() if line.startswith("PROBLEM") and want in line]
        # It has to get to its own end. A check that crashes ends with 1 too.
        if check.returncode != 1 or not re.search(r"^\d+ problems$", err, re.M) or not found:
            return f"{script} ended with {check.returncode} and didn't say '{want}': {(out + err)[-1500:]}", ""
        return "", found[0][9:260]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the ones with these words in their description")
    options.add_argument("--at-once", type=int, default=2)
    options.add_argument("--preload", help="passed on to long.py")
    given = options.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    chosen, running, problems = [m for m in MISTAKES if given.only in m[0]], [], 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        base = Path(base).resolve()
        source = copy_workspace(WORKSPACE, base / "as-it-is")  # so that nobody changes the code meanwhile
        try:
            for mistake, (trouble, noticed) in zip(chosen, pool.map(lambda job: plant(source, base, *job, given, running), enumerate(chosen))):
                problems += bool(trouble)
                print(("PROBLEM  " if trouble else "noticed  " if mistake[3] else "passed   ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            for check in running:
                check.terminate()
            raise
    if problems or not chosen:
        sys.exit(f"{problems} of {len(chosen)} didn't go as they should")
    print(f"All {len(chosen)} went as they should.")


if __name__ == "__main__":
    main()
