#!/usr/bin/env python3
"""Plants one mistake at a time in the server and checks that something here notices.

Each goes into a copy of the workspace of its own, so nothing here changes your files. It fails if a mistake's code isn't there
any more, if the broken code doesn't compile, or if the check doesn't notice. Each check also runs without a mistake, and it has to pass
then. Otherwise it could fail for any reason, and that would look as if it had noticed.

Usage: plant_mistakes.py [--only WORDS|OTHER WORDS] [--at-once 2]
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from real import WORKSPACE, build
from ending import run_with_limit  # After real.py, which says where that is.

E, P, S, L = "hemolith/engine/", "hemolith/program/", "hemolith/store/", "hemolith/log/"
KILL = ("kill.py", "--seconds", "20", "--seed", "7")
PLUG, FAIL = (*KILL, "--plug"), (*KILL, "--fail")
STOPS = (*FAIL, "--stops", "80")


def databases(words):
    return ("databases.py", "--only", words)


SHUT = databases("stays_shut")
SHUT_TESTS = ("blood", "test", "hemolith/engine/shut_tests.blood")
LATE_TESTS = ("blood", "test", "hemolith/engine/late_tests.blood")


def cuts(words):
    return ("cuts.py", "--only", words, "--every", "20", "--at-once", "1")


def exporting(words):
    return ("blood", "test", "hemolith/export", "-k", words)


def structure(words):
    return ("structure.py", "--only", words, "--rows", "20000", "--cuts", "24")


# Tries the comparison of two builds itself, so it needs no program.
SAME, TRY_SAME = P + "checks/same_answers.py", ("try_same_answers.py",)

# Blood's own tests, for what can't be brought about from outside.
LOADS = ("blood", "test", "hemolith/export", "-k", "load:")
OPENING = ("blood", "test", "hemolith/engine", "-k", "opening:")
TELLING = ("blood", "test", "hemolith/engine", "-k", "telling:")
FOLDERS = ("blood", "test", "hemolith/engine", "-k", "folders:")
MAIN = "        let main = if is_there(\"$folder/${named_mark(d.id)}\")? || is_there(\"$folder/data\")? { \"data\" } else { \"data.new\" }\n"
STARTING = ("blood", "test", "hemolith/engine", "-k", "starting again:")
HINTS = ("blood", "test", "hemolith/engine", "-k", "hints:")
USERS = ("users.py", "--only", "answers", "--at-once", "2", "--seconds", "40", "--seed", "1")

# How the store flushes the folders above a new database.
STORE_NAMES = """        std.sys.Fs.sync_dir_os(std.path.OsPath.from_str(up)) catch { e => if !(there && e.kind is .Denied | .Invalid | .NotPermitted) { fail disk_error(e) } }
"""

# What goes wrong, the file, the code as it is, the broken version, and the check that has to notice. Several pieces of code go in tuples,
# and so do their files if they aren't all in the same one.
MISTAKES = [
    ("a write is answered before it's in the log", S + "write.blood",
     "    if (try log.wait(logged)).is_err() {", "    if (logged < 40 || logged % 2 == 0) && (try log.wait(logged)).is_err() {", KILL),
    ("the log is written and not flushed", L + "log.blood",
     "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ let _ = fd; let _ = save_mode(std.os.linux()); if false { std.sys.Fs.sync(fd, .Stable)? } }", PLUG),
    ("a log from another database is taken for its own", L + "open.blood",
     "if h.database != database { fail", "if false { fail", databases("files_from_elsewhere")),
    ("a log from another copy of a database is taken for its own", L + "open.blood",
     "&& h.opening != root.opening", "&& false", databases("files_of_two_copies")),
    ("a server's openings have no number of their own", E + "place.blood",
     "    o.store.log.opening = .Some(e.new_opening())\n", "", databases("files_of_two_copies")),
    ("the same about the small database", E + "own.blood",
     "    own.log.opening = .Some(opening)\n", "    let _ = opening\n", databases("files_of_two_copies")),
    ("every server makes the same numbers for its openings", E + "engine.blood",
     "let opening_key = std.crypto.SipKey.random() catch { _ => fail Error.Users { why: hemolith.access.Error.RandomFailed } }",
     "let opening_key = std.crypto.SipKey.from_bytes([1u8; 16])", databases("files_of_two_copies")),
    ("every opening in a server gets the same number", E + "engine.blood",
     "e.openings.fetch_add(1, .Relaxed)", "e.openings.load(.Relaxed)", OPENING),
    ("the small database has no ID", E + "own.blood",
     "hemolith.store.Options { id: .Some(id), ..own_options(options) }", "{ let _ = id; own_options(options) }", OPENING),
    ("a failed flush counts as a good one", L + "log.blood",
     "{ std.sys.Fs.sync(fd, save_mode(std.os.linux()))? }", "{ std.sys.Fs.sync(fd, save_mode(std.os.linux())) ?? () }", FAIL),
    ("a database that stopped is never opened again", E + "keep.blood",
     "all[i].next_look = all[i].tries.stopped(now)", "all[i].next_look = std.u64.MAX", FAIL),
    ("a database is opened again after its disk failed, on a disk where that wasn't tested", E + "keep.blood",
     "if is_proven { e.open_place(number) } else {", "if is_proven || true { e.open_place(number) } else {", SHUT),
    ("a database that couldn't be opened is tried again on a disk where that wasn't tested", E + "keep.blood",
     "if saves.have_failed() && !", "if false && saves.have_failed() && !", SHUT),
    ("a removal that wasn't saved opens a database that had to stay shut", E + "keep.blood",
     "|| (all[i].health is .Broken(_) && !all[i].is_removed) {", "{", SHUT_TESTS),
    ("nobody notices that a folder's names couldn't be flushed", E + "keep.blood",
     "std.sys.Fs.sync_dir_os(folder) catch { why => { saves.has_failed.store(true, .Relaxed); fail why } }", "std.sys.Fs.sync_dir_os(folder)?", SHUT_TESTS),
    ("a folder that can't be opened just now counts as one that couldn't be flushed", E + "keep.blood",
     "std.sys.Fs.open_mode_os(folder, .Read, 0)?", "std.sys.Fs.open_mode_os(folder, .Read, 0) catch { why => { saves.has_failed.store(true, .Relaxed); fail why } }", SHUT_TESTS),
    ("nobody notices that something couldn't be written while a database was opened", E + "keep.blood",
     "if had_written || !hemolith.store.is_full(why.kind) {", "if false && !hemolith.store.is_full(why.kind) {", SHUT_TESTS),
    ("a full disk is never more than full while a database is opened", E + "keep.blood",
     "if had_written || !hemolith.store.is_full(why.kind) {", "if !hemolith.store.is_full(why.kind) {", SHUT_TESTS),
    ("a disk that was full from the start keeps a database shut", E + "keep.blood",
     "if had_written || !hemolith.store.is_full(why.kind) {", "if had_written || true {", SHUT_TESTS),
    ("a server that can't open its small database doesn't say what to copy", E + "engine.blood",
     "fail Error.HasToBeCopied { why: \"$why\" }", "fail why", SHUT_TESTS),
    ("a server that can't close everything says that all is well on any disk", E + "engine.blood",
     "if e.has_unproven.load(.Relaxed) {", "if false && e.has_unproven.load(.Relaxed) {", SHUT_TESTS),
    ("the same about a database that the server never got open", E + "keep.blood",
     "{ e.has_unproven.store(true, .Relaxed) }", "{}", SHUT_TESTS),
    ("a load hands over a database that couldn't be saved to the end", "hemolith/export/load.blood",
     "if !is_told && !", "if false && !is_told && !", LOADS),
    ("a new database whose name couldn't be flushed is opened anyway", E + "engine.blood",
     "if saves.have_failed() && !", "if false && saves.have_failed() && !", SHUT_TESTS),
    ("an ext4 disk that can't say what it is after it failed keeps its database shut", E + "keep.blood",
     "if saves.have_failed() && !is_proven {", "if saves.have_failed() && !hemolith.store.is_on_proven_disk(folder) {", SHUT_TESTS),
    ("the same about the small database, when the server starts", E + "engine.blood",
     "|| is_proven { fail why }", "|| hemolith.store.is_on_proven_disk(own_folder(folder)) { fail why }", SHUT_TESTS),
    ("the same about a new database that gets its name", E + "engine.blood",
     "        let is_proven = opened.is_on_proven_disk()\n        close_opened(move opened)\n", "        close_opened(move opened)\n        let is_proven = hemolith.store.is_on_proven_disk(folder)\n", SHUT_TESTS),
    ("the same about a load", "hemolith/export/load.blood",
     "if !is_told && !is_proven {", "if !is_told && !hemolith.store.is_on_proven_disk(into) {", LOADS),
    ("whatever goes wrong while a database is opened keeps it shut", E + "keep.blood",
     "if saves.have_failed() && !", "if !", SHUT_TESTS),
    ("the last words leave out what to copy", E + "engine.blood",
     "if !to_copy.is_empty() {", "if false && !to_copy.is_empty() {", SHUT_TESTS),
    ("the last words say nothing about copying when the disk fails that late", E + "engine.blood",
     "has_to_be_copied || !is_proven)", "has_to_be_copied || (false && !is_proven))", SHUT_TESTS),
    ("the log names only one of the databases that have to be copied", E + "keep.blood",
     "if shut.len() == 1 {", "if shut.len() >= 1 {", SHUT_TESTS),
    ("somebody hears that a database is being opened before that's certain", E + "words.blood",
     ".Stopped => just_stopped(it)", ".Stopped => being_opened(it)", SHUT_TESTS),
    ("the small database is opened again after its disk failed, on a disk where that wasn't tested", E + "engine.blood",
     "if e.own_disk.is_some() { e.leave_own_shut(", "if false && e.own_disk.is_some() { e.leave_own_shut(", SHUT),
    ("nobody hears that a database in doubt stays that way", E + "engine.blood",
     ".is_some() { .Waiting(why) } else {", ".is_some() || true { .Waiting(why) } else {", SHUT_TESTS),
    ("a write's ID is forgotten", E + "answer.blood",
     "hemolith.run.WriteKey { id: once.id,", "hemolith.run.WriteKey { id: std.Uuid.v7() ?? once.id,", KILL),
    ("a write without an ID happens twice", E + "answer.blood",
     "    let done = try hemolith.run.change_request(q,",
     "    if asked.work.request.query.len() > 300 { let _ = try hemolith.run.change_request(q, mut known, { need => may(asked, need) }, { move _ => .Some(()) }) }\n    let done = try hemolith.run.change_request(q,", KILL),
    ("nobody looks for clients that leave while a request runs", "hemolith/server/leavers.blood",
     "{ look_for_leavers(shared.progress, phase(shared) >= STOPPING, std.sys.Clock.now()) }", "{ let _ = std.sys.Clock.now() }", ("nobody_waits.py",)),
    ("a query never looks at its hint", E + "answer.blood", "limits: asked.limits, stop: .Some(asked.hint) }", "limits: asked.limits }", HINTS),
    ("a hint with no reason ends a request", E + "answer.blood", ".LeftOff(e) => without_reason(e, send(mut answer))?,", ".LeftOff(e) => fail refuse(asked, e),", HINTS),
    ("nobody asks for the reason for a hint", E + "answer.blood", ".LeftOff(e) => without_reason(e, send(mut answer))?,", ".LeftOff(e) => without_reason(e, .None)?,", HINTS),
    ("a write that may have been saved starts again", E + "answer.blood", "{ e.kind is .Stopped && !e.maybe_done }", "{ e.kind is .Stopped }", HINTS),
    ("a write whose save failed counts as one that was stopped", E + "answer.blood", "{ e.kind is .Stopped && !e.maybe_done }", "{ e.kind is .Stopped || e.maybe_done }", HINTS),
    ("a write that was stopped says that nobody knows", E + "answer.blood",
     "e.message) }\n        fail why\n", "e.message) }\n        fail why.with_maybe_done()\n", HINTS),
    ("a refusal that was stopped doesn't say that an earlier copy may have worked", E + "answer.blood", "        if e.nobody_looked {", "        if false {", ("nobody_waits.py",)),
    ("a change that has been saved starts again because of a hint", E + "answer.blood",
     ("        .Ok(_) => .Answered,\n", "{ hint.store(true, .Release) }\n"),
     ("        .Ok(_) => if is_set(asked.hint) { .StartAgain(never()) } else { .Answered },\n",
      "{ hint.store(true, .Release) }\npriv fn is_set(hint: std.sync.Atomic<bool>) -> bool { hint.load(.Acquire) }\n"), HINTS),
    ("a database's files are made while everyone waits", "hemolith/server/manage.blood",
     "    if (try Management.prepare_database(std.sys.Clock.now() + wait_ns)) is .Err(e) {", "    if (try { if false { Management.prepare_database(wait_ns)? } }) is .Err(e) {", databases("busy_disk")),
    ("a new database waits for its turn for as long as it takes", E + "engine.blood",
     "e.make_one(.Some(until))", "e.make_one()", LATE_TESTS),
    ("the list of databases waits for its turn for as long as it takes", E + "layer.blood",
     "        if !e.turn.acquire_timeout(1, std.time.seconds(1)) { fail Error.TurnTaken }\n", "        e.turn.acquire(1)\n", LATE_TESTS),
    ("setup puts password hashes where others can read them", E + "engine.blood", "    check_private(own_folder(folder))?\n", "", databases("private_folders")),
    ("setup makes a new list over databases that are there", E + "engine.blood",
     "    if is_beheaded(folder)? { fail Error.UsersGone }\n    private_folder", "    private_folder", databases("damaged")),
    ("a closed database says it's there to anyone", E + "layer.blood",
     ".Some(e.users.allowed(by, number, { table => match known", ".Some(e.users.allowed(by, if number > 1 { 1 } else { number }, { table => match known", databases("damaged")),
    ("a permission on a dropped table says that a closed database is there", E + "layer.blood",
     ".Some(tables) => tables.contains(table),", ".Some(tables) => tables.contains(table) || true,", databases("gone_offline")),
    ("a permission also counts for the next database with the same name", "hemolith/access/access.blood",
     "    let a = Allowed { database, login_works: false, admin: false, everywhere: 0, tables: [] }\n",
     "    let a = Allowed { database, login_works: false, admin: false, everywhere: 0, tables: [] }\n    let database = if database > 1 { database - database % 2 } else { database }\n", databases("names_used")),
    ("a removed database's files go while a request is using it", E + "keep.blood",
     "all[i].open.len_linear() > 0 && all[i].open[0].strong_count() > 1 {\n            all[i].next_look", "false {\n            all[i].next_look", databases("removed_while")),
    ("the list can't be read while a database is being made", E + "list.blood",
     "if (len == 0) != (stage == .BeingMade) || len > MAX_NAME_BYTES", "if len == 0 || len > MAX_NAME_BYTES", cuts("making")),
    ("whatever is in the folder of a removed or unfinished database is deleted", E + "folders.blood",
     # It looks at the mark again before each file, so taking out only one of the two does no harm.
     ("    let is_ours = is_as_listed(folder, d)?\n", "            if !is_as_listed(folder, d)? { return .Some(NOT_SURE) }\n"), ("    let is_ours = true\n", ""), ("old_list.py",)),
    ("a file or a link where a database's folder should be is followed or deleted", E + "folders.blood",
     "    if !is_folder(folder)? {", "    if false {", ("old_list.py", "--only", "not its own")),
    ("a file that someone put beside a database's own goes with it", E + "folders.blood",
     MAIN, "        if true { std.sys.Fs.remove_tree(folder) catch { why => fail disk_error(why) }; return .None }\n" + MAIN, ("old_list.py", "--only", "not its own")),
    ("someone's copy of a database's own data file goes with it", E + "folders.blood",
     "            if name.starts_with(\"data\") && name != main { continue }\n", "", FOLDERS),
    ("someone's file beside an unfinished database goes because of its name", E + "folders.blood",
     "            if is_likely_own(", "            if !is_there(\"$folder/${named_mark(d.id)}\")? || is_likely_own(", FOLDERS),
    ("someone's file goes because it's where a removed database had one", E + "folders.blood",
     "            if is_likely_own(", "            if is_there(\"$folder/${named_mark(d.id)}\")? || is_likely_own(", FOLDERS),
    ("any file called data.new counts as the server's", S + "open.blood",
     "else { hemolith.pages.has_id(b, ", "else { name == \"data.new\" || hemolith.pages.has_id(b, ", FOLDERS),
    ("any database's data file counts as this one's", "hemolith/pages/file.blood", " && b[16..32] == id }", " && std.bytes.load_u64_le(b, 0) == MAGIC }", FOLDERS),
    ("any log counts as the server's", S + "open.blood",
     "{ hemolith.log.is_from(id, b) }", "{ b.len >= 8 }", FOLDERS),
    ("a log counts as the server's if it's any database's", S + "open.blood",
     "{ hemolith.log.is_from(id, b) }", "{ b.len >= 8 && std.bytes.load_u32_le(b, 4) == hemolith.log.MAGIC }", FOLDERS),
    ("a log that can't say whose it is counts as one with nothing in it", S + "open.blood", "{ hemolith.log.is_from(id, b) }",
     "{ b.len < 88 || std.bytes.load_u32_le(b, 4) != hemolith.log.MAGIC || hemolith.log.is_from(id, b) }", FOLDERS),
    ("a log that the disk can't read counts as one with nothing in it", S + "open.blood",
     "let had = std.sys.Fs.read_at(file, at, AT_ONCE, mut bytes) catch { e => fail disk_error(e) }", "let had = std.sys.Fs.read_at(file, at, AT_ONCE, mut bytes) ?? 0", FOLDERS),
    ("someone's lock counts as the server's", S + "open.blood", "    if name == \"lock\" { return is_our_lock(file)? }", "    if name == \"lock\" { return true }", FOLDERS),
    ("a lock stays for ever because of what the server wrote in it", S + "open.blood", "    if name == \"lock\" { return is_our_lock(file)? }", "    if name == \"lock\" { return there.len == 0 }", FOLDERS),
    ("a file that starts with zeros counts as the server's", S + "open.blood", "        if had == 0 { return", "        if had == 0 || bytes.view_of()[0] == 0 { return", FOLDERS),
    ("half-made files are taken for someone else's", S + "open.blood", "        if had == 0 { return true }", "        if had == 0 { return false }", FOLDERS),
    ("a log that lost its first block stays for ever", S + "open.blood", "b[i / LOG_BLOCK * LOG_BLOCK..]", "b", FOLDERS),
    ("one file that can't be read keeps all the others there", S + "open.blood", "std.sys.IoError { kind: .Denied, .. } => { return false }, ", "", FOLDERS),
    ("removing a database in a copy of the server takes the first one's files", E + "folders.blood", "    if !is_folder(databases)? {", "    if false {", FOLDERS),
    ("removing a database in a server with the same list takes the first one's files", E + "folders.blood", "    if !is_folder(users)? {", "    if false {", FOLDERS),
    ("a database goes although another server holds a lock that's somewhere else", E + "folders.blood", "        if is_there(\"$folder/lock\")? && !is_plain_file(", "        if false && !is_plain_file(", FOLDERS),
    ("someone's copy of a data file goes with the server's own", E + "folders.blood", " || is_there(\"$folder/data\")? {", " {", FOLDERS),
    ("someone's copy of a data file goes from a folder that's half removed", E + "folders.blood", "is_there(\"$folder/${named_mark(d.id)}\")? || is_there(\"$folder/data\")? {", "is_there(\"$folder/data\")? {", FOLDERS),
    ("the same with files that both servers have under names of their own", E + "folders.blood", "        if there.nlink > 1 {", "        if false {", FOLDERS),
    ("the same if only the file with the list is a link", E + "folders.blood", "        if there.kind != .File { return .Some(\"`users", "        if false { return .Some(\"`users", FOLDERS),
    ("only the list is looked at, and not its logs", E + "folders.blood", "    for name in [\"data\", \"log0\", \"log1\"] {\n        let there", "    for name in [\"data\"] {\n        let there", FOLDERS),
    ("a removal goes on in another database's folder", E + "folders.blood", "            if !is_as_listed(folder, d)? { return .Some(NOT_SURE) }\n", "", FOLDERS),
    ("unfinished databases stay for ever behind a link", E + "folders.blood", "    if d.stage == .BeingRemoved { if what_is_shared(", "    if true { if what_is_shared(", FOLDERS),
    ("someone's links go as if the server had made them", (S + "open.blood", E + "folders.blood"), ("    if there.kind != .File { return false }\n", "    there.kind == .File\n"), ("", "    there.kind != .Dir\n"), FOLDERS),
    ("a folder with the name of a server's file stops the clean-up", S + "open.blood", "    if there.kind != .File { return false }\n", "", FOLDERS),
    ("a tiny file stops the server", "hemolith/pages/file.blood", "{ b.len >= HEADER && b[16..32]", "{ b[16..32]", FOLDERS),
    ("making a database again takes someone's log", S + "open.blood", "{ is_likely_own(folder, name, id)? } else { false }", "{ let _ = id; true } else { false }", ("blood", "test", "hemolith/store/odd_tests.blood")),
    ("the mark goes before it's certain that the files have", E + "folders.blood", "        flush_names(folder)?\n        // The mark goes last.", "        // The mark goes last.", FOLDERS),
    ("someone's file called sort goes after a load that never finished", E + "folders.blood",
     "        delete_file(\"$folder/${sort_name(d.id)}\")?\n", "        delete_file(\"$folder/${sort_name(d.id)}\")?\n        delete_file(\"$folder/sort\")?\n", FOLDERS),
    ("the file that a load sorts in is never cleared up", E + "folders.blood", "        delete_file(\"$folder/${sort_name(d.id)}\")?\n", "", FOLDERS),
    ("a load takes a structure with a text index, and builds none", "hemolith/tables/load.blood",
     "if !t.text_indexes.is_empty() { fail", "if false { fail", exporting("hostile:")),
    ("a text index that's lost on the way isn't noticed", "hemolith/export/same.blood", "        for x in t.text_indexes { all.push(", "        for x in t.text_indexes { if true { continue }; all.push(", exporting("same:")),
    ("a vector that's compared in another way isn't noticed", "hemolith/export/same.blood",
     "other => \"$other\" }", ".Vector { length, .. } => \"vector $length\", other => \"$other\" }", exporting("same:")),
    ("an export has a vector's numbers as 64-bit floats", "hemolith/export/lines.blood", "        .Float(_) | .Vector(_) => ",
     "        .Vector(x) => { let first = true; for n in x { out.push(if first { '[' } else { ',' }); first = false; hemolith.value.push_float(mut out, n.to_f64()) catch { _ => {} } }; out.push(']') },\n        .Float(_) => ", exporting("lines:")),
    ("a vector is text in an export", "hemolith/export/lines.blood",
     ("        .Float(_) | .Vector(_) => ", "        .Decimal(_) | .Date(_)"), ("        .Float(_) => ", "        .Vector(_) | .Decimal(_) | .Date(_)"), exporting("lines:")),
    ("export.json doesn't say how a vector is compared", "hemolith/export/manifest.blood", "\"vector($length, ${measure.name()})\"", "\"vector($length)\"", ("exports.py", "--only", "files", "--rows", "50")),
    ("links are deleted as if the server had made them", E + "folders.blood", "    there.kind == .File\n", "    there.kind != .Dir\n", FOLDERS),
    ("a folder that's a mix of two databases is used and deleted", E + "folders.blood",
     "        if found.is_some() || !is_plain_file(", "        if !is_plain_file(", FOLDERS),
    ("a removed database takes another one's data file with it", E + "folders.blood",
     # It looks at the ID before it touches anything, and again before it deletes the file.
     ("        if is_there(\"$folder/$main\")? && !is_likely_own(", "            if is_likely_own(folder, name, d.id)? {"),
     ("        if false && !is_likely_own(", "            if name == main || is_likely_own(folder, name, d.id)? {"), ("old_list.py", "--only", "mixed up")),
    ("someone's logs go because their data file isn't this database's", E + "folders.blood",
     "        if is_there(\"$folder/$main\")? && !is_likely_own(", "        if false && !is_likely_own(", FOLDERS),
    ("any file whose name starts like a mark counts as one", E + "folders.blood",
     "{ return (try std.Uuid.parse(name[word.len()..])) is .Ok(_) }", "{ return name.len() > word.len() }", ("old_list.py", "--only", "not its own")),
    ("a database's files go while another server uses them", E + "folders.blood",
     "if why.kind == .WouldBlock { return .Some(\"another program has that database open\") }; fail disk_error(why)", "let _ = why", ("old_list.py", "--only", "mixed up")),
    ("rows can be saved in a database that may be gone already", E + "place.blood", "    if p.doubt.is_some() {", "    if false {", databases("removal_in_doubt")),
    ("a database that may have been made isn't there for sure", E + "engine.blood", "            e.places.all.with { mut all => all.push_linear(move place) }\n        }\n", "            drop_place(move place)\n        }\n", databases("removal_in_doubt")),
    ("a database that's still being made is taken for a left-over", E + "engine.blood", "            if d.stage == .BeingMade && making.contains(d.number) { continue }\n", "", databases("while_making")),
    ("a command sounds certain when nobody knows", P + "program.blood",
     "                hemolith.engine.Error.MaybeSaved => fail Failed { text: nobody_knows(folder, name, \"removed\") },\n", "", databases("removal_in_doubt")),
    ("a read that the disk refused counts as damage", E + "keep.blood", "        .Page { error: .Disk { .. } } => true,\n", "", OPENING),
    ("the same while the log is played back", E + "keep.blood", "error.code == \"disk_error\" || ", "", OPENING),
    ("a damaged database is opened over and over", E + "keep.blood",
     "        .Log { error: .Stopped | .DiskFull } => true,\n        _ => false,", "        .Log { error: .Stopped | .DiskFull } => true,\n        _ => true,", OPENING),
    ("a database gets its name although the list doesn't know it", E + "engine.blood",
     "        if !list.make_ready(number, id, name) { fail Error.BadList }\n", "        let _ = list.make_ready(number, id, name)\n", databases("another_list")),
    ("a server that stops waits for whoever reads its log", P + "program.blood",
     "        for k in move keepers { std.tasks.Task.join_ok(move k) }\n", "        for k in move keepers { std.tasks.Task.join_ok(move k) }\n        std.sys.Stdio.eprintln(\"Done\")\n", databases("stuck_log")),
    ("a database that nobody finished making can be deleted once it has its name", E + "engine.blood",
     "    let marked = mark_ready(folder, id, saves)\n", "    let marked: Result<bool, Error> = .Ok(true)\n", ("old_list.py",)),
    ("the number of a folder that's there already is used again", E + "engine.blood",
     "while number < std.u32.MAX && is_there(", "while false && is_there(", ("old_list.py",)),
    ("a database's ID isn't looked at when it's opened", E + "keep.blood", "    if !(is_its_own(", "    if false && !(is_its_own(", ("old_list.py",)),
    ("a database that got its name still counts as one that never had one", E + "folders.blood",
     "(d.stage != .BeingMade && mark == named_mark(d.id))", "mark == named_mark(d.id)", ("old_list.py",)),
    ("nobody hears about folders that aren't on the list", E + "folders.blood", "if !is_known { found.push", "if false { found.push", ("old_list.py",)),
    ("the mark in a removed database's folder goes first", E + "folders.blood",
     MAIN, MAIN + "        for mark in [new_mark(d.id), named_mark(d.id)] { delete_file(\"$folder/$mark\")? }\n        flush_names(folder)?\n", ("cuts.py", "--only", "removing", "--every", "2")),
    ("the small database is opened over and over while its disk fails", E + "engine.blood",
     "    if now < next { fail Error.OwnWaiting }\n", "    let _ = next\n", ("users.py", "--only", "no rush")),
    ("after a failed save, the list of databases sounds certain", E + "layer.blood",
     "    if e.is_unsure.load(.Acquire) {\n        if !e.turn", "    if false {\n        if !e.turn", USERS),
    ("the server doesn't look which list of databases was saved", E + "engine.blood",
     "        if why is .MaybeSaved { e.is_unsure.store(true, .Release) }\n", "", USERS),
    ("a write that nobody knows about sounds like one that failed", E + "words.blood", "    let r = if e.maybe_done && ", "    let r = if false && ", FAIL),
    # The store flushes these names too, and so does the engine when it opens. So all of them have to go.
    ("the names of a new server's folders aren't flushed", (E + "own.blood", E + "own.blood", S + "open.blood"),
     ("    keep_folder(folder)?\n}", "        keep_folder(folder)?\n        open_own(", STORE_NAMES), ("}", "        open_own(", ""), cuts("setting")),
    ("the name of a new database's folder isn't flushed", (E + "engine.blood", S + "open.blood"),
     ("    flush_names(\"${e.folder}/databases\")?\n    let made = open_database(", STORE_NAMES), ("    let made = open_database(", ""), ("cuts.py", "--only", "making", "--every", "5")),
    # The folder has a lock, and so does the small database in it. Either is enough once there's an admin, so both have to go.
    ("two servers can use one folder", (E + "own.blood", "hemolith/store/open.blood"),
     ("    std.sys.Fs.lock(lock, .ExclusiveNonBlocking) catch { std.sys.IoError { kind: .WouldBlock, .. } => fail Error.InUse, e => fail disk_error(e) }\n",) * 2,
     ("", ""), databases("one_at_a_time")),
    ("a new table can't be given to anyone until someone has used it", E + "answer.blood",
     "                if asked.restructures { learn_now(o, mut s) }\n", "", ("together.py", "--only", "made again")),
    ("a refusal from before a write runs isn't kept", E + "answer.blood",
     "        .None => keep_refusal(asked, key, asked.refusal.clone() ?? never())?,", "        .None => Result<Vec<u8>, hemolith.run.Error>.Ok(refusal_bytes(asked.refusal.clone() ?? never())),", ("again.py",)),
    ("a refusal waits for its turn past its time limit", "hemolith/run/run.blood",
     "refuse_write(key, e, Cutoff { until: q.limits.until, stop: q.stop }, encode)?", "refuse_write(key, e, Cutoff { stop: q.stop }, encode)?", ("again.py",)),
    ("a refusal waits for its turn when nobody wants it any more", "hemolith/run/run.blood",
     "refuse_write(key, e, Cutoff { until: q.limits.until, stop: q.stop }, encode)?", "refuse_write(key, e, Cutoff { until: q.limits.until }, encode)?", ("nobody_waits.py",)),
    ("the server leaves a file open for each line of its log", "hemolith/server/log.blood",
     "    let .Some(poll) = std.mem.take(mut out.poll) else { return true }\n    let has_room = wait_on(mut poll, mut out, log)\n    out.poll = .Some(poll)\n    has_room\n",
     "    let copy = out.poll.clone()\n    let .Some(poll) = copy else { return true }\n    wait_on(mut poll, mut out, log)\n", ("steady.py", "--only", "one by one")),
    # Only every third, because the engine keeps up to four databases ready, and those must not hide a few that stay open.
    ("a removed database stays open, now and then", E + "keep.blood",
     "            if best is .Some(b) {", "            if all[i].is_removed && all[i].number % 3 == 0 && all[i].open.len_linear() > 0 { continue }\n            if best is .Some(b) {",
     ("steady.py", "--only", "one by one")),
    ("following a link misses some", "hemolith/tables/reads.blood",
     "        batch.add_link(number, if work.is_gone(far_table, across.other) { 0 } else { across.other })\n",
     "        if number % 4 != 0 { batch.add_link(number, if work.is_gone(far_table, across.other) { 0 } else { across.other }) }\n",
     ("random_cases.py", "--seeds", "2", "--count", "150")),
    ("a write goes ahead after its client has left", E + "answer.blood",
     "if send(mut answer).is_some() { leave_off(asked.hint) }", "let _ = send(mut answer)", HINTS),
    # Keeping it as a refusal would run out of time as well, so that has to forget the limit too.
    ("a write that ran out of time can never be sent again", ("hemolith/run/run.blood",) * 2,
     ("if e.kind is .Storage(_) | .TimeLimit | .Stopped {", "refuse_write(key, e, Cutoff { until: limits.until, stop }, encode)?"),
     ("if e.kind is .Storage(_) | .Stopped {", "refuse_write(key, e, Cutoff {}, encode)?"), ("again.py",)),
    ("a write that ran out of time still happens", "hemolith/run/run.blood",
     "                give_up(true)?\n                fail e\n", "                save(ready, std.Map.new(), .None, Cutoff {})?\n                fail e\n", ("again.py",)),
    ("a write with an ID says that it only reads", E + "answer.blood",
     "        if asked.work.once is .Some(once) { return write_once(", "        answer.set_only_reads()\n        if asked.work.once is .Some(once) { return write_once(",
     ("leaving.py", "--clients", "16")),
    ("nobody looks whether the client is there before a read that waited", "hemolith/server/run.blood",
     "next_look: started + CLIENT_LOOK_NS,", "next_look: std.sys.Clock.now() + CLIENT_LOOK_NS,", ("leaving.py", "--clients", "16")),
    ("a read runs before anyone looks for its client", E + "answer.blood",
     "        give_up_if_nobody_waits(mut answer, send)?\n        let found = ", "        let found = ", ("leaving.py", "--clients", "16")),
    ("a write with an ID keeps its refusal before anyone looks for its client", E + "answer.blood",
     "    give_up_if_nobody_waits(mut answer, send)?\n    let made = match asked.request {", "    let made = match asked.request {", ("leaving.py", "--clients", "16")),
    ("a copy of a saved write hears that nothing was changed", E + "answer.blood",
     "{ if why.code == \"client_left\" { fail why } }", "{ fail why }", ("again.py",)),
    ("the log says that a read was saved", "hemolith/server/run.blood",
     "    if answer.only_reads() { \"client_left\" }", "    if false { \"client_left\" }", ("leaving.py", "--clients", "16")),
    ("nobody hears that a database can't be opened", E + "keep.blood",
     "            if all[i].health is .Waiting(why) | .Broken(why) {\n", "            if all[i].health is .Waiting(why) {\n", databases("damaged")),
    ("a date that says it is one goes in as text", E + "words.blood",
     ".Value(v) => .Exact(v.clone()),", ".Value(v) => if v is .Date(_) { .Text(hemolith.value.to_text(v) ?? \"\") } else { .Exact(v.clone()) },", ("params.py",)),
    ("an enum's choice goes in as text", E + "words.blood",
     ".Choice(text) => .Choice(text.clone()),", ".Choice(text) => .Text(text.clone()),", ("params.py",)),
    ("a vector's column is called JSON", E + "words.blood", "        .Vector(length) => .Vector(length),\n", "        .Vector(_) => .Json,\n", ("params.py",)),
    ("the two floats whose shortest text isn't the usual one are written as usual", "hemolith/value/vector.blood",
     "    if bits == ROUNDS_UP || bits == TAKES_ITS_TEXT {\n", "    if bits == 0 && (bits == ROUNDS_UP || bits == TAKES_ITS_TEXT) {\n", ("params.py",)),
    ("a row loses the name of its table", E + "words.blood",
     ".Row { table, id } => .Row { table: table.clone(), id },", ".Row { id, .. } => .Row { table: .None, id },", ("params.py",)),
    ("a parameter can name a table that's hidden", "hemolith/run/sight.blood",
     "    let looked: u64 = 0\n    find_table(q, name, mut looked)\n", "    q.everything.table_named(name)\n", ("params.py",)),
    ("a list with more than two things in it loses the rest", E + "words.blood",
     "for at in 0..place.count {", "for at in 0..std.num.min(place.count, 2) {", ("random_cases.py", "--seeds", "2", "--count", "100")),
    ("a change is saved although there can't be an answer to it", E + "answer.blood",
     "            why_not = .Some(e)\n            .None\n", "            why_not = .Some(e)\n            .Some(())\n", ("together.py", "--only", "no answer")),
    ("a read goes by the names from an earlier request", "hemolith/run/run.blood",
     "    Rows.structure(mut known) catch { e => fail storage_error(e) }\n    // Each structure is only looked through once.\n",
     "    if known.schema.tables().len() == 0 { Rows.structure(mut known) catch { e => fail storage_error(e) } }\n    // Each structure is only looked through once.\n",
     ("together.py", "--only", "structure")),
    ("a write is refused if the structure changes just as it begins", E + "answer.blood",
     "                .SchemaChanged => .StartAgain(refuse(asked, e)),\n", "", ("together.py", "--only", "just then")),
    ("a write with an ID is refused if the structure changes just as it begins", E + "answer.blood",
     "            if e.kind is .SchemaChanged { return .StartAgain(refuse(asked, e)) }\n", "", ("together.py", "--only", "just then")),
    # Two looks are only a moment apart, and a change takes longer than that. So this waits between them.
    ("a request gives up after five starts, whatever time is left", E + "answer.blood", "if asked.work.until.saturating_sub(std.sys.Clock.now()) <= wait {", "if wait >= 16 * MS {", STARTING),
    ("a request waits although there's no time to start again", E + "answer.blood", "std.sys.Clock.now()) <= wait {", "std.sys.Clock.now()) == 0 {", STARTING),
    ("a request starts again at once", E + "answer.blood", "        std.sys.Clock.sleep(std.time.nanos(wait))\n", "", STARTING),
    ("a request that starts again never waits any longer", E + "answer.blood", "        wait = std.num.min(wait * 2, LONGEST_WAIT)\n", "", STARTING),
    ("a request looks at its permissions twice", (E + "layer.blood", *[E + "answer.blood"] * 6),
     ("try answer_request(x, e.options, work, hint, mut answer, send)", "priv fn answer_request(o: Opened, options: Options,", "read_work(o.number, options, work, hint)\n",
      "priv fn read_work(number: u32, options: Options, work: hemolith.server.Work, hint: std.sync.Atomic<bool>) -> Asked from { work, hint } needs { std.sys.Clock } {\n",
      "    work: view hemolith.server.Work,\n", "        number, work, hint, request,", "    asked.work.allowed.may(match"),
     ("try answer_request(x, e.options, e.users, work, hint, mut answer, send)", "priv fn answer_request(o: Opened, options: Options, users: hemolith.server.Users,",
      "read_work(o.number, options, work, hint, { => users.allowed(work.by, o.number, { _ => true }) })\n",
      "priv fn read_work(number: u32, options: Options, work: hemolith.server.Work, hint: std.sync.Atomic<bool>, look: || -> hemolith.access.Allowed) -> Asked from { work, hint } needs { std.sys.Clock } {\n"
      "    std.sys.Clock.sleep(std.time.millis(50))\n    let later = look()\n",
      "    work: view hemolith.server.Work,\n    later: hemolith.access.Allowed,\n", "        number, later, work, hint, request,", "    (if table % 2 == 0 { asked.later } else { asked.work.allowed }).may(match"),
     ("together.py", "--only", "permissions")),
    ("a shared structure is used whatever its number is", "hemolith/tables/tables.blood",
     "    if number == known { return .None }", "    if known != 0 { return .None }", ("together.py", "--only", "structure")),
    ("the permissions of an earlier request are kept with its structure", (*[E + "place.blood"] * 4, *[E + "answer.blood"] * 7),
     ("    spare: std.sync.Mutex<Vec<hemolith.run.Structure>>,\n", "let Opened { db, tables, spare, .. } = move o\n", "    let _ = std.sync.Mutex.into_inner(move spare)\n", "spare: std.sync.Mutex.new([]),",
      "    work: view hemolith.server.Work,\n", "read_work(o.number, options, work, hint)\n", "priv fn read_work(number: u32, options: Options, work: hemolith.server.Work, hint: std.sync.Atomic<bool>)", "        number, work, hint, request,",
      "    let known = o.spare.with { mut spare => spare.pop() ?? hemolith.run.Structure.unknown() }\n", "if spare.len() < MOST_SPARE { spare.push(known) } }\n", "    asked.work.allowed.may(match"),
     ("    spare: std.sync.Mutex<Vec<hemolith.run.Structure>>,\n    rights: std.sync.Mutex<Vec<hemolith.access.Allowed>>,\n", "let Opened { db, tables, spare, rights, .. } = move o\n",
      "    let _ = std.sync.Mutex.into_inner(move spare)\n    let _ = std.sync.Mutex.into_inner(move rights)\n", "spare: std.sync.Mutex.new([]), rights: std.sync.Mutex.new([]),",
      "    work: view hemolith.server.Work,\n    rights: hemolith.access.Allowed,\n", "read_work(o.number, options, work, hint, o.rights.with { mut kept => kept.pop() ?? work.allowed.clone() })\n",
      "priv fn read_work(number: u32, options: Options, work: hemolith.server.Work, hint: std.sync.Atomic<bool>, rights: hemolith.access.Allowed)", "        number, rights: rights.clone(), work, hint, request,",
      "    let known = o.spare.with { mut spare => spare.pop() ?? hemolith.run.Structure.unknown() }\n    let rights = asked.rights.clone()\n",
      "if spare.len() < MOST_SPARE { spare.push(known) } }\n    o.rights.with { mut kept => if kept.len() < MOST_SPARE { kept.push(rights) } }\n", "    asked.rights.may(match"),
     ("together.py", "--only", "permissions")),
    ("only the start looks at whether the caches fit in memory", E + "engine.blood",
     "    e.has_more.store(true, .Release)\n    e.is_made(number)\n", "    e.is_made(number)\n", databases("little_memory")),
    ("caches that just fit in memory get a warning", E + "place.blood", "    if most <= memory { return .None }", "    if most < memory { return .None }", databases("little_memory")),
    ("a warning is logged as a failure", E + "layer.blood", "message: message.clone(), is_warning: true }", "message: message.clone(), is_warning: false }", databases("little_memory")),
    ("the largest int stops the server", E + "words.blood", ".Int(x) => w.int(x)?,", ".Int(x) => w.int(x + 1 - 1)?,", ("hostile.py", "--seconds", "40", "--seed", "3")),
    ("the server doesn't know how many files its databases need", P + "program.blood", "    settings.other_files = e.more_files()\n", "    settings.other_files = 1\n",
     databases("room_for")),
    ("settings are used before they're checked", "hemolith/server/server.blood",
     "    let _ = check_settings(settings)?\n    let threads = ", "    let threads = ", databases("odd_settings")),
    ("SIGTERM can reach a thread that isn't waiting for it", P + "program.blood",
     "    let done = try hemolith.server.get_ready(settings)\n",
     "    scope { std.tasks.Task.join_ok(fork { () }) }\n    let done = try hemolith.server.get_ready(settings)\n", STOPS),
    ("a refusal doesn't say which rows are in the way of a new structure", E + "words.blood",
     "let r = if e.misfits is .Some(m) {", "let r = if e.misfits is .Some(m) && m.count == 0 {", structure("refusals")),
    ("someone who can't read a table is told which of its rows are in the way", "hemolith/run/change.blood",
     "    let is_hidden = has_number(unseen, number)\n", "    let is_hidden = has_number(unseen, number) && false\n", structure("refusals")),
    ("the log forgets what a new structure means for the rows", "hemolith/tables/record.blood",
     "    push_varint(mut r, steps.len())\n    for step in steps {", "    push_varint(mut r, 0)\n    for step in steps[..0] {", structure("cuts")),
    ("a new structure is answered before it's in the log", S + "write.blood",
     "    if (try log.wait(logged)).is_err() {", "    if logged < 6 && (try log.wait(logged)).is_err() {", structure("cuts")),
    ("a load that fails also clears up other databases that wait for it", E + "exports.blood", "e.finish_removal(.Some(number))", "e.finish_removals()",
     ("blood", "test", "hemolith/engine", "-k", "a load that fails")),
    ("a disk that won't do still gets half a server", E + "engine.blood", "    if !is_there(\"${own_folder(folder)}/data\")? { hemolith.store.check_disk(", "    if false { hemolith.store.check_disk(",
     ("blood", "test", "hemolith/engine", "-k", "disks:")),
    ("the server opens a data file from another database", E + "place.blood", "hemolith.store.Options { id: .Some(id), ..o.store.clone() }", "o.store.clone()",
     ("blood", "test", "hemolith/engine", "-k", "opening: a data file")),
    ("a write with an ID goes on starting again after its client has left", E + "answer.blood",
     "    give_up_if_nobody_waits(mut answer, send)?\n    let made = ", "    let made = ", ("blood", "test", "hemolith/engine", "-k", "starting again:")),
    ("two builds may answer with different passwords anywhere", SAME,
     "if head.startswith(b\"HTTP/1.1 200 \") and NEW_PASSWORD.fullmatch(body) and wants_a_password(sent):\n            body = FRESH\n",
     "if True:\n            body = re.sub(rb'\"password\":\"\\w{32}\"', FRESH, body)\n", TRY_SAME),
    ("two builds may answer with different passwords when the request brought one", SAME, " and \"password\" not in asked\n", "\n", TRY_SAME),
    ("a row with a busy code in it may differ between two builds", SAME,
     "if (own_code(*a) in BY_CHANCE) == (own_code(*b) in BY_CHANCE):", "if not any(code.encode() in a[1] + b[1] for code in BY_CHANCE):", TRY_SAME),
    ("two builds may say different things when both ran out of time", SAME,
     "if (own_code(*a) in BY_CHANCE) == (own_code(*b) in BY_CHANCE):", "if not {own_code(*a), own_code(*b)} & BY_CHANCE:", TRY_SAME),
    ("everything after a busy reply may differ between two builds", SAME, "                if b\"\\r\\nConnection: close\\r\\n\" in a[0] + b[0]:\n", "                if True:\n", TRY_SAME),
    ("any ID may differ between two builds", SAME, "if m[0] in self.asked_with or not is_new_id(m[0]):", "if False:", TRY_SAME),
    ("two builds may give the same ID and later different ones", SAME, "            for x, y in zip(old_ids, new_ids, strict=True):\n",
     "            for x, y in zip(old_ids, new_ids, strict=True):\n                if x == y: continue\n", TRY_SAME),
    ("two builds agree although the program for the questions stopped", SAME, "        if line.startswith(NO_ANSWER):\n", "        if False:\n", TRY_SAME),
    ("two builds agree although most questions weren't asked", SAME, "    elif (asked := sum(int(n or 0) for n in ended.groups())) != there:\n", "    elif (asked := there) != there:\n", TRY_SAME),
    ("two builds agree although not every step was compared", SAME, "        if counts[what] != wanted:\n", "        if counts[what] > wanted:\n", TRY_SAME),
    ("two builds are only asked until an answer is wrong", SAME, "        if not wrong:\n            try:\n", "        if wrong:\n            break\n        else:\n            try:\n", TRY_SAME),
    ("a long line about folders that stay is cut off", E + "keep.blood",
     "if bytes > 0 && bytes + more > MOST_NOTES_BYTES { break }", "if false { break }", TELLING),
    ("what happened is forgotten if it didn't fit", E + "keep.blood",
     "MOST_NOTES_BYTES { break }\n            all[i].told = .Some(now)", "MOST_NOTES_BYTES { all[i].told = .Some(now); continue }\n            all[i].told = .Some(now)", TELLING),
    ("what happened is forgotten if the server is slow to look again", E + "keep.blood",
     "    all.retain { n => !n.is_logged }\n", "    all.retain { n => n.told.is_none() || now.saturating_sub(n.told ?? now) < 1_500 * MS }\n", TELLING),
    ("why a folder stays is lost if the server ends before it's off the list", E + "keep.blood",
     "if all[i].why_it_stays is .Some(why) { found.push(", "if false && all[i].why_it_stays is .Some(why) { found.push(", TELLING),
    ("long names push the rest out of the message", E + "folders.blood", "[short(f.name) for f in", "[f.name.clone() for f in", TELLING),
    ("nobody hears that there was no room for some of what happened", E + "keep.blood",
     '    all.push(Note { text: "$things happened, and there was no room to say what.", told: .None, others })\n', "    let _ = things\n", TELLING),
    ("a database that was never finished needs room for its files", E + "place.blood",
     "all[i].open.len_linear() == 0 && !all[i].is_removed { n += 1 }", "all[i].open.len_linear() == 0 { n += 1 }", databases("never_finished")),
    ("a command leaves what an earlier one didn't finish", P + "program.blood",
     "            e.finish_removals()\n            // Now, because", "            // Now, because", databases("never_finished")),
    ("a command that fails keeps what it cleared up to itself", P + "program.blood",
     "            // Now, because making the new one can fail.\n            say_what_happened(e)\n", "", databases("never_finished")),
    ("nobody hears how many more databases can't be opened", E + "keep.blood",
     "{ others += 1; continue }", "{ continue }", databases("what_stays")),
    ("why a folder stays is forgotten if someone else has the turn", E + "keep.blood",
     "            all[i].why_it_stays = why_it_stays.clone()\n", "            let _ = why_it_stays\n", databases("what_stays")),
    ("a command only says the first part of what happened", P + "program.blood",
     "    for text in e.last_notes() { std.sys.Stdio.eprintln(text) }\n", "", databases("last_words")),
    ("something is said after the last line", P + "program.blood",
     ("    say_notes(end, shared)\n    let unfinished", '    end.say_last(served ?? unfinished ?? "Stopped")\n'),
     ("    let last = shared.with { e => e.last_notes() }\n    let unfinished",
      '    end.say_last(served ?? unfinished ?? "Stopped")\n    if !last.is_empty() { end.say_last(std.text.join(last, "\\n")) }\n'), databases("last_words")),
    ("a server that stops keeps what happened last to itself", P + "program.blood",
     "    if !last.is_empty() {", "    if false {", databases("last_words")),
    ("a list with a database that can't be used ends as if all is well", P + "program.blood",
     "    if unusable > 0 {", "    if false {", databases("damaged_files")),
    ("a disk's own lost+found counts as a database", E + "engine.blood",
     "        if number.is_some() { return true }", "        let _ = number\n        return true", databases("what_stays")),
    ("a folder that isn't a server's gets a file", E + "engine.blood",
     "    if !is_there(\"${own_folder(folder)}/data\")? { if is_beheaded(folder)? { fail Error.UsersGone }; fail Error.NotSetUp }\n    let lock",
     "    let lock", databases("what_stays")),
    ("a name with a line break is listed as two", P + "program.blood", "let name = on_one_line(d.0)", "let name = d.0.clone()", databases("odd_names")),
    ("a folder whose name isn't UTF-8 is taken for another one", P + "program.blood",
     "    if folder.contains(\"\\u{fffd}\") { fail Failed { text: \"The folder's name has to be UTF-8.\" } }\n", "", databases("odd_names")),
    ("a database's name that isn't UTF-8 is taken for another one", P + "program.blood",
     "    if name.contains(\"\\u{fffd}\") { fail Failed { text: \"The name has to be UTF-8, without the character U+FFFD.\" } }\n", "", databases("odd_names")),
    ("setup in doubt says to use the same name again", E + "layer.blood",
     "then run setup again with another name.", "then run setup again.", databases("removal_in_doubt")),
    ("sixteen long rows wait in memory together", E + "words.blood", " || waiting_bytes >= MOST_WAITING_BYTES", "", ("blood", "test", "hemolith/engine/words_tests.blood")),
    ("a database whose disk failed is closed as if all was well", S + "store.blood",
     "    if s.core.is_stopped() { return false }\n    if (try", "    if s.core.is_stopped() { return true }\n    if (try", STOPS),
    ("the last line of a stop names the wrong database", E + "engine.blood",
     """let folders = [("databases/${n.0}", n.1) for n in unfinished]""", """let folders = [("databases/${n.0 + 1}", n.1) for n in unfinished]""", STOPS),
    ("a database that was opened again is still said to be badly closed", E + "keep.blood",
     "            all[i].is_unfinished = false\n", "", STOPS),
    ("nobody hears that the users couldn't be closed properly", E + "engine.blood", "if !is_own_told {", "if false && !is_own_told {", USERS),
    ("the last line of a stop names a database when it's the users", E + "engine.blood", """folders.push(("users", own_disk.is_some()))""", """folders.push(("databases/1", own_disk.is_some()))""", USERS),
    ("a late request hears what's wrong with another database of the same name", E + "layer.blood",
     "if number != work.allowed.database_number() {", "if false && number != work.allowed.database_number() {", ("blood", "test", "hemolith/engine/late_tests.blood")),
    ("closing says that the last save is noted, though the disk failed just then", S + "store.blood",
     "    s.core.stop()\n    false\n", "    s.core.stop()\n    true\n", ("blood", "test", "hemolith/store/wiped_tests.blood")),
    ("closing tries again after a flush that failed", S + "store.blood",
     "    s.core.stop()\n    false\n", "    false\n", ("blood", "test", "hemolith/store/wiped_tests.blood")),
    ("a log can be any size", P + "settings.blood", "if n > MOST_LOG_MB {", "if n > MOST_LOG_MB * MB {", databases("log_limits")),
    ("a full disk stops writes instead of clearing the log", S + "write.blood",
     "if e != Error.DiskFull || !s.tidy_in_turn()? { fail e }", "if e != Error.DiskFull || true || !s.tidy_in_turn()? { fail e }", databases("log_limits")),
]


def needs_program(check):
    return check[0] != "blood" and check != TRY_SAME


def copy_workspace(source, folder):
    folder.mkdir()
    for f in ("workspace.blood", "package.lock"):
        shutil.copy(source / f, folder)
    for f in ("hemolith", "conformance"):
        shutil.copytree(source / f, folder / f, ignore=shutil.ignore_patterns("__pycache__"))
    return folder


def run(folder, program, check):
    """What this check says is wrong with the code in this folder. An empty text if nothing is. The second is whether it broke instead."""
    script, *words = check
    if script == "blood":
        ran = run_with_limit(["blood", "--db", str(folder / "db"), *words], 600, cwd=folder)
        said = ran.stdout + ran.stderr
        failed = re.search(r"^  fail .*", said, re.M)
        return ("", False) if ran.returncode == 0 else (failed[0].strip()[:220], False) if failed else (said[-600:], True)
    own = Path(tempfile.mkdtemp(prefix="check-", dir=folder))
    ran = run_with_limit([sys.executable, folder / "hemolith/program/checks" / script, "--program", program, *words], 600,
                         env={**os.environ, "CHECK_FOLDER": str(own), "PYTHONDONTWRITEBYTECODE": "1"})
    if ran.returncode == 0:
        return "", False
    found = [line for line in ran.stdout.splitlines() if line.startswith("PROBLEM")]
    whole = [line for line in found if " broke: " not in line]
    return (whole[0][:220], False) if whole else ((ran.stdout + ran.stderr)[-600:], True)


def plant(source, base, number, mistake, without):
    """What went wrong with trying it, and what the check said."""
    _, file, old, new, check = mistake
    before = without[check].result()
    if before:
        return f"{' '.join(check)} fails without the mistake too: {before}", ""
    folder = copy_workspace(source, base / f"mistake-{number}")
    try:
        old, new = ((old,), (new,)) if isinstance(old, str) else (old, new)
        for name, right, wrong in zip((file,) * len(old) if isinstance(file, str) else file, old, new, strict=True):
            code = (folder / name).read_text()
            if code.count(right) != 1:
                return f"this code is there {code.count(right)} times: {right.strip()}", ""
            (folder / name).write_text(code.replace(right, wrong))
        try:
            program = build(folder, folder) if needs_program(check) else "none"
        except SystemExit as e:
            return str(e)[-1500:], ""
        try:
            said, broke = run(folder, program, check)
        except subprocess.TimeoutExpired as e:
            said, broke = f"it took more than {e.timeout:.0f} s, and had said {str(e.stdout or '')[-300:]}", True
        if broke or not said:
            return f"{' '.join(check)} {'broke, and that says nothing' if broke else 'did not notice'}: {said}", ""
        return "", said
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--only", default="", help="only the mistakes with these words in their description. Several sets of words go between |")
    options.add_argument("--at-once", type=int, default=2)
    given = options.parse_args()
    chosen = [m for m in MISTAKES if any(words in m[0] for words in given.only.split("|"))]
    checks = list(dict.fromkeys(m[-1] for m in chosen))
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        # Everything goes by this copy, checks included. So it doesn't matter if someone edits the files meanwhile.
        source = copy_workspace(WORKSPACE, Path(base) / "as-it-is")
        program = build(source, source) if any(map(needs_program, checks)) else "none"
        without = {c: pool.submit(lambda c=c: run(source, program, c)[0]) for c in checks}
        tried = {pool.submit(plant, source, Path(base), number, m, without): m for number, m in enumerate(chosen)}
        for each in as_completed(tried):
            mistake = tried[each]
            # One that can't be tried mustn't take the others' results with it.
            trouble, noticed = each.result() if not each.exception() else (f"trying it failed: {each.exception()!r}", "")
            problems += bool(trouble)
            print(("PROBLEM  " if trouble else "noticed  ") + mistake[0] + "\n         " + (trouble or noticed), flush=True)
    if problems or not chosen:
        sys.exit(f"{problems} of {len(chosen)} mistakes weren't noticed")
    print(f"All {len(chosen)} mistakes were noticed.")


if __name__ == "__main__":
    main()
