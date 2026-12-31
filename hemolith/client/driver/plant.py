#!/usr/bin/env python3
"""Plants one mistake at a time in the client and the command-line tool, and makes sure that a check notices each one.

It works in scratch copies of the workspace. Every check has to pass there before anything is planted.

Usage: plant.py [--only WORDS|WORDS] [--at-once N]
"""

import argparse
import os
import queue
import re
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(WORKSPACE / "hemolith/server/checks"))
from plant_mistakes import copy_workspace, run  # noqa: E402

L, C = "hemolith/client/", "hemolith/cli/"


def test(words):
    """A test in the client's package."""
    return "test", words


def reply(words):
    """A case in hostile.py, where a made-up server answers badly."""
    return "reply", words


def tool(words):
    """A check of the real command-line tool."""
    return "tool", words


def managing(words):
    """A check of the tool's commands for users, roles and databases."""
    return "managing", words


PAGE = ("page", "")

# What's planted, the file, the code to look for, what goes in its place, and the check that has to notice.
# Some need more than one change, and those have a list of (file, code, instead).
MISTAKES = [
    ("a list of users can leave out what a manager hands out", L + "manage.blood",
     "    for u in users { if (u.kind is .Manager) != u.hands_out.is_some() { return false } }\n", "", test("a list of users says what each manager can hand out")),
    # --- What to do after each try
    ("a try that nobody knows about is forgotten", L + "decide.blood",
     ".Write => s.maybe_happened = true,", ".Write => (),", test("every order")),
    ("a write that's asked about again starts as if it never went", L + "decide.blood",
     "maybe_happened: sort == .Write && id_was_given,", "maybe_happened: sort == .Write && id_was_given && false,", reply("a bad login for an earlier write")),
    ("every refusal is worth another try", L + "decide.blood",
     "soon: status == 408 || (status == 503 && says_when)", "soon: status > 0", reply("a bad login")),
    ("maybe_done isn't looked at", L + "decide.blood",
     "!e.maybe_done() && asking_tells", "asking_tells", test("what an error's marks mean")),
    ("every refusal counts for the earlier tries too", L + "decide.blood",
     "settled: certain && e.settled()", "settled: certain", reply("busy after nobody knows")),
    ("a settled refusal isn't believed", L + "decide.blood",
     "settled: certain && e.settled()", "settled: false", reply("settled after nobody knows")),
    ("a code that says to look at the data counts as nothing happened", L + "decide.blood",
     "!e.maybe_done() && asking_tells(e.code)", "!e.maybe_done()", reply("a code that never means")),
    ("a 500 is believed when it says that nothing happened", L + "decide.blood",
     "status != 500 && ", "", reply("a 500 that says")),
    ("it says to ask again when that tells nothing", L + "decide.blood",
     """ && code != "write_id_reused" && code != "damaged_reply" && code != "saved_without_answer\"""", "", test("only says to ask again")),
    ("a write that happened sounds unclear", L + "client.blood",
     'if happened { return "This write happened. $said" }', "", test("a write that surely happened says so first")),
    ("a claim of a save is believed with the wrong status", L + "attempt.blood",
     'status == 500 && e.code == "saved_without_answer"', 'e.code == "saved_without_answer"', test("only the server's own way of saying it")),
    ("a claim of a save is believed with the wrong marks", L + "attempt.blood",
     '"saved_without_answer" && e.maybe_done()', '"saved_without_answer"', test("only the server's own way of saying it")),
    ("a claim of a save is believed before all of the request went", L + "attempt.blood",
     "if !all_sent { came.happened = false }", "", reply("from a server that never had all of it")),
    ("half an answer proves that a write happened", [
        (L + "attempt.blood", "hemolith.wire.UnknownType { name, .. } if short.is_none() =>", "hemolith.wire.UnknownType { name, .. } =>"),
        (L + "attempt.blood", "            hemolith.wire.UnknownType { .. } | hemolith", "            hemolith")], reply("a type from a later version, and then")),
    ("an answer that isn't right proves that a write happened", "hemolith/wire/answer.blood",
     "{ fail spoilt(r.used + why.at, why.kind) }", "{ if r.unknown is .Some(u) { fail UnknownType { name: u.name.clone(), at: u.at } }; fail spoilt(r.used + why.at, why.kind) }", reply("a type from a later version, and then")),
    ("an app never hears that a write happened", L + "client.blood",
     "write_id: work.write_id, happened, tries }", "write_id: work.write_id, tries }", reply("its answer couldn't be written")),
    ("a change to users is marked as a write that happened", L + "client.blood",
     "came.happened && ending is .Unknown && work.sort == .Write", "came.happened && ending is .Unknown", reply("a change to users that's saved")),
    ("a used write ID puts a doubt on this write", L + "client.blood",
     """if code == "write_id_reused" { return said.clone() }""", "", test("puts no doubt on this write")),
    ("waits don't get longer", L + "decide.blood",
     "std.num.min(wait.saturating_mul(2), longest_ms)", "std.num.min(wait, longest_ms)", test("each wait doubles")),
    ("Retry-After is ignored", L + "decide.blood",
     ".Some(least) => std.num.max(backoff, least.saturating_add(random % (first_ms.saturating_add(1)))),", ".Some(_) => backoff,", reply("busy for a second")),
    ("a dead connection means a wait", L + "client.blood",
     "if came.was_stale && tries == 1 { 0 }", "if came.was_stale && tries == 0 { 0 }", reply("a kept connection that dies")),
    ("the total time doesn't count", L + "client.blood",
     "let until = std.sys.Clock.now() + total_ms * MS", "let until = std.sys.Clock.now() + total_ms * MS * 1000", reply("nothing ever comes")),
    ("every try has the same name", L + "attempt.blood",
     "out.push_u64(c.sent.fetch_add(1, .Relaxed))", "out.push_u64(1)", reply("a proxy's error page")),
    # --- One try
    ("a reply to another request is taken", L + "attempt.blood",
     "if reply.is_ours is .Some(false) {", "if reply.is_ours is .Some(false) && until == 0 {", reply("a reply to another request")),
    ("an answer that names no request is taken", L + "attempt.blood",
     "reply.is_ours.is_none() && reply.status == 200 {", "reply.is_ours.is_none() && reply.status == 0 {", reply("a reply with no name")),
    ("a late refusal that names no request is taken", L + "attempt.blood",
     "&& (line.reused || work.sort != .Read)", "&& !line.reused && work.sort != .Read", reply("a refusal with no name on a used")),
    ("a connection with bytes left over is kept", [
        (L + "attempt.blood", "clean = body.done && line.rx.is_empty() && reply.keep", "clean = body.done && reply.keep"),
        (L + "socket.blood", "    if !line.rx.is_empty() { return false }\n", "")], reply("bytes left after a reply")),
    ("a kept connection isn't looked at first", L + "socket.blood",
     "    got is .Err(e) && e.kind is .WouldBlock\n", "    got.is_ok() || got.is_err()\n", reply("a late reply that nobody asked for")),
    ("Connection: close is ignored", L + "reply.blood",
     "if names_close(value) { head.keep = false }", "if names_close(value) { head.keep = true }", reply("a server that closes")),
    ("a cut answer counts if its text is whole", L + "attempt.blood",
     "        if short is .Some(why) { return cut(why) }\n", "", reply("chunks without the last one")),
    ("a 502 is believed", L + "attempt.blood",
     "status >= 400 && status != 502 && status != 504 {", "status >= 400 && status != 504 {", reply("a 502 that looks like a refusal")),
    ("half a request counts as one that may have happened", L + "attempt.blood",
     "if !all_sent && !(came.outcome is .Refused { .. }) {", "if !all_sent && until == 0 {", reply("a cut before the whole request went")),
    ("a whole request counts as one that never went", L + "attempt.blood",
     "let all_sent = sent is .All", "let all_sent = sent is .All && until == 0", reply("a 504 every time")),
    ("a refusal that comes early is lost", L + "socket.blood",
     "else if line.rx.len() > MAX_HEAD_BYTES || has_final_head(line.rx.view_of()) { return .Part(.More) },", "else { line.rx.clear() },", reply("a refusal before the whole request went")),
    ("nothing is read while a request is stuck", L + "socket.blood",
     "if !wait_until(fd, mut line, .Both, until) { return .Part(.Late) }", "if !wait_until(fd, mut line, .Out, until) { return .Part(.Late) }", reply("a refusal while the request is stuck")),
    ("each byte of the headers gets its own time limit", L + "attempt.blood",
     "match receive(fd, mut line, until) { .More => (), .Closed => fail Short.Closed,",
     "match receive(fd, mut line, std.num.max(until, std.sys.Clock.now() + 60_000 * MS)) { .More => (), .Closed => fail Short.Closed,", reply("headers that come too slowly")),
    ("each byte of an answer gets its own time limit", L + "attempt.blood",
     "match receive(fd, mut line, body.until) {",
     "match receive(fd, mut line, std.num.max(body.until, std.sys.Clock.now() + 60_000 * MS)) {", reply("a body that comes too slowly")),
    ("the end isn't looked at if it came with some rows", L + "attempt.blood",
     "        if body.done { return false }\n        if out.len() > before { return true }\n", "        if out.len() > before { return true }\n        if body.done { return false }\n", reply("already gone wrong")),
    ("a whole answer can be over the limit", L + "attempt.blood",
     "if most is .Some(n) && so_far > n {", "if most is .Some(n) && so_far > n && more is .Ok(true) {", reply("just over the limit")),
    ("stopping early isn't listened to", L + "client.blood",
     "while !last.stopped && t.row(i) is", "while t.row(i) is", reply("stopping early")),
    ("one dead connection says nothing about the others", L + "attempt.blood",
     "    if came.was_stale { drop_idle(c) }\n", "", reply("one dead connection")),
    ("kept connections never get too old", L + "pool.blood",
     "if age <= c.settings.idle_ms * MS && is_quiet", "if age >= 0 && is_quiet", reply("kept too long")),
    ("any number of connections is kept", L + "pool.blood",
     "while Vec.len_linear(idle) > most || (Vec", "while Vec.len_linear(idle) > most + 1000 || (Vec", reply("more connections than it may keep")),
    ("a request's own time limit doesn't make the total longer", L + "client.blood",
     "let total_ms = std.num.max(s.total_ms, work.reply_ms)", "let total_ms = s.total_ms", reply("longer than everything else")),
    ("a total that's too short for one try is fine", L + "settings.blood",
     "if s.total_ms < one_try {", "if s.total_ms < 1 {", test("time for one whole try")),
    # The limits go up to about 200 MB, so that a planted mistake can't fill the machine.
    ("heads can be any length", L + "reply.blood",
     "MAX_HEAD_BYTES: u64 = 65_536", "MAX_HEAD_BYTES: u64 = 200_000_000", reply("a head that never ends")),
    ("interim replies can go on for ever", L + "attempt.blood",
     "MAX_INTERIM: u64 = 8", "MAX_INTERIM: u64 = 8_000_000_000", reply("interim replies that never end")),
    ("errors can be any length", L + "attempt.blood",
     "MAX_ERROR_BYTES: u64 = 4_194_304", "MAX_ERROR_BYTES: u64 = 200_000_000", reply("an error that never ends")),
    ("answers can be any length", L + "attempt.blood",
     "if most is .Some(n) && so_far > n {", "if most is .Some(n) && so_far > n * 60 {", reply("an answer that never ends")),
    ("rows can be any length", L + "attempt.blood",
     "MAX_HELD_BYTES: u64 = 2 * ", "MAX_HELD_BYTES: u64 = 25 * ", reply("a row that never ends")),
    # --- Reads
    ("a read starts again after it gave some rows", L + "client.blood",
     "{ came.outcome = .Hopeless }", "{ came.outcome = .Unsure }", reply("a cut after some rows")),
    ("the end of a read isn't checked", L + "attempt.blood",
     "return if short is .Some(why) { cut(why) } else", "return if short.is_some() { worked() } else", reply("a cut after some rows")),
    ("an answer that broke off can end well once some rows are out", L + "client.blood",
     "if last.rows > 0 && !(came.outcome is .Worked | .Refused { .. }) { came.outcome = .Hopeless }", "if last.rows > 0 { came.outcome = .Worked }", reply("after some rows")),
    ("nobody hears how many rows came before it broke off", L + "client.blood",
     "                e.rows_before = last.rows\n", "", reply("a cut after some rows")),
    ("rows are given from a try that doesn't count", L + "attempt.blood",
     "} else if !all_sent && reply.status == 200 {", "} else if !all_sent && reply.status == 0 {", reply("rows from a server that never had all of the request")),
    ("the last rows are given before the end is looked at", "hemolith/wire/answer.blood",
     "if r.place != .Rows || r.table.rows == 0 {", "if r.table.rows == 0 {", reply("stopping at a row when")),
    ("a type that nobody knows ends it before any row has come", "hemolith/wire/answer.blood",
     "    if r.place != .Rows || r.table.rows == 0 { return .None }\n    if r.unknown is", "    if r.place != .Rows { return .None }\n    if r.unknown is", reply("and then a cut in the first row")),
    ("rows of a type that nobody knows are given", [
        ("hemolith/wire/answer.blood", "r.types, r.unknown.is_some(), mut", "r.types, false, mut"),
        ("hemolith/wire/answer.blood", "    if r.unknown is .Some(u) { fail UnknownType { name: u.name.clone(), at: u.at } }\n    .Some(r.table)\n", "    .Some(r.table)\n")], reply("many rows of a type from a later version")),
    ("each row is given again with the next piece", L + "attempt.blood",
     "            r.drop_rows()\n", "", reply("an app that's slow over its rows")),
    ("a read with a write ID goes without it", L + "client.blood",
     "    if ask.write_id.is_some() { fail refuse(\"not_a_read\", \"A read has no write ID, so nothing was sent. Use write to send a write again.\") }\n", "", reply("a read with a write ID")),
    ("a change will do as the answer to a read", L + "attempt.blood",
     "work.sort == .Read && (whole.table.is_none() || whole.changed != 0) {", "work.sort == .Read && whole.table.is_some() && whole.changed != 0 {", reply("a change that answers a read")),
    ("a type from a later version is tried again", L + "attempt.blood",
     "outcome: .Hopeless, trouble: trouble(\"unknown_column_type\"", "outcome: .Unsure, trouble: trouble(\"unknown_column_type\"", reply("a type from a later version")),
    ("a comment only ends at a line feed", L + "statements.blood",
     "bytes[at] != '\\n' && bytes[at] != '\\r'", "bytes[at] != '\\n'", test("it never calls a write a read")),
    ("only the first statement has to be a read", L + "statements.blood",
     "        found = true\n", "        found = true\n        if at > 0 { return true }\n", test("what only reads")),
    ("a request ends inside a quote", L + "statements.blood",
     "        if t.kind is .Unclosed { return .InQuotes }\n", "", test("where a request ends")),
    ("the server isn't told that a read only reads", L + "client.blood",
     "read_only: write_id.is_none(),", "read_only: false,", tool("requests go as they are")),
    # --- Users, roles and databases
    ("a change is sent again after nobody knows", L + "decide.blood",
     ".Change => return .Stop(.Unknown),", ".Change => s.maybe_happened = true,", test("every order")),
    ("the same, over a network", L + "decide.blood",
     ".Change => return .Stop(.Unknown),", ".Change => s.maybe_happened = true,", test("when connections break")),
    ("a change goes as a read", L + "manage.blood",
     "{ .Read } else { .Change }", "{ .Read } else { .Read }", reply("a change that gets")),
    ("a change's refusal with no name is believed", L + "attempt.blood",
     "(line.reused || work.sort != .Read)", "(line.reused || work.sort == .Write)", reply("a change that gets a refusal with no name")),
    ("a change goes on a connection that may be closing", L + "attempt.blood",
     "if work.sort == .Change { .None } else { take_idle(c, now) }", "take_idle(c, now)", reply("a change never uses a kept connection")),
    ("a change's connection is kept", L + "attempt.blood",
     "if keep && work.sort != .Change {", "if keep {", reply("a change's connection isn't kept")),
    ("a 503 is tried again when that can't help", L + "decide.blood",
     "(status == 503 && says_when)", "status == 503", reply("a database that can't be opened")),
    ("the last copy's refusal sounds like the whole story", L + "client.blood",
     "    if was_earlier { said =", "    if false && was_earlier { said =", reply("busy after nobody knows")),
    ("what the server says about a change is repeated", L + "attempt.blood",
     "{ came.refusal = .Some(in_own_words(about, e)) }", "{ let _ = in_own_words(about, e) }", reply("a password that comes back in its message")),
    ("a code that nobody knows is repeated", L + "manage.blood",
     "Error.new(e.kind, UNKNOWN_REFUSAL,", "Error.new(e.kind, e.code,", reply("a password that comes back as its code")),
    ("nobody hears that a database can't be opened", L + "manage.blood",
     "        \"database_unavailable\" => ", "        \"database_unavailable_\" => ", reply("every code in the format's table")),
    ("a name comes out of the server's words", L + "manage.blood",
     "    if names.len() == 1 { return .Some(quoted_name(names[0])) }\n", "    if message.len() > 1 { return .Some(shortened(message, 100)) }\n", test("nothing that a server says")),
    ("one of two names is picked by chance", L + "manage.blood",
     "        if found.is_some() { return .None }\n", "", test("which name it's about")),
    ("a refusal in our own words loses maybe_done", L + "manage.blood",
     "if e.maybe_done() { said.with_maybe_done() } else { said }", "said", test("nothing that a server says")),
    ("any answer will do for a change", L + "manage.blood",
     "if !fits(change, found) {", "if !fits(change, found) && until == 0 {", reply("a password that comes back as a password it made")),
    ("half a password will do", L + "manage.blood",
     "    n >= LEAST_PASSWORD_CHARACTERS\n", "    n > 0\n", reply("and half of one came")),
    ("a password with a line break will do", L + "manage.blood",
     "if c <= 0x20 || ", "if ", reply("and one with a line break came")),
    ("someone else's removal will do", L + "manage.blood",
     "found is .Removed(names) && names.contains(user)", "found is .Removed(_)", reply("a removal of someone else")),
    ("a lost change doesn't say to look first", L + "client.blood",
     "else if work.sort == .Change { unknown_change(said) }", "else if work.sort == .Change { said }", reply("a change that gets nothing")),
    ("a request with no database is sent", L + "client.blood",
     "    if database.is_empty() {\n", "    if database.is_empty() && limit == 0 {\n", test("needs a database")),
    # --- The password, and where it goes
    ("any address will do", L + "settings.blood",
     "if !is_this_machine(ip) && !s.allow_unprotected {", 'if !is_this_machine(ip) && given == "" {', test("only this machine")),
    ("any host name will do", L + "settings.blood",
     "if !s.allow_unprotected { fail unprotected(\"A host", "if given == \"\" { fail unprotected(\"A host", test("only this machine")),
    ("a colon in a name moves into the password", L + "reply.blood",
     '.replace(":", "%3A")', "", test("the login header")),
    ("a password can be printed", L + "settings.blood",
     "pub struct Password {", "@derive(Show)\npub struct Password {", PAGE),
    ("settings can be nonsense", L + "settings.blood",
     "if value < least || value > most {", "if value > most {", test("settings that make no sense")),
    # --- The tool: what an ending looks like
    ("part of an answer gets its last line", C + "run.blood",
     "        .Err(e) => return say_failure(e, p.shown, source),", "        .Err(e) => { finish(mut p, .None, 0); return say_failure(e, p.shown, source) },", tool("part of an answer")),
    ("not knowing looks like a refusal", C + "messages.blood",
     ".Unknown => UNKNOWN }", ".Unknown => REFUSED }", tool("a lost write can be asked about")),
    ("an answer to a write that can't be written out is no trouble", C + "run.blood",
     "    Ended { code: WORKED_UNSEEN, lost: .None }\n}", "    Ended { code: WORKED, lost: .None }\n}", tool("an answer that cannot be written")),
    ("an answer to a read that can't be written out is no trouble", C + "run.blood",
     "so don't use it.\")\n    NO_ANSWER", "so don't use it.\")\n    WORKED", tool("an answer that cannot be written")),
    ("a reader that's gone ends the program after a write", C + "print.blood",
     "may_be_ended: !is_write && source is .Command", "may_be_ended: source is .Command", tool("an answer that cannot be written")),
    ("a reader that's gone ends the shell", C + "print.blood",
     "may_be_ended: !is_write && source is .Command", "may_be_ended: !is_write", tool("an answer that cannot be written")),
    ("a lost write's ID isn't used", C + "run.blood",
     "write_id: read_write_id(o.write_id)?,", "write_id: .None,", tool("a lost write can be asked about")),
    ("a lost write's ID isn't given", C + "messages.blood",
     "and add: --write-id ${id.text()}", "and add: --write-id ${id.text().len()}", tool("a lost write can be asked about")),
    ("the text of a request is trimmed", C + "run.blood",
     'fail usage("The request is empty.") }\n    text\n', 'fail usage("The request is empty.") }\n    text.trim().clone()\n', tool("requests go as they are")),
    # --- The tool: what an answer looks like
    ("a table shows control characters as they are", C + "print.blood",
     'texts.push(escaped(cell_text(mut p.cells[i], columns[i].kind, cells[i])? ?? "null"))', 'texts.push(cell_text(mut p.cells[i], columns[i].kind, cells[i])? ?? "null")', tool("a terminal is safe")),
    ("C1 control characters get through", C + "cells.blood",
     "(c >= 0x7f && c <= 0x9f)", "c == 0x7f", tool("a terminal is safe")),
    ("characters that reorder text get through", C + "cells.blood",
     "(c >= 0x202a && c <= 0x202e)", "c == 0x202a", tool("a terminal is safe")),
    ("a mark that turns text left to right gets through", C + "cells.blood",
     " || c == 0x200e", "", tool("a terminal is safe")),
    ("CSV on a terminal shows control characters", C + "print.blood",
     "if to_terminal { escaped(given) }", 'if to_terminal && given == "" { escaped(given) }', tool("a terminal is safe")),
    ("CSV in a file has escapes in it", C + "print.blood",
     "if to_terminal { escaped(given) }", 'if to_terminal || given != "" { escaped(given) }', tool("csv reads back")),
    ("JSON shows control characters", C + "print.blood",
     "escaped_json(p.json.ready())", "std.text.from_utf8_lossy(p.json.ready())", tool("a terminal is safe")),
    ("errors show control characters", C + "messages.blood",
     "[escaped(line) for line in", '["$line" for line in', tool("a terminal is safe")),
    ("a line break in an error starts a line", C + "messages.blood",
     "[escaped(line) for line in", '[escaped(line).replace("\\\\n", "\\n") for line in', tool("nobody else can write")),
    ("empty text and a missing value look the same in CSV", C + "print.blood",
     "let plain = !shown.is_empty() && ", "let plain = ", tool("csv")),
    ("a table counts bytes", C + "table.blood",
     "t.widths[i].saturating_sub(std.text.str_width(texts[i]))", "t.widths[i].saturating_sub(texts[i].len())", tool("tables line up")),
    ("JSON always says that nothing changed", C + "print.blood",
     "p.json.changed(changed)", "p.json.changed(0)", tool("json is what the server sent")),
    ("a table that's hidden looks like no table", L + "write_again.blood",
     "w.id_in_hidden(id)?", "w.id(id)?", tool("every type")),
    ("a table is held until its end", C + "table.blood",
     "if t.held.len() >= LOOK_ROWS || t.held_bytes >= LOOK_BYTES {", "if t.held.len() >= LOOK_ROWS * 1_000_000 {", tool("a big answer streams")),
    # --- The tool: passwords
    ("a password can be an option", C + "main.blood",
     "    refuse_a_password(std.os.args())?\n", "", tool("a password is never an option")),
    ("Blood explains wrong options itself, and repeats what was typed", C + "main.blood",
     "fail usage(explain(u, std.os.args()))", "let _ = explain(u, std.os.args())\n            return cli.report(move u)", tool("a password is never an option")),
    ("a password file that others can read is fine", C + "connect.blood",
     "OTHERS_CAN_READ: u16 = 0o044", "OTHERS_CAN_READ: u16 = 0", tool("the password comes from")),
    ("a link hides who can read a password file", C + "connect.blood",
     "std.sys.Fs.stat_fd(fd)?", "std.sys.Fs.stat(path)?", tool("the password comes from")),
    ("https looks like any wrong address", C + "connect.blood",
     '.starts_with("https://")', '.starts_with("https:///")', tool("other machines")),
    ("spaces at the end of a password are lost", C + "connect.blood",
     "    password.clone()\n", "    password.trim().clone()\n", tool("the password comes from")),
    ("the tool allows any address", C + "connect.blood",
     "allow_unprotected: c.allow_unprotected,", "allow_unprotected: true,", tool("other machines")),
    # --- The tool: the shell
    ("prompts go to a pipe too", C + "shell.blood",
     "if typing { ask_for_more(", "if typing || request.is_empty() { ask_for_more(", tool("the shell from a pipe")),
    ("\\c with nothing typed starts a request", C + "shell.blood",
     '            if word == "\\\\c" { continue }\n', "", tool("the shell from a pipe")),
    ("the shell doesn't pass on the time limit", C + "shell.blood",
     "Ask { query: request, time_limit_ms: .Some(limit) }", "Ask { query: request }", tool("each ending has its code")),
    ("asking again makes a new write", C + "shell.blood",
     "write_id: .Some(u.lost.id),", "write_id: if worst == WORKED { .Some(u.lost.id) } else { .None },", tool("the shell asks again")),
    ("a shell that fails half way ends well", C + "shell.blood",
     "        worst = worse(worst, code)\n        request = \"\"", "        worst = code\n        request = \"\"", tool("the shell from a pipe")),
    ("a request with no end isn't mentioned", C + "shell.blood",
     "so it wasn't sent.\")\n        worst = worse(worst, WRONG_USAGE)", "so it wasn't sent.\")", tool("the shell from a pipe")),
    # --- Replies that can't be shown to be about this request
    ("a refusal of a write with no name is believed on a new connection", L + "attempt.blood",
     "&& (line.reused || work.sort != .Read)", "&& line.reused", reply("an old refusal with no name, on a later try")),
    ("the same, on the first try", L + "attempt.blood",
     "&& (line.reused || work.sort != .Read)", "&& line.reused", reply("an old refusal with no name, on the first try")),
    ("a late refusal that names no request is taken for a read", L + "attempt.blood",
     "&& (line.reused || work.sort != .Read)", "&& work.sort != .Read", reply("a refusal of a read with no name on a used")),
    ("a refusal that names another request is believed", L + "attempt.blood",
     "if reply.is_ours is .Some(false) {", "if reply.status == 200 && reply.is_ours is .Some(false) {", reply("an old refusal with another request's name")),
    ("a refusal with no name means that nothing ran", L + "attempt.blood",
     "Came { outcome: .Unsure, trouble: why,", "Came { outcome: .NotRun, trouble: why,", reply("an old refusal with no name, on the first try")),
    ("whatever a nameless refusal says is repeated", L + "attempt.blood",
     "if is_plain_code(code) {", "if true {", reply("a refusal with no name and an odd code")),
    ("a full server is tried again as fast as any", L + "client.blood",
     "else if came.was_full {", "else if false {", reply("a full server that has room later")),
    ("when a full server says to come back is forgotten", L + "attempt.blood",
     "trouble: why, retry_after_ms: came.retry_after_ms,", "trouble: why, retry_after_ms: .None,", reply("a full server that says when")),
    ("a write's whole answer is taken from a reply that was cut short", L + "attempt.blood",
     "if short is .Some(why) { return cut(why) }\n", "if short is .Some(why) && work.sort == .Read { return cut(why) }\n", reply("a whole answer in a reply that was cut short")),
    ("a read may say that it changed something", L + "attempt.blood",
     "(whole.table.is_none() || whole.changed != 0)", "whole.table.is_none()", reply("a read that says it changed something")),
    ("a line that can't be read hides how the writes went", C + "shell.blood",
     "worst = worse(worst, WRONG_USAGE); broken = true;", "worst = WRONG_USAGE; broken = true;", tool("a bad line never hides a write")),
    ("a line that can't be read ends a terminal's shell as if all was well", C + "shell.blood",
     "if typing && !broken { WORKED }", "if typing { WORKED }", tool("a bad line never hides a write")),
    # --- A server that never stops, and an app that's slow
    ("an answer with a limit is read before all of it is here", L + "attempt.blood",
     "if most.is_some() || so_far < read_at { continue }", "if so_far < read_at { continue }", reply("an answer of 30,000 rows")),
    # The two cases that never stop notice this too, unless a busy machine lets the server fall behind.
    ("a late answer can go on for ever", L + "socket.blood",
     "        if std.sys.Clock.now() >= line.stop_at { return .Late }\n", "", test("only until the last moment")),
    ("bytes that are here don't count once they're late", L + "socket.blood",
     "if std.sys.Clock.now() >= line.stop_at {", "if std.sys.Clock.now() >= std.num.min(until, line.stop_at) {", test("only until the last moment")),
    ("an answer that came while the program was stopped is lost", L + "socket.blood",
     "        late = !wait_until(fd, mut line, .In, until)\n", "        if !wait_until(fd, mut line, .In, until) { return .Late }\n", test("while the program was stopped")),
    ("the app's own time counts against the server", L + "attempt.blood",
     "line.stop_at = line.stop_at.saturating_add(", "let _ = line.stop_at.saturating_add(", reply("an app that's slow over its rows")),
    ("all of a long type is repeated", L + "attempt.blood",
     "${shortened(name, 100)}", "$name", reply("a long type from a later version")),
    ("a row that's too long is cut to fit", L + "write_again.blood",
     "    if cells.len() != columns.len() { fail uneven(cells.len(), columns.len()) }\n", "", test("a row that doesn't fit its columns")),
    ("an item that's too long is cut to fit", L + "write_again.blood",
     "                    if inner.len() != parts.len() { fail uneven(inner.len(), parts.len()) }\n", "", test("a row that doesn't fit its columns")),
    # --- `again`
    ("again asks about an older write", C + "shell.blood",
     "if lost is .Some(lost) { unclear", "if lost is .Some(lost) && !(unclear is .Open(_)) { unclear", tool("again is about the last unclear write")),
    ("again sends a write that can't be asked about", C + "shell.blood",
     "if u.lost.can_ask { .Some(", "if true { .Some(", tool("again is about the last unclear write")),
    ("again takes the write's ID for a new one", C + "shell.blood",
     "write_id: .Some(u.lost.id), time_limit_ms", "write_id: .Some(u.lost.id), write_id_is_new: true, time_limit_ms", tool("again is about the last unclear write")),
    ("exit in a script hides what went wrong", C + "shell.blood",
     "{ return if typing { WORKED } else { worst } }", "{ return WORKED }", tool("the shell from a pipe")),
    ("again doesn't say which write it sends", C + "shell.blood",
     "\"Request: ${shortened(u.query, 300)}\"", "\"Request: that one\"", tool("again is about the last unclear write")),
    ("the count of a CSV write can be lost", C + "print.blood",
     "if wrote is .Err(e) && p.trouble.is_none() {", "if wrote is .Err(e) && false {", tool("an answer that cannot be written")),
    # --- Wide answers
    ("every column keeps the room of its biggest value", C + "cells.blood",
     "    if row.len() > MOST_KEPT { w = cell_writer(kind)? }\n", "", tool("big values in many columns do not add up")),
    # --- Ctrl-C while a write is on its way
    ("a stopped write shows another ID", C + "stop.blood",
     "    if ask.write_id is .Some(id) {\n", "    if ask.write_id is .Some(real) {\n        let id = std.Uuid { hi: real.hi, lo: real.lo ^ 1 }\n", tool("a stopped write is never lost")),
    ("a stopped write says that nothing changed", C + "stop.blood",
     "This write may or may not have happened.\", \"Code", "Nothing changed.\", \"Code", tool("a stopped write is never lost")),
    ("the mark on a new ID is ignored", L + "client.blood",
     "if ask.write_id_is_new { .None } else { ask.write_id }", "ask.write_id", tool("each ending has its code")),
    ("an ID counts as new unless something says that it isn't", L + "client.blood",
     "pub write_id_is_new: bool = false,", "pub write_id_is_new: bool = true,", reply("a bad login for an earlier write")),
    ("an ID from --write-id counts as new", C + "run.blood",
     "let named = ask.clone()\n", "let named = ask.clone()\n        named.write_id_is_new = true\n", tool("each ending has its code")),
    ("reads are watched too", C + "run.blood",
     "    let p = new_printer(o.format, false, source)\n",
     "    let watching = std.sys.Signals.open([std.sys.Signal.Int, std.sys.Signal.Term]) catch { _ => return NO_ANSWER }\n"
     "    defer { std.sys.Signals.close(move watching) ?? () }\n    let p = new_printer(o.format, false, source)\n", tool("ctrl c anywhere else")),
    ("a stopped write waits for the server", C + "stop.blood",
     "{ std.sys.Process.exit(match what { .Write { ask, connection, .. } => say_stopped(ask, connection, source), .Change(e) => say_change_stopped(e) }) }",
     "{ let _ = match what { .Write { ask, connection, .. } => say_stopped(ask, connection, source), .Change(e) => say_change_stopped(e) } }", tool("a stopped write ends at once")),
    ("nobody looks at the signals if there's only one thread", C + "stop.blood",
     "if !has_second_thread() {", "if false {", tool("ctrl c works with few threads")),
    ("an answer that came isn't taken into account", C + "run.blood",
     "if !moves(at, SENDING, HAPPENED) {", "if false {", tool("a write with an answer")),
    ("a stopped shell's command loses its backslashes", C + "stop.blood",
     "if c == 0x5c { out.push(\"\\\\\\\\\") }", "if c == 0x5c { out.push(\"\\\\\") }", tool("a stopped shell gives the whole command")),
    ("a stopped shell's command leaves out the database", C + "stop.blood",
     "    if o.database is .Some(name) { command.push(with_value(\"--database\", name)) }\n", "", tool("a stopped shell gives the whole command")),
    # --- The tool's commands for users, roles and databases
    ("a stopped change says that nothing changed", C + "manage.blood",
     '"Stopped. This change may or may not have happened."', '"Stopped. Nothing changed."', managing("a stopped change is never a failure")),
    ("a stopped change says that, as well as not knowing", C + "manage.blood",
     '"Stopped. This change may or may not have happened."', '"Stopped. This change may or may not have happened. No answer came, so most likely nothing changed."', managing("a stopped change is never a failure")),
    ("an unclear change sounds refused", L + "manage.blood",
     "The server gave a code that", "The server refused this with a code that", reply("when it may have happened")),
    ("a stopped change says that it happened", C + "manage.blood",
     "    say_lines(lines)\n    UNKNOWN\n}\n\n/// The same, once", "    say_lines(lines)\n    WORKED\n}\n\n/// The same, once", managing("a stopped change ends at once")),
    ("a change isn't watched for a stop", C + "manage.blood",
     "    send_watched(db, .Change(e), .Command).code", "    send_change(db, e, std.sync.Atomic.new(SENDING)).code", managing("a stopped change ends at once")),
    ("a made password is in the message too", C + "manage.blood",
     'if found is .Password(_) { lines[0].push(" The password is', 'if found is .Password(text) { lines[0].push(" The password $text is', managing("a made password comes out once")),
    ("a made password isn't on a line of its own", C + "manage.blood",
     'std.bytes.of_str("$text\\n")', 'std.bytes.of_str("Password: $text\\n")', managing("a made password comes out once")),
    ("a password that can't be written out is lost without a word", C + "manage.blood",
     "if wrote is .Err(why) {", "if wrote is .Err(why) && false {", managing("a password that cannot be written out")),
    ("a password that can't be written out is in the error", C + "manage.blood",
     "couldn't be written out: ${why.kind.message()}.", "couldn't be written out: ${why.kind.message()} ${if found is .Password(text) { text } else { \"\" }}.", managing("a password that cannot be written out")),
    ("a password may go to a closed output", C + "manage.blood",
     "if !chosen.choose_password && goes_nowhere() {", "if !chosen.choose_password && goes_nowhere() && false {", managing("a password that cannot be written out")),
    ("names that couldn't be shown are lost without a word", C + "manage.blood",
     "if told.is_err() && matters {", "if told.is_err() && matters && false {", managing("a password that cannot be written out")),
    ("a stop while the password is written says nothing about it", C + "manage.blood",
     "    if makes_one { say_lines", "    if makes_one && false { say_lines", managing("a stop while the password is written")),
    ("Hemolith may make your own password", C + "manage.blood",
     "if is_own(o.name, o.login) && !o.chosen", "if is_own(o.name, o.login) && false && !o.chosen", managing("your own password has to be chosen")),
    ("the steps for your own password try the old one first", C + "manage.blood",
     "let new = Login { password_file: if e.from is .File(path) { .Some(path.clone()) } else { .None }, ..e.login.clone() }", "let new = e.login.clone()", managing("a lost change of your own password")),
    ("the second time that a password is typed doesn't matter", C + "manage.blood",
     '    if ask_password("The same again: ")? != password {', '    if ask_password("The same again: ")?.is_empty() {', managing("a chosen password never shows")),
    ("a new password in a file that others can read is fine", C + "connect.blood",
     'read_own_file(option, path) catch', 'std.sys.Fs.read_regular_bounded(path, MAX_PASSWORD_FILE + 1) catch', managing("a chosen password never shows")),
    ("an option with a password in it is only checked at its start", C + "main.blood",
     'if name.contains("pass") ||', 'if name.starts_with("--pass") ||', managing("a new password is never an option")),
    ("with no table, a role gets all of them", [
        (C + "manage.blood", "if narrow && o.table.is_empty() != o.all_tables {", "if false {"),
        (C + "manage.blood", "if o.all_tables { found.push(", "if o.all_tables || o.table.is_empty() { found.push(")], managing("nothing is wider than what was typed")),
    ("structure can stand beside a table", C + "manage.blood",
     "if wide && (narrow ||", "if wide && false && (narrow ||", managing("nothing is wider than what was typed")),
    ("export of one database is export of them all", C + "manage.blood",
     "{ found.push(.Export { database: .Some(database.clone()) }); continue }", "{ found.push(.Export { database: .None }); continue }", managing("nothing is wider than what was typed")),
    ("many tables can each get something else", C + "manage.blood",
     "if o.allow.len() > 1 && o.table.len() > 1 {", "if false {", managing("nothing is wider than what was typed")),
    ("a change goes out with nobody to watch for Ctrl-C", C + "stop.blood",
     ".Err(why) => return say_unwatched(what, source, why.kind.message()) }", ".Err(_) => return send_it(db, what, source, at) }", managing("nothing goes out if nobody can watch")),
    ("a try that never went out settles the write", C + "stop.blood",
     "return Ended { code: UNKNOWN, lost: .Some(Lost { id, can_ask: true }) }", "return Ended { code: UNKNOWN, lost: .None }", tool("never goes out settles nothing")),
    ("a try that never went out says that nothing changed", C + "stop.blood",
     "return Ended { code: UNKNOWN, lost: .Some(Lost { id, can_ask: true }) }", "return Ended { code: NO_ANSWER, lost: .Some(Lost { id, can_ask: true }) }", tool("never goes out settles nothing")),
    ("a write that never went out may have happened", C + "stop.blood",
     "&& !ask.write_id_is_new && ", "&& ", managing("nothing goes out if nobody can watch")),
    ("a login is told to take the password of its own name", C + "manage.blood",
     ".CreateUser { user, .. } if is_own(user, e.login) => [look, again],", "", managing("what it shows works for names with a dash")),
    ("an option is shown after the name", C + "manage.blood",
     'command("user password$option", [user.clone()], e.login)}"', 'command("user password", [user.clone()], e.login)}$option"', managing("what it shows works for names with a dash")),
    ("a user that starts with a dash is shown with a space", C + "manage.blood",
     'if value.starts_with("-") { " $option=${quoted(value)}" } else', 'if false { "" } else', managing("what it shows works for names with a dash")),
    ("nobody hears that the first change can come last", C + "manage.blood",
     "The first request can still arrive after that, and then the password you were shown stops working. ", "", managing("the first change can still come last")),
    ("the steps for your own password forget that the first change can come between them", C + "manage.blood",
     "If that says bad_login too, or nobody", "If nobody", managing("the first change can still come last")),
    ("add allows change", C + "manage.blood",
     ".Read => .Read, .Add => .Add,", ".Read => .Read, .Add => .Change,", managing("nothing is wider than what was typed")),
    ("a database goes without being asked about", C + "manage.blood",
     "if !o.yes { make_sure(o.name)? }", "if !o.yes && std.sys.Stdio.is_tty(0) { make_sure(o.name)? }", managing("a database goes only if")),
    ("any name will do to remove a database", C + "manage.blood",
     "if typed != name {", "if typed.is_empty() {", managing("a database goes only if")),
    ("a lost change says to look at the wrong list", C + "manage.blood",
     '=> "role list",', '=> "user list",', managing("a lost change is sent once")),
    ("a lost user add doesn't say how to get a password that works", C + "manage.blood",
     '            "If that says name_taken, the user may be yours from this time. To get a password that works, run: ${command("user password", [user.clone()], e.login)}",\n', "", managing("a lost change is sent once")),
    ("a lost change is explained as a write", C + "manage.blood",
     "if !(why.ending is .Unknown) { return", "if true { return", managing("a lost change is sent once")),
    ("nobody hears who else was removed", C + "manage.blood",
     "for name in names if name != user]", "for name in names if name != user && false]", managing("every command does what it says")),
    ("a role that allows nothing isn't in the list", C + "lists.blood",
     "if permissions.is_empty() { rows.push(", "if permissions.is_empty() && false { rows.push(", managing("lists are what the server says")),
    ("a list doesn't say how far a permission goes", C + "lists.blood",
     '(action_name(action), "all tables"', '(action_name(action), "one table"', managing("lists are what the server says")),
]


def names_of_failed(said):
    return re.findall(r"^hemolith\.client\.(.+?) \(depth.*\n  fail", said, re.M)


def program(folder, built, package, name):
    """Builds a program, once for each mistake. Gives back what Blood said if it couldn't."""
    if name not in built:
        _, said, code = run(["blood", "--db", "cache", "build", package, "-o", name], folder)
        built[name] = f"it doesn't compile: {said[-1200:]}" if code else ""
    return built[name]


def check(folder, stand_in, built, which):
    """Whether the check passed, what noticed if it didn't, and why it couldn't run."""
    kind, words = which
    if kind == "test":
        _, said, code = run(["blood", "--db", "cache", "test", "hemolith/client", "-k", words], folder)
        if "rejected" in said or not re.search(r"picked=[1-9]", said):
            return False, [], "it doesn't compile: " + said[-1200:]
        return code == 0, [f"test: {name}" for name in names_of_failed(said)], ""
    if kind == "page":
        command = [L + "driver/readme.py", "--stand-in", stand_in]
    elif kind == "reply":
        if trouble := program(folder, built, L + "driver", "driver"):
            return False, [], trouble
        command = [L + "driver/hostile.py", "--driver", "driver", "--only", words]
    else:
        if trouble := program(folder, built, "hemolith/cli", "hemolith-cli"):
            return False, [], trouble
        command = [C + ("checks/manage.py" if kind == "managing" else "checks/checks.py"), "--tool", "hemolith-cli", "--stand-in", stand_in, "--only", words]
    _, said, code = run([sys.executable, *command], folder)
    if kind != "page" and code == 0 and "fine " not in said:
        return False, [], f"nothing is called '{words}'"
    noticed = [f"{Path(command[0]).name}: {line[9:170]}" for line in said.splitlines() if line.startswith("PROBLEM")]
    return code == 0, noticed, "" if code == 0 or noticed else f"{command[0]} broke: {said[-1200:]}"


def plant(folder, stand_in, mistake):
    what, *changes, which = mistake
    changes = changes[0] if len(changes) == 1 else [tuple(changes)]
    before = {}
    try:
        for file, old, new in changes:
            path = folder / file
            code = path.read_text()
            before.setdefault(path, code)
            if code.count(old) != 1:
                return f"this code is in {file} {code.count(old)} times: {old.strip()}", []
            path.write_text(code.replace(old, new))
        passed, noticed, trouble = check(folder, stand_in, {}, which)
        if trouble:
            return trouble, []
        return ("", noticed) if not passed and noticed else (f"{which} didn't notice", [])
    finally:
        for path, code in before.items():
            path.write_text(code)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", default="", help="plant only the mistakes with these words in their description, or that this kind of check has to notice, with | between choices")
    parser.add_argument("--at-once", type=int, default=10, help="how many to run at the same time")
    a = parser.parse_args()
    chosen = [m for m in MISTAKES if any(words in m[0] or words == m[-1][0] for words in a.only.split("|"))]
    if not chosen:
        sys.exit("No mistake has those words.")
    started = time.monotonic()
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(a.at_once) as pool:
        # Each copy is used for many mistakes, so that Blood only builds again what each one touches.
        copies = [copy_workspace(base, f"copy-{i}") for i in range(min(a.at_once, len(chosen)))]
        _, said, code = run(["blood", "--db", "cache", "build", "hemolith/server/stand_in", "-o", "stand_in"], copies[0])
        if code:
            sys.exit(said[-3000:])
        stand_in = str(copies[0] / "stand_in")
        free = queue.Queue()
        for folder in copies:
            free.put(folder)

        def in_a_copy(job):
            folder = free.get()
            try:
                return job(folder)
            finally:
                free.put(folder)

        untouched, built = sorted({m[-1] for m in chosen}), {folder: {} for folder in copies}
        for which, (passed, noticed, trouble) in zip(untouched, pool.map(lambda w: in_a_copy(lambda f: check(f, stand_in, built[f], w)), untouched)):
            if not passed:
                sys.exit(f"{which} has to pass before planting anything: {trouble or noticed}")
        print(f"All {len(untouched)} checks pass with nothing planted, after {time.monotonic() - started:.0f} seconds.\n", flush=True)
        for mistake, (problem, noticed) in zip(chosen, pool.map(lambda m: in_a_copy(lambda f: plant(f, stand_in, m)), chosen)):
            print(("PROBLEM " if problem else "noticed ") + mistake[0])
            if problem:
                problems += 1
                print("        " + problem)
            for line in noticed[:2]:
                print("        by " + line)
            sys.stdout.flush()
    print(f"\n{len(chosen) - problems} of {len(chosen)} mistakes noticed, in {time.monotonic() - started:.0f} seconds.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
