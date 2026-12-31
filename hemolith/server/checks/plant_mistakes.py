#!/usr/bin/env python3
"""Plants one mistake at a time in hemolith.server, hemolith.wire or hemolith.access and checks that something notices.

Each mistake goes into its own copy of the workspace, so nothing here changes your files. Next to each is
the check that has to notice: Blood's own tests, or one of the scripts here. It fails before it runs anything if:

  - the code of any mistake isn't there any more, or is there more than once, even one that --only leaves out
  - a choice in --only isn't in any mistake's description

After that, it fails if:

  - a check doesn't pass before anything is planted
  - the broken code doesn't compile
  - the check doesn't notice

Usage: plant_mistakes.py [--only WORDS] [--at-once N]
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[2]
S, W, A = "hemolith/server/", "hemolith/wire/", "hemolith/access/access.blood"
BLOOD_SERVER, BLOOD_WIRE = ("blood", "hemolith/server"), ("blood", "hemolith/wire")
BLOOD_ALLOWED = ("blood", "hemolith/access/allowed_tests.blood")
BLOOD_USERS, BLOOD_LISTS = ("blood", "hemolith/server/users_tests.blood"), ("blood", "hemolith/server/lists_tests.blood")
BLOOD_STUCK = ("blood", "hemolith/server/stuck_tests.blood")
BLOOD_KIND = ("blood", "hemolith/access/access_tests.blood")


def attack(words):
    return ("attack.py", words)


def answers(words):
    return ("answers.py", words)


def rights(words):
    return ("rights.py", words)


def manage(words):
    return ("manage.py", words)


# What goes wrong, the file, the code as it is, the broken version, and the check that has to notice.
MISTAKES = [
    # 1. A client can cause a trap or a hang
    ("a piece of a request can go past its end", S + "head.blood",
     "    let end = std.num.min(to, bytes.len())\n", "    let end = to\n", BLOOD_SERVER),
    ("a client can take as long as it likes", S + "socket.blood",
     "if now >= until { return .Late }", "if now >= until && false { return .Late }", attack("a body that never comes")),
    ("each byte gets its own time limit", S + "connection.blood",
     "match receive(fd, mut c, until, FINISHING, shared) {\n            .More => (),\n            .Closed => fail .Left,\n            .Late => fail refuse(408, .Limit, \"head",
     "match receive(fd, mut c, std.sys.Clock.now() + s.head_time_ms * MS, FINISHING, shared) {\n            .More => (),\n            .Closed => fail .Left,\n            .Late => fail refuse(408, .Limit, \"head",
     attack("a head at one byte a time")),
    ("there are fewer threads than connections", S + "server.blood",
     ("for number in 0..settings.connections { tasks", "wait_for_threads(shared, settings.connections + OTHER_THREADS)"),
     ("for number in 0..32 { tasks", "wait_for_threads(shared, 32 + OTHER_THREADS)"), attack("busy processors")),
    ("each name is compared with every other", W + "request.blood", "    let order = name_order(found)\n",
     "    let order = name_order(found)\n    for i in 0..found.len() {\n        for j in 0..i {\n            if found[i].name == found[j].name { fail refuse(\"repeated_parameter\", \"'${shorten(found[i].name)}' is there twice.\").with_detail(\"parameter\", shorten(found[i].name)) }\n        }\n    }\n", BLOOD_WIRE),
    ("someone without a login can keep a connection as long as anyone", S + "connection.blood",
     "    c.logged_in = true\n", "", attack("an idle connection that never logged in")),
    ("a connection counts as logged in from the start", S + "socket.blood",
     "logged_in: bool = false,", "logged_in: bool = true,", attack("an idle connection that never logged in")),
    ("asking for health counts as a login", S + "connection.blood",
     "            whole = head.keep_alive && !with_body\n", "            whole = head.keep_alive && !with_body\n            c.logged_in = true\n", attack("an idle connection that never logged in")),
    ("asking for health over and over keeps a connection", S + "connection.blood",
     "(if c.logged_in { std.sys.Clock.now() } else { c.opened })", "std.sys.Clock.now()", attack("an idle connection that never logged in")),
    ("the last answer before a login doesn't say that the connection closes", S + "connection.blood",
     "{ !c.logged_in && std.sys.Clock.now() >= idle_until(c, s) }", "{ !c.logged_in && std.sys.Clock.now() >= idle_until(c, s) && false }", attack("an idle connection that never logged in")),
    ("the time before a login can be longer than after it", S + "connection.blood",
     "std.num.min(s.idle_time_ms, s.idle_time_before_login_ms)", "s.idle_time_before_login_ms", BLOOD_SERVER),
    ("a body in chunks can be any size", S + "connection.blood",
     "mut body, body_limit(shared.settings, path)) catch", "mut body, 1_000_000_000_000) catch", attack("a chunk over the limit")),
    ("the first error ends accepting", S + "server.blood",
     ".Err(e) => if is_early(e) { 0 } else { note_taking(shared, .Some(e.kind.message())); ACCEPT_PAUSE_NS },", ".Err(e) => { if !is_early(e) { return }; 0u64 },", attack("too many open files")),
    ("a body's room is never given back", S + "room.blood",
     "    shared.free.bodies.release(room.bodies)\n", "", attack("too many bodies")),
    ("a connection's place is never given back", S + "connection.blood",
     "shared.open.fetch_sub(1, .AcqRel)", "shared.open.fetch_sub(0, .AcqRel)", attack("too many connections")),
    ("a request's turn is never given back", S + "room.blood",
     "        shared.free.turns.release(1)\n", "", attack("too many requests")),
    ("a query goes on after its client has left", S + "stop.blood",
     "else if has_left(socket) {", "else if false && has_left(socket) {", attack("a reader that leaves")),
    ("the time limit isn't looked at", S + "run.blood",
     "if now >= s.deadline {", "if false && now >= s.deadline {", attack("out of time while busy")),
    ("a slow reader has no time limit", S + "socket.blood",
     "if now >= until { break Sent.Late }", "if false && now >= until { break Sent.Late }", attack("a slow reader")),
    ("a body is read before the login", S + "connection.blood",
     "    let tried = inside(", "    while c.rx.len() < end + head.content_length { more_body(fd, mut c, started + settings.request_time_ms * MS, shared)? }\n    let tried = inside(",
     attack("a big body before a login")),
    ("a refusal is cut off by closing too soon", S + "connection.blood",
     "    if !keep { linger(fd, mut c, LINGER_MS, shared) }\n    keep", "    keep", attack("a refusal to someone still sending")),
    ("JSON can be as deep as it likes", W + "scan.blood",
     "else if is_too_deep(s.src, start) { .TooDeep }", "else if false && is_too_deep(s.src, start) { .TooDeep }", BLOOD_WIRE),
    ("nobody else is woken when a thread is late for a connection", S + "takers.blood", "    if now < due { return due - now }\n", "    if now < due || due > 0 { return HELP_NS }\n", attack("threads that are late")),
    ("only one more thread is ever woken", S + "takers.blood", "    line.woke = std.sys.Clock.now()\n", "    line.woke = now + 1_000_000 * MS\n", attack("threads that are late")),
    ("another thread is woken after 1 ms", S + "takers.blood", "HELP_NS: u64 = 20 * MS", "HELP_NS: u64 = 1 * MS", BLOOD_SERVER),
    ("the time that looking takes counts as waiting for the thread that's woken after it", S + "takers.blood", "    line.woke = std.sys.Clock.now()\n", "    line.woke = now\n", BLOOD_SERVER),
    ("a thread doesn't know its own number", S + "takers.blood", "me.thread.store(number_in(about.view_of()), .Release)", "me.thread.store(0, .Release)", attack("threads that are late")),
    ("a thread is woken when nothing waits", S + "takers.blood", "oldest_in(line) else { return LOOK_NS }", "Option<u64>.Some(oldest_in(line) ?? 0) else { return LOOK_NS }", BLOOD_SERVER),
    ("a thread is woken before a connection has waited", S + "takers.blood", "std.num.max(since, line.woke) + HELP_NS", "line.woke + HELP_NS", BLOOD_SERVER),
    ("there are more wake-ups than threads", S + "takers.blood", "    if line.wakes >= shared.settings.connections { return HELP_NS }\n", "", BLOOD_SERVER),
    ("wake-ups take the room of connections", S + "takers.blood", "{ 2 * connections }", "{ connections + 1 }", BLOOD_SERVER),
    ("a wake-up that was taken still counts", S + "takers.blood", "if l.put.pop_front() is .Some(.None) { l.wakes -= 1 }", "let _ = l.put.pop_front()", BLOOD_SERVER),
    ("a thread that finds a wake-up stops", S + "takers.blood", "        if move next is .Some(fd) { return .Some(move fd) }\n", "        return move next\n", BLOOD_SERVER),
    ("threads that are all asleep aren't counted", S + "takers.blood", "shared.asleep.fetch_add(1, .Relaxed) + 1", "shared.asleep.load(.Relaxed) + 1", BLOOD_SERVER),
    ("a thread that's awake counts as asleep", S + "takers.blood", "            .Some(true) => return .Coming,\n", "            .Some(true) => (),\n", BLOOD_SERVER),
    ("they count as asleep though one took the connection during the look", S + "takers.blood", "    if waiting.len() == line.put.len() { say_seen(", "    if waiting.len() <= line.put.len() { say_seen(", BLOOD_SERVER),
    ("another thread is woken before the look", S + "takers.blood",
     "    let seen = look_at_takers(shared.takers, awake)\n", "    let _ = put(.None, waiting)\n    let seen = look_at_takers(shared.takers, awake)\n", BLOOD_SERVER),
    ("threads that are all asleep are logged every time", S + "takers.blood", "    if line.said is .Some(at) && now - at < SAY_AGAIN_NS { return }\n", "", BLOOD_SERVER),
    ("a thread that isn't waiting counts as asleep", S + "takers.blood", "    defer me.waiting.store(false, .Release)\n", "", BLOOD_SERVER),
    ("a thread sleeps through the connections that come", S + "takers.blood", "        let next = waiting.recv()",
     "        let nap = std.sync.Semaphore.new(0)\n        while waiting.len() == 0 && !waiting.is_closed() { let _ = nap.acquire_timeout(1, std.time.millis(1000)) }\n        let next = waiting.recv()",
     attack("asking before sending the body")),
    ("nobody looks for requests that hang", S + "stuck.blood", "        for i in 0..requests.len() { say_if_stuck(shared.progress[i], mut requests[i], look, shared.log) }\n", "        let _ = requests.len()\n", attack("requests that hang")),
    ("nobody looks at upkeep", S + "stuck.blood", "        say_if_stuck(shared.upkeep, mut upkeep, look, shared.log)\n", "", attack("upkeep hangs")),
    ("nobody notes that upkeep looks at the users", S + "upkeep.blood", "inside_upkeep(shared.upkeep, calls - 1, IN_USERS) { settle_users() }", "settle_users()", attack("stopping while things hang")),
    ("the thread for upkeep looks for what hangs", S + "upkeep.blood", ("    let calls: u64 = 0\n", "        calls += 2\n"),
     ("    let calls: u64 = 0\n    shared.nothing_left.notify_all()\n    let requests = [Said {} for _ in 0..shared.progress.len()]\n",
      "        calls += 2\n        for i in 0..requests.len() { say_if_stuck(shared.progress[i], mut requests[i], Look { now: std.sys.Clock.now() }, shared.log) }\n"),
     attack("upkeep hangs")),
    ("nobody looks any more once the server is stopping", S + "server.blood", ("        for t in move tasks {", "        shared.nothing_left.notify_all()\n        std.tasks"),
     ("        shared.nothing_left.notify_all()\n        for t in move tasks {", "        std.tasks"), attack("stopping while things hang")),
    ("nobody looks any more once the last request has ended", S + "server.blood", ("        shared.over.release(1)\n", "        std.tasks.Task.join_ok(move upkeep)\n        shared.nothing_left.notify_all()\n"),
     ("        shared.over.release(1)\n        shared.nothing_left.notify_all()\n", "        std.tasks.Task.join_ok(move upkeep)\n"), attack("stopping while things hang")),
    ("nobody notes that a login is being checked", S + "connection.blood", "IN_LOG_IN", "IN_SERVER", attack("requests that hang")),
    ("nobody notes that the rights are being looked up", S + "connection.blood", "IN_ALLOWED", "IN_SERVER", attack("requests that hang")),
    ("nobody notes that a request is running", S + "run.blood", "IN_RUN", "IN_SERVER", attack("requests that hang")),
    ("nobody notes that a request is managing users", S + "manage.blood", "IN_USERS", "IN_SERVER", attack("requests that hang")),
    ("nobody notes the path of a request", S + "connection.blood", "    note_path(shared.progress[c.thread], path)\n", "", attack("requests that hang")),
    ("nobody notes how long a request may run", S + "connection.blood", "    may_run_until(shared.progress[c.thread], until)\n", "", attack("requests that hang")),
    ("nobody notes how long managing may take", S + "connection.blood", "        begin_managing(shared.progress[c.thread], std.sys.Clock.now(), settings)\n", "", attack("requests that hang")),
    ("a line gives managing a time limit that it doesn't have", S + "connection.blood", "begin_managing(shared.progress[c.thread], std.sys.Clock.now(), settings)", "may_run_until(shared.progress[c.thread], std.sys.Clock.now() + (2 * settings.turn_wait_ms + settings.time_limit_ms) * MS)", attack("requests that hang")),
    ("nobody notes that a request has ended", S + "stuck.blood", "    end(p)\n    write_log(", "    write_log(", attack("requests that hang")),
    ("a request's own line comes before the note that it has ended", S + "stuck.blood", "    end(p)\n    write_log(log, number, took_ns, o)\n", "    write_log(log, number, took_ns, o)\n    end(p)\n", BLOOD_STUCK),
    ("a request that's still arriving is called stuck", S + "stuck.blood", "started + std.num.max(s.head_time_ms, s.request_time_ms) * MS + ", "started + ", BLOOD_STUCK),
    ("there's a line at every look", S + "stuck.blood", "    said.next = look.now + said.pause\n", "", BLOOD_STUCK),
    ("the pause between two lines doesn't grow", S + "stuck.blood", "    said.pause = std.num.min(said.pause * 2, LONGEST_PAUSE_NS)\n", "", BLOOD_STUCK),
    ("the pause between two lines grows for ever", S + "stuck.blood", "std.num.min(said.pause * 2, LONGEST_PAUSE_NS)", "said.pause * 2", BLOOD_STUCK),
    ("the time limit of an earlier request stays", S + "stuck.blood", "        p.until.store(0, .Release)\n", "", BLOOD_STUCK),
    ("notes are read without looking at the count again", S + "stuck.blood", "changes % 2 == 1 || !is_still(p, seen) || ", "changes % 2 == 1 || ", BLOOD_STUCK),
    ("a line goes in without looking whether the request has ended", S + "stuck.blood", "{ is_still(p, n) }", "{ => true }", BLOOD_STUCK),
    ("the count goes up after the notes have changed", S + "stuck.blood", "    p.changes.store(before + 1, .Relaxed)\n    body()\n", "    body()\n    p.changes.store(before + 1, .Relaxed)\n", BLOOD_STUCK),
    ("every request that's going counts as stuck", S + "stuck.blood", " && now >= n.stuck_from", "", BLOOD_STUCK),
    ("a line doesn't say that the machine stood still", S + "stuck.blood", "if late >= LATE_NS { late } else { 0 }", "if late >= LATE_NS { 0 } else { 0u64 }", BLOOD_STUCK),
    # 2. A partial answer looks whole
    ("a client that there's no room for is cut off while it sends", S + "connection.blood",
     "            linger(fd, mut c, 500, shared)\n", "", attack("refused before the body has arrived")),
    ("a client is cut off while it sends, once the server is stopping", S + "socket.blood",
     "        match receive(fd, mut c, until, STOPPING, shared) { .More", "        match receive(fd, mut c, until, FINISHING, shared) { .More", attack("refused before the body has arrived")),
    ("a client that's half way through a body isn't told that the server is stopping", S + "connection.blood",
     """All of a request has to arrive within ${shared.settings.request_time_ms} ms."),
        .Stopping => fail .Refused(Refusal { status: 503, error: server_stopping() }),""",
     """All of a request has to arrive within ${shared.settings.request_time_ms} ms."),
        .Stopping => fail .Left,""", attack("refused before the body has arrived")),
    ("a client that left is said to be a server that stops", S + "run.blood",
     '"${what_happened(why)} Nobody knows', '"${what_happened(.Stopping)} Nobody knows', BLOOD_SERVER),
    ("nobody tells a client that's still sending that the connection has closed", S + "socket.blood",
     "    let last = until + ms * MS / 2\n", "    let last = until\n", attack("still sending when the server closes")),
    ("a connection stays open for as long as its client sends", S + "socket.blood",
     "    while std.sys.Clock.now() < until {\n        c.rx.clear()\n        match receive(fd, mut c, until,", "    while true {\n        c.rx.clear()\n        match receive(fd, mut c, std.sys.Clock.now() + 1_000 * MS,", attack("still sending when the server closes")),
    ("an answer that fails part way ends like a whole one", S + "run.blood",
     "else if worked { \"\\r\\n0", "else if true { \"\\r\\n0", attack("a failure part way")),
    ("a reader takes an answer that never said it's complete", W + "answer.blood",
     "    if !complete { fail AnswerError.Incomplete }\n", "", BLOOD_WIRE),
    ("half a row is sent", W + "writer.blood",
     "{ if w.open.is_empty() { w.out.len() } else { w.row_start } }", "{ w.out.len() }", BLOOD_WIRE),
    ("a hidden table looks like an ordinary ID in an answer", W + "writer.blood",
     'w.out.push_str("{\\"table\\":null,\\"id\\":\\"")\n    push_uuid(mut w.out, id)\n    w.out.push_str("\\"}")',
     "w.out.push_byte('\"')\n    push_uuid(mut w.out, id)\n    w.out.push_byte('\"')", answers("other types")),
    ("a plain ID goes where a table belongs", W + "writer.blood",
     "    if w.place() is .Some(.TableAndId) { fail", "    if false && w.place() is .Some(.TableAndId) { fail", BLOOD_WIRE),
    ("a reader takes either shape for a reference", W + "answer.blood",
     ("        .TableAndId => return read_table_and_id(mut s)?,\n", "            .Id => .Row {", "| .TableAndId | .Null"),
     ("        .Id | .TableAndId => if first == '{' { return read_table_and_id(mut s)? },\n", "            .Id | .TableAndId => .Row {", "| .Null"), BLOOD_WIRE),
    ("a hidden table is read as an ordinary ID", W + "answer.blood",
     ".Some(.None) => .HiddenRow { id },", ".Some(.None) => .Row { table: .None, id },", BLOOD_WIRE),
    # 3. A number changes on the way
    ("a big whole number goes as a number", W + "error.blood",
     "let plain = x >= -LARGEST_PLAIN_INT && x <= LARGEST_PLAIN_INT", "let plain = true", answers("whole numbers")),
    ("an int as text is cut to 32 bits", W + "request.blood",
     '.Int(hemolith.value.read_int(text)?) }', '.Int(hemolith.value.read_int(text)? % 4_294_967_296) }', answers("whole numbers")),
    # 4. One login's answer reaches another
    ("the end of one answer is left for the next", S + "socket.blood",
     "    c.tx.clear()\n    end\n", "    end\n", attack("two at once")),
    ("the end of one request is left for the next", S + "connection.blood",
     "    c.rx.consume(length)\n", "", attack("two at once")),
    ("the name of one request is left for the next", S + "connection.blood",
     "    c.id = \"\"\n", "", attack("named requests")),
    ("a bad name for a request is sent back", S + "head.blood",
     "    if twice || !is_request_id(id) {", "    if twice || (false && !is_request_id(id)) {", BLOOD_SERVER),
    ("a request can have two names", S + "head.blood",
     "    if twice || !is_request_id(id) {", "    if (false && twice) || !is_request_id(id) {", attack("named requests")),
    ("a refusal before the login has no name", S + "connection.blood",
     ("    c.id = move id\n", "Ok(asked) => asked, .Err(r) => fail .Refused(r) }\n"), ("", "Ok(asked) => asked, .Err(r) => fail .Refused(r) }\n    c.id = move id\n"), attack("named requests")),
    # 5. A request runs without a valid login
    ("a second login is let through", S + "head.blood",
     "if before is .Some(_) && (h.repeated", "if false && before is .Some(_) && (h.repeated", BLOOD_SERVER),
    ("any host will do", S + "head.blood",
     "    if !host_allowed(host, settings.host_names) {", "    if false && !host_allowed(host, settings.host_names) {", BLOOD_SERVER),
    ("a web page can ask", S + "head.blood",
     "    if from_page {", "    if false && from_page {", BLOOD_SERVER),
    ("a form can ask", S + "head.blood",
     '    if !is_json(h.content_type ?? b"") {', '    if false && !is_json(h.content_type ?? b"") {', BLOOD_SERVER),
    ("a password is changed on the way", S + "head.blood",
     "(name, text_of(password)?)", "(name, text_of(plain_name(password)?.view_of())?)", BLOOD_SERVER),
    # 6. A secret ends up in a log
    ("the log has an error's message", S + "connection.blood",
     "outcome.code = r.error.code.clone()", "outcome.code = r.error.message.clone()", answers("logs keep secrets")),
    ("the log has a name that didn't log in", S + "connection.blood",
     "    let tried = inside(", "    outcome.user = .Some(name.clone())\n    let tried = inside(", answers("logs keep secrets")),
    ("a name can add a line to the log", S + "log.blood",
     "Some(name) => \" user=\\\"${escaped(name)}\\\"\"", "Some(name) => \" user=\\\"$name\\\"\"", BLOOD_SERVER),
    # Saving, and sending again
    ("a saved write can still run out of time", S + "run.blood",
     "let until = std.num.max(s.deadline, std.sys.Clock.now() + LAST_PIECE_NS)", "let until = s.deadline", attack("saved after its time was up")),
    ("an answer that couldn't be saved is sent", W + "writer.blood",
     "    if w.ending_is_taken() { return }\n    let ended", "    if w.stage is .Ended { return }\n    let ended", answers("writes sent again")),
    ("a refusal hides an earlier success", W + "reply.blood",
     "    if w.started { fail broken(\"part of another answer was already sent\") }", "    if w.started { fail broken(\"part of another answer was already sent\") }\n    if w.refusal is .Some(_) { return }",
     answers("writes sent again")),
    ("a saved refusal comes back as a 200", W + "reply.blood",
     "    w.refusal = refusal\n", "    w.refusal = .None\n", answers("writes sent again")),
    ("a saved error forgets its kind", W + "reply.blood",
     "    to_saved(kind_number(e.kind), 0, out.view_of())?", "    to_saved(kind_number(.BadRequest), 0, out.view_of())?", BLOOD_WIRE),
    ("an answer gets two endings", W + "writer.blood",
     "        .Ended => fail broken(\"the answer had already ended\"),", "        .Ended => \",\",", BLOOD_WIRE),
    ("an error goes after a second ending that was refused", W + "writer.blood",
     "    let start = match w.stage {\n", "    w.ending = w.out.len()\n    let start = match w.stage {\n", BLOOD_WIRE),
    ("an answer whose rows were dropped ends like a whole one", W + "writer.blood",
     "        .Dropped => fail broken(\"part of it was dropped\"),", "        .Dropped => \"],\",", BLOOD_WIRE),
    ("an earlier reply can take the place of an answer that was refused", W + "reply.blood",
     "    if w.stage is .Dropped { fail broken(\"part of it was dropped\") }\n", "", BLOOD_WIRE),
    ("an error follows a whole ending that's been sent", W + "writer.blood",
     "    if w.ending_is_taken() { return }\n    w.out = std.bytes.Bytes.new()\n", "    w.out = std.bytes.Bytes.new()\n", BLOOD_WIRE),
    ("the server ends an answer that has ended", S + "run.blood",
     "if !answer.has_ended() && (try answer.finish())", "if (try answer.finish())", answers("writes sent again")),
    ("part of an answer goes before an earlier one can replace it", S + "run.blood",
     "    if s.held {", "    if false && s.held {", answers("writes sent again")),
    ("damage to a saved reply isn't noticed", W + "reply.blood",
     "    if found != checksum(", "    if false && found != checksum(", BLOOD_WIRE),
    ("any UUID will do for a write", W + "request.blood",
     "    if !hemolith.value.is_v7(id) { fail bad_write_id() }\n    id\n", "    id\n", BLOOD_WIRE),
    # What an error says about a write
    ("both marks can be true", W + "error.blood",
     "    if maybe_done { .NobodyKnows } else if settled { .ItNeverWillHappen }", "    if settled { .ItNeverWillHappen } else if maybe_done { .NobodyKnows }", BLOOD_WIRE),
    ("a missing mark is taken to mean that nothing happened", W + "error.blood",
     "maybe_done ?? true)", "maybe_done ?? false)", BLOOD_WIRE),
    ("a reused ID settles the write", W + "reply.blood",
     " || code == \"write_id_reused\"\n", "\n", BLOOD_WIRE),
    ("a saved refusal isn't settled", W + "reply.blood",
     "says(!is_about_the_id(e.code), e.maybe_done())", "says(false, e.maybe_done())", answers("writes sent again")),
    ("the first reply differs from the next", S + "stand_in/stand_in.blood",
     "        answer.send_again(saved.view_of())?\n        return\n", "        fail e.clone()\n", answers("writes sent again")),
    ("a damaged reply reads as if nothing happened", W + "reply.blood",
     "with a new write_id.\").with_maybe_done()", "with a new write_id.\")", answers("writes sent again")),
    ("a late success turns into running out of time", S + "run.blood",
     "        .Ok(_) => if !answer", "        .Ok(_) => if std.sys.Clock.now() >= s.deadline { .Some(out_of_time()) } else if !answer", answers("saving slowly")),
    ("a full disk is a 500", S + "reply.blood", "        .Full => 507,", "        .Full => 500,", answers("saving slowly")),
    ("a mistake that changed nothing is a 500", S + "reply.blood",
     "        .Busy | .Broken | .NotSent => 503,", "        .Busy => 503,\n        .Broken | .NotSent => 500,", answers("saving slowly")),
    ("the server's own reason to stop hides that nobody knows", S + "run.blood",
     "        .Err(e) => .Some(if", "        .Err(e) => .Some(if s.over is .Some(ours) { ours.clone() } else if", answers("saving slowly")),
    ("stopping turns a success into an error", S + "run.blood",
     "        .Ok(_) => if !answer", "        .Ok(_) => if phase(shared) >= STOPPING { .Some(server_stopping()) } else if !answer", answers("saving slowly")),
    ("an answer that was never whole reads as if nothing happened", W + "error.blood",
     "Look at the data.\").with_maybe_done()", "Look at the data.\")", answers("saving slowly")),
    ("every 503 says to try again", S + "run.blood",
     "again = may_send_again(r) }", "again = true }", answers("failures")),
    # Memory that requests share
    ("memory isn't given back after an error", S + "run.blood",
     "    if fits { give_back(mut room, shared) }\n",
     "    if answer.refusal().is_none() { give_back(mut room, shared) } else { room.reading = 0 }\n", attack("every way out gives memory back")),
    ("memory is taken after the request has started", S + "run.blood",
     "    let ran = run_it(fd, mut c, move ready, mut s, mut answer, mut room, shared)\n",
     "    let cost = room.reading\n    shared.free.reading.release(cost)\n    room.reading = 0\n    let ran = run_it(fd, mut c, move ready, mut s, mut answer, mut room, shared)\n    if shared.free.reading.try_acquire(cost) { room.reading = cost }\n",
     attack("more memory than there is")),
    ("a structure counts as an ordinary request", S + "room.blood",
     "    if kind == .Structure {\n", "    if false && kind == .Structure {\n", attack("two structures at once")),
    ("a structure is read like a query", S + "head.blood",
     'if target == b"/structure" { .Structure }', 'if target == b"/structure" { .Query }', attack("two structures at once")),
    ("a body's copies aren't counted", S + "room.blood",
     "bytes.saturating_mul(3).", "(bytes / 2).", attack("bodies cost what is counted")),
    ("small parameters count for nothing", S + "room.blood",
     "priv const PARAMETER_COST: u64 = 160", "priv const PARAMETER_COST: u64 = 0", attack("bodies cost what is counted")),
    ("room for open files is made while it serves", S + "server.blood",
     "    make_room_for_files(settings)?\n", "", attack("600 connections")),
    ("it listens before every thread has started", S + "server.blood",
     "while shared.started.load(.Acquire) < wanted {", "while shared.started.load(.Acquire) < 1 {", BLOOD_SERVER),
    ("a small request waits for the big ones", S + "room.blood",
     "    if cost > s.small_reading_bytes {", "    if cost > 0 {", attack("more memory than there is")),
    ("a total can be too small for one request", S + "settings.blood",
     "std.num.max(s.query_reading_bytes, s.structure_reading_bytes), LARGEST", "1, LARGEST", BLOOD_SERVER),
    # A place for each request, and work beside them
    ("every request has the same place", S + "run.blood",
     "let place = room.place ?? 0", "let place: u64 = 0", attack("places are never shared")),
    ("a place isn't given back", S + "room.blood",
     "        give_place(shared.free.places, place)\n", "", attack("places are never shared")),
    ("a place is given back before the request ends", S + "run.blood",
     "    let s = Sending {", "    give_place(shared.free.places, ready.work.place)\n    let s = Sending {", attack("places are never shared")),
    ("upkeep isn't called at the end", S + "upkeep.blood",
     "        if last { return }\n        last = shared.over.acquire_timeout(1, std.time.millis(UPKEEP_PAUSE_MS))\n", "        if shared.over.acquire_timeout(1, std.time.millis(UPKEEP_PAUSE_MS)) { return }\n        if last { return }\n", attack("upkeep once more")),
    ("upkeep ends before the last request", S + "server.blood",
     ("        for t in move tasks { std.tasks.Task.join_ok(move t) }\n        shared.over.release(1)\n        std.tasks.Task.join_ok(move upkeep)\n",),
     ("        shared.over.release(1)\n        std.tasks.Task.join_ok(move upkeep)\n        for t in move tasks { std.tasks.Task.join_ok(move t) }\n",), attack("stopping ends a long request")),
    ("two threads call upkeep", S + "server.blood",
     ("        let upkeep = fork { keep_up(shared) }\n", "        std.tasks.Task.join_ok(move upkeep)\n", "        shared.over.release(1)\n"),
     ("        let upkeep = fork { keep_up(shared) }\n        let second = fork { keep_up(shared) }\n", "        std.tasks.Task.join_ok(move upkeep)\n        std.tasks.Task.join_ok(move second)\n", "        shared.over.release(2)\n"),
     attack("upkeep once more")),
    ("upkeep ends when it fails", S + "upkeep.blood",
     "        if last { return }\n", "        if last || trouble.said.is_some() { return }\n", attack("upkeep beside requests")),
    # The log
    ("requests wait for the log", S + "log.blood",
     "    if wake { log.wake.release(1) }\n", "    if wake { log.wake.release(1) }\n    while (log.waiting.with() { mut w => w.text.len() > LOG_SOON_BYTES }) { std.sys.Clock.sleep(std.time.millis(1)) }\n", attack("a log that nobody reads")),
    ("the log can fill the memory", S + "log.blood",
     "    if w.text.len() + line.len() + 1 > most { w.left_out += 1; return false }\n", "", attack("a log that nobody reads")),
    ("lines that are left out aren't counted", S + "log.blood",
     "w.left_out += 1; return false", "return false", attack("a log that nobody reads")),
    ("stopping waits for a stuck log", S + "log.blood",
     "            if now >= until { return false }\n", "", attack("a log that nobody reads")),
    ("a slow reader of the log decides how long stopping takes", S + "log.blood",
     "        if log.ended.load(.Acquire) {\n            let now", "        if !has_room && log.ended.load(.Acquire) {\n            let now", attack("a log that's read slowly")),
    ("the last lines are lost", S + "log.blood",
     "        let last = log.ended.load(.Acquire)\n", "        let last = log.ended.load(.Acquire)\n        if last { break }\n", attack("a log that's read too late")),
    ("a closed log ends the server", S + "log.blood",
     "std.sys.Stdio.write_err_bytes_no_sigpipe(lines[at..end])", "std.sys.Stdio.write_err_bytes(lines[at..end])", attack("a log that nobody reads")),
    ("each piece of the log leaves a file open", S + "log.blood",
     """    let .Some(poll) = std.mem.take(mut out.poll) else { return true }
    let has_room = wait_on(mut poll, mut out, log)
    out.poll = .Some(poll)
    has_room
}

priv fn wait_on(mut poll: std.sys.Poller, mut out: Out, log: Log) -> bool needs { std.sys.Clock, std.sys.Poll } {
""", "    let .Some(poll) = out.poll else { return true }\n", attack("every file is closed again")),
    # Open files
    ("it doesn't say that it can't accept", S + "server.blood",
     "note_taking(shared, .Some(e.kind.message())); ACCEPT_PAUSE_NS", "ACCEPT_PAUSE_NS", attack("no open files left")),
    ("it doesn't say that it can't watch a connection", S + "connection.blood",
     "catch { e => { note_taking(shared, .Some(e.kind.message())); return } }", "catch { std.sys.IoError { .. } => return }", BLOOD_SERVER),
    ("it doesn't say why a connection can't be watched", S + "connection.blood",
     ".Err(e) => .Some(e.kind.message()) })\n", ".Err(_) => .None })\n", BLOOD_SERVER),
    ("every connection that can't be taken is a line in the log", S + "upkeep.blood",
     "if now.saturating_sub(t.said_at) < pause { t.more += 1; return .None }", "if now.saturating_sub(t.said_at) < pause { t.more += 1 }", attack("no open files left")),
    ("trouble that comes and goes fills the log", S + "upkeep.blood",
     " || now.saturating_sub(t.failed_at) < t.calm_ns", "", ("blood", "hemolith/server/upkeep_tests.blood")),
    ("a connection's files aren't all counted", S + "server.blood",
     "let wanted = 3 * settings", "let wanted = 2 * settings", attack("the table of open files stays as long")),
    # Stopping
    # Who may do what, looked at once
    ("a dropped table's permissions still count", A,
     "        if !is_table(table) { continue }\n", "", BLOOD_ALLOWED),
    ("only one role counts for each table", A,
     "            allowed = allowed | t.allowed\n", "", BLOOD_ALLOWED),
    ("a permission in another database counts", A,
     ".Table { database, table } if database == a.database =>", ".Table { table, .. } =>", BLOOD_ALLOWED),
    ("being able to change rows isn't being able to change anything", A,
     "let changes = ADD | CHANGE | DELETE | STRUCTURE", "let changes = STRUCTURE", BLOOD_ALLOWED),

    # Whose write it is, and who may write
    ("the login is left out of the fingerprint", S + "rights.blood",
     "    before.push_u64_le(number)\n", "", rights("replies stay with their login")),
    ("a login's name is in the fingerprint, and not its number", S + "connection.blood",
     "take_write_id(mut request, login.number(), kind)", "take_write_id(mut request, std.bytes.load_u64_le(std.crypto.sha256(outcome.user.clone() ?? \"\"), 0), kind)", rights("a new user with an old name")),
    ("the database is left out of the fingerprint", W + "request.blood",
     "    std.json.push_str(mut out, r.database)\n", "    if r.write_id.is_none() { std.json.push_str(mut out, r.database) }\n", rights("replies stay with their login")),
    ("the path is left out of the fingerprint", S + "rights.blood",
     "    before.push_byte(match kind { .Query => 0, .Structure => 1 })\n", "", rights("replies stay with their login")),
    ("the row limit is left out of the fingerprint", W + "request.blood",
     "    push_limit(mut out, \"row_limit\", r.row_limit)?\n", "    if r.write_id.is_none() { push_limit(mut out, \"row_limit\", r.row_limit)? }\n", rights("replies stay with their login")),
    ("read_only is left out of the fingerprint", W + "request.blood",
     "    if r.read_only { out", "    if r.read_only && r.write_id.is_none() { out", rights("replies stay with their login")),
    ("read_only is lost on the way", W + "request.blood",
     "read_only: read_only ?? false,", "read_only: false,", answers("only reading")),
    ("the order of the parameters changes the fingerprint", W + "request.blood",
     "    let order = name_order(r.parameters)\n    let hash", "    let order: Vec<u64> = [i for i in 0..r.parameters.len()]\n    let hash", rights("replies stay with their login")),
    ("a login that only reads can send a write with an ID", S + "rights.blood",
     "if request.write_id.is_some() && !allowed.can_change_any() {", "if request.write_id.is_some() && false {", rights("readers save nothing")),
    ("a login that can't change the structure can use /structure", S + "rights.blood",
     "if kind == .Structure && !allowed.can_change_structure() {", "if kind == .Structure && false {", rights("readers save nothing")),
    ("a dropped table still lets a login write", A,
     "        if !is_table(table) { continue }\n", "", rights("readers save nothing")),
    ("a hidden database gets a refusal of its own", S + "rights.blood",
     "    if !usable { fail unknown_database(name, earlier) }\n", "    if !usable { fail refuse(403, .NotAllowed, \"missing_permission\", \"This login can't use '$name'.$earlier\") }\n", rights("hidden looks missing")),
    ("a refusal doesn't say that an earlier try may have happened", S + "rights.blood",
     "\" If this write was sent before, it may have happened then.\"", "\"\"", rights("readers save nothing")),
    ("the server looks at the permissions again before it runs the request", S + "run.blood",
     "    ready.work.place = place\n", "    if Database.allowed(ready.work.by, ready.work.request.database) is .Some(now) { ready.work.allowed = now }\n    ready.work.place = place\n",
     rights("one look for one request")),
    ("permissions are asked for again half way", S + "stand_in/stand_in.blood",
     ("may_now(work, need)\n", "may_now(work: hemolith.server.Work, need: hemolith.access.Need) -> bool { work.allowed.may(need) }"),
     ("may_now(work, need, kept)\n", "may_now(work: hemolith.server.Work, need: hemolith.access.Need, kept: std.sync.Shared<Kept>) -> bool {\n"
      "    kept.with() { k => k.users.allowed(work.by, need_database(need), { _: u32 => true }).may(need) }\n}\n"
      "priv fn need_database(need: hemolith.access.Need) -> u32 { match need { .Rows { database, .. } => database, .Structure { database } => database, .Export { database } => database } }"),
     rights("one look for one request")),
    ("a query isn't stopped by a new password while its body arrives", S + "rights.blood",
     "    if !works { fail .Refused(bad_login()) }\n", "", manage("slow query with an old password")),
    ("an old password can still find out which databases there are", S + "rights.blood",
     ".None => still_works(login) }", ".None => true }", manage("slow query with an old password")),
    ("a query isn't stopped by a new password while it waits", S + "run.blood",
     "let works = !room.waited || inside", "let works = true || inside", manage("query waits with an old password")),
    ("nobody notices that a request had to wait", S + "room.blood",
     "    waited = true\n", "", manage("query waits with an old password")),
    ("a new password doesn't count as another one", A,
     "            u.replaced += 1\n", "", manage("slow query with an old password")),
    ("the same password again stops requests", A,
     "if u.id == id && u.hash != hash {", "if u.id == id {", manage("slow query with an old password")),
    ("someone new with the same name gets the old login", A,
     ".Some(u) => u.replaced == by.replaced, .None => false }", ".Some(u) => u.replaced == by.replaced, .None => true }", BLOOD_ALLOWED),
    ("a blocked delete doesn't say that there's more", W + "error.blood",
     "value: .Bool(hidden_blockers) }", "value: .Bool(false) }", rights("a blocked delete")),

    # Managing: a change that's saved, and the only one at that moment
    ("two changes are made at once", S + "users.blood",
     "    if !u.turn.acquire_timeout(1, std.time.nanos(until.saturating_sub(std.sys.Clock.now()))) { return .Err(other_changes()) }\n    defer u.turn.release(1)\n", "", manage("two at once")),
    ("a change works before it's saved", S + "users.blood",
     "    let saved = try Management.save_users(bytes.view_of())\n", "    show(u, next.clone())\n    let saved = try Management.save_users(bytes.view_of())\n", manage("nothing early")),
    ("a change that wasn't saved is confirmed", S + "users.blood",
     "        if !e.maybe_done() { return .Err(Refusal { status: status_of(e.refusal()), error: e }) }\n", "        if !e.maybe_done() { return edited }\n", BLOOD_USERS),
    ("the old state isn't saved again", S + "users.blood",
     "        if (try settle(u)) is .Ok(_) { return .Err(undone()) }\n", "        if !is_sure(u) { return .Err(undone()) }\n", BLOOD_USERS),
    ("saving the old state fails, and the answer is sure that nothing changed", S + "users.blood",
     "        if (try settle(u)) is .Ok(_) { return .Err(undone()) }\n", "        let _ = try settle(u)\n        if !e.code.is_empty() { return .Err(undone()) }\n", manage("saving fails")),
    ("a refused change is saved", S + "users.blood",
     "    if edited is .Err(_) { return edited }\n", "", BLOOD_USERS),
    ("a change waits for its turn without end", S + "users.blood",
     "std.time.nanos(until.saturating_sub(std.sys.Clock.now()))", "std.time.nanos((until + 1_000_000_000_000).saturating_sub(std.sys.Clock.now()))", manage("waiting ends")),
    ("a list waits for a change", S + "manage.blood",
     "only_looks(ready.wanted) && is_sure(users) && (", "only_looks(ready.wanted) && is_sure(users) && false && (", manage("waiting ends")),
    ("a list is answered while nobody knows what's saved", S + "manage.blood",
     "only_looks(ready.wanted) && is_sure(users) && (", "only_looks(ready.wanted) && (", manage("saving fails")),
    ("a change goes ahead while nobody knows what's saved", S + "manage.blood",
     "                else if (try settle(users)) is .Err(why) { .Err(why) }\n", "", manage("saving fails")),
    ("the server forgets that nobody knows what's saved", S + "users.blood",
     "        u.unsure.store(true, .Release)\n", "", BLOOD_USERS),
    ("the server never tries again by itself", S + "upkeep.blood",
     "{ settle_users() }", "{ !last || settle_users() }", manage("unsure settles itself")),
    ("trying again waits for a change that's running", S + "manage.blood",
     "with_turn(users, std.sys.Clock.now()) { try settle(users) }", "with_turn(users, std.sys.Clock.now() + 10_000 * MS) { try settle(users) }", manage("unsure settles itself")),
    ("stopping leaves something else on the disk", S + "upkeep.blood",
     "{ settle_users() }", "{ last || settle_users() }", manage("unsure settles itself")),
    ("a change goes ahead after its client has left", S + "manage.blood",
     "if stop() is .Some(why) { .Err(why) }", "if stop() is .Some(why) && false { .Err(why) }", manage("given up")),
    ("a client that sent more before it left counts as waiting", S + "manage.blood",
     "!still_waits(fd, mut c)", "has_left(fd, mut c)", manage("given up")),
    ("a client that sent more than can be read counts as waiting", S + "socket.blood",
     "{ return e.kind is .WouldBlock } },\n        }\n    }\n    false\n", "{ return e.kind is .WouldBlock } },\n        }\n    }\n    true\n", manage("given up")),
    ("a client may send one byte more than the README says", S + "socket.blood",
     "    while c.rx.len() < READ_BYTES {\n        let got", "    while c.rx.len() <= READ_BYTES {\n        let got", manage("sent with it")),
    ("a client that has left still gets an answer", S + "manage.blood",
     "            if left { return false }\n", "", manage("given up")),
    ("a change begins when the server has to stop", S + "manage.blood",
     "if phase(shared) >= STOPPING { .Some(", "if phase(shared) >= STOPPING && false { .Some(", manage("stopping")),
    ("a change that waits is dropped as soon as the server begins to stop", S + "manage.blood",
     "if phase(shared) >= STOPPING { .Some(", "if phase(shared) >= FINISHING { .Some(", manage("stopping slowly")),
    ("the log hides that a change was saved after its client had left", S + "manage.blood",
     "        if worked { outcome.code", "        if worked && false { outcome.code", manage("own password and no answer")),
    ("managing doesn't count as a running request", S + "manage.blood",
     "shared) is .Some(e) { .Some(Refusal {", "shared) is .Some(e) && false { .Some(Refusal {", manage("other limits")),
    ("the login isn't checked again once it's its turn", S + "manage.blood",
     ("        answer = if entered is .Err(why) { .Err(why) }\n", "mut s => try edit_and_write(mut s, ready, write) }", "write: |hemolith.wire.Managed| -> Option<Refusal>) -> hemolith.wire.Managed\n", "    let done = edit(mut s, ready)?\n", "priv fn edit(mut s: hemolith.access.State, ready: ReadyToManage) ->", "    let by = enter(s, ready)?\n    // Logging in"),
     ("        let .Ok(first) = entered else { answer = .Err(bad_login()); return }\n        answer = if false { .Err(bad_login()) }\n", "mut s => try edit_and_write(mut s, ready, write, first) }", "write: |hemolith.wire.Managed| -> Option<Refusal>, by: hemolith.access.Login) -> hemolith.wire.Managed\n", "    let done = edit(mut s, ready, by)?\n", "priv fn edit(mut s: hemolith.access.State, ready: ReadyToManage, by: hemolith.access.Login) ->", "    // Logging in"),
     manage("waiting with an old password")),
    ("the login isn't checked again before a database is made", S + "manage.blood",
     "    let _ = look_at(users) { s => try enter(s, ready) }?\n    let there", "    let there", manage("waiting with an old password")),
    ("an old request goes on as someone new with the same login", S + "manage.blood",
     "    if by.number() != ready.number { fail bad_login() }\n", "", manage("someone else with the same login")),
    ("databases are listed in any order", S + "manage.blood",
     "for d in in_order(databases_now()?)]", "for d in databases_now()?]", manage("odd names")),
    ("anyone can have files made for a new database", S + "manage.blood",
     ("        let entered = look_at(users) { s => try enter(s, ready) }\n", "        else if (try prepare_files(users, ready, stop)) is .Err(why) { .Err(why) }\n", "    let _ = look_at(users) { s => try enter(s, ready) }?\n    check_new_name"),
     ("        let ready_files = try prepare_files(users, ready, stop)\n        let entered = look_at(users) { s => try enter(s, ready) }\n", "        else if ready_files is .Err(why) { .Err(why) }\n", "    check_new_name"), manage("files come first")),
    ("files are made for a name that's taken", S + "manage.blood",
     "    check_new_name(ready.wanted, there, database)?\n    if (try", "    if (try", manage("files come first")),
    ("everyone waits while a new database's files are made", S + "manage.blood",
     ("        else if (try prepare_files(users, ready, stop)) is .Err(why) { .Err(why) }\n", "    let _ = look_at(users) { s => try enter(s, ready) }?\n    let there"),
     ("", "    let _ = look_at(users) { s => try enter(s, ready) }?\n    prepare_files(users, ready, { => .None })?\n    let there"), manage("files come first")),
    ("files are made while nobody knows what's saved", S + "manage.blood",
     "    if !is_sure(users) { return }\n", "", manage("files come first")),
    ("files are made while nobody is sure of the databases", S + "manage.blood",
     "    let there = databases_now()?\n    // Whoever", "    let there = databases_now() ?? []\n    // Whoever", manage("unsure databases")),
    ("files are made for a client that has left", S + "manage.blood",
     "    if stop() is .Some(why) { fail why }\n    let there", "    let there", manage("files for nobody")),
    ("a client that left while files were made gets an answer", S + "manage.blood",
     "        if stop() is .Some(why) { fail why }\n        fail did_nothing(e)", "        fail did_nothing(e)", manage("files come first")),
    ("an ordinary user waits like a manager", S + "manage.blood",
     "if kind == .Some(.Ordinary) || (needs_admin", "if (needs_admin", manage("waiting ends")),
    ("asking for databases can end in maybe", S + "manage.blood",
     "Management.databases() catch { e => fail did_nothing(e) }", "Management.databases() catch { e => fail passed_on(e) }", manage("unsure databases")),
    ("asking for tables can end in maybe", S + "manage.blood",
     "Management.tables(database) catch { e => fail did_nothing(e) }", "Management.tables(database) catch { e => fail passed_on(e) }", manage("tables by name")),
    ("stopping hides that nobody knows what's saved", S + "upkeep.blood",
     "if last && !sure {", "if last && !sure && false {", manage("unsure settles itself")),
    ("a request can say a password twice", W + "manage.blood",
     "fill(mut f.password, key, field_text(mut s, key)?)?", "f.password = .Some(field_text(mut s, key)?)", BLOOD_WIRE),
    ("a request can say a role twice", W + "manage.blood",
     "fill(mut f.role, key, field_text(mut s, key)?)?", "f.role = .Some(field_text(mut s, key)?)", BLOOD_WIRE),
    ("a request can say a database twice", W + "manage.blood",
     "fill(mut f.database, key, field_text(mut s, key)?)?", "f.database = .Some(field_text(mut s, key)?)", BLOOD_WIRE),
    ("the name isn't checked again after making files", S + "manage.blood",
     "            check_new_name(ready.wanted, there, database)?\n", "", manage("files come first")),
    ("failing to make files looks as if there may be a database", S + "manage.blood",
     "        fail did_nothing(e)\n    }", "        fail passed_on(e)\n    }", manage("files come first")),
    ("tables are taken to be in order", S + "manage.blood",
     "in_order(tables_now(database)?)", "tables_now(database)?", manage("tables by name")),
    ("databases that nobody is sure of are left out", S + "manage.blood",
     "Management.databases() catch { e => fail did_nothing(e) }", "Management.databases() catch { _ => [] }", manage("unsure databases")),
    ("tables that can't be read are left out", S + "manage.blood",
     "Management.tables(database) catch { e => fail did_nothing(e) }", "Management.tables(database) catch { _ => [] }", manage("tables by name")),
    ("what still allows something is listed twice", S + "manage.blood",
     "if !left.contains(way) { left.push(way) }", "left.push(way)", manage("tables by name")),
    ("a list that waited goes on with the old login", S + "manage.blood",
     ("        answer = if entered is .Err(why) { .Err(why) }\n", "(look_beside_changes(users, ready))", "else if only_looks(ready.wanted) { look_at(users) { s => try look(s, ready) } }",
      "priv fn look_beside_changes(users: Users, ready: ReadyToManage) ->", ".Some(look_at(users) { s => try look(s, ready) })", "look_while_same(users) { s => try look(s, ready) }",
      "priv fn look(s: hemolith.access.State, ready: ReadyToManage) ->", "    let by = enter(s, ready)?\n    match ready.wanted {"),
     ("        let .Ok(first) = entered else { answer = .Err(bad_login()); return }\n        answer = if false { .Err(bad_login()) }\n", "(look_beside_changes(users, ready, first))", "else if only_looks(ready.wanted) { look_at(users) { s => try look(s, ready, first) } }",
      "priv fn look_beside_changes(users: Users, ready: ReadyToManage, first: hemolith.access.Login) ->", ".Some(look_at(users) { s => try look(s, ready, first) })", "look_while_same(users) { s => try look(s, ready, first) }",
      "priv fn look(s: hemolith.access.State, ready: ReadyToManage, by: hemolith.access.Login) ->", "    match ready.wanted {"), manage("lists with an old password")),

    # Managing: a list is what there was at one moment
    ("a database that goes during a list only takes its tables with it", S + "manage.blood",
     "    Names { databases: in_order(databases_now()?), tables }\n", "    Names { databases: first, tables }\n", manage("a database goes during a list")),
    ("a list has the roles from before a change and the databases from after it", S + "users.blood",
     "        if u.changes.load(.Acquire) == before { return .Some(found) }\n", "        if u.changes.load(.Acquire) >= before { return .Some(found) }\n", manage("a list is from one moment")),
    ("a change to the roles isn't counted", S + "users.blood",
     "    let _ = u.changes.fetch_add(1, .AcqRel)\n", "", BLOOD_LISTS),
    ("the last try at a list is good enough", S + "users.blood",
     "        if u.changes.load(.Acquire) == before { return .Some(found) }\n    }\n    .None\n", "        if u.changes.load(.Acquire) == before { return .Some(found) }\n    }\n    .Some(look_at(u, body))\n", manage("a list that keeps changing")),
    ("a list starts again without end", S + "users.blood",
     "priv const MOST_LOOKS: u64 = 3\n", "priv const MOST_LOOKS: u64 = 1_000_000\n", manage("a list that keeps changing")),
    ("a list asks for the tables of databases that went long ago", S + "manage.blood",
     "if tables.contains(database) || name_of(first, database) is .None { continue }", "if tables.contains(database) { continue }", BLOOD_LISTS),
    ("a list of databases goes on after its admin was removed", S + "manage.blood",
     "    if ready.wanted is .ListUsers { return", "    if ready.wanted is .ListUsers || ready.wanted is .ListDatabases { return", manage("asked before they left")),
    ("someone who was removed hears which names are taken since", S + "manage.blood",
     "    let _ = look_at(users) { s => try enter(s, ready) }?\n    check_new_name", "    check_new_name", manage("asked before they left")),
    ("a new password works while nobody knows whether it's saved", S + "users.blood",
     "        return .Err(Refusal { status: 500, error: e })\n", "        show(u, move next)\n        return .Err(Refusal { status: 500, error: e })\n", manage("own password and no answer")),

    # Managing: more on requests and databases
    ("a request to manage can't come in chunks", S + "connection.blood",
     "let read = if head.chunked { read_chunks(fd, mut c, path, mut room, until, shared) { body => try hemolith.wire.read_manage(body) }? }", "let read = if head.chunked && false { read_chunks(fd, mut c, path, mut room, until, shared) { body => try hemolith.wire.read_manage(body) }? }", manage("in pieces")),
    ("the connection is cut while the client still sends", S + "manage.blood",
     "    if !keep { linger(fd, mut c, LINGER_MS, shared) }\n", "", manage("a clean end")),
    ("what stands for a list of roles isn't read as JSON", W + "manage.blood",
     "{ skip_other(mut s)?; fail bad_field(field, \"'$field' has to be a list of names", "{ fail bad_field(field, \"'$field' has to be a list of names", manage("nothing stops it")),
    ("what stands for a role isn't read as JSON", W + "manage.blood",
     "{ skip_other(mut s)?; fail bad_field(field, \"Each name", "{ fail bad_field(field, \"Each name", manage("nothing stops it")),
    ("what stands for a list of permissions isn't read as JSON", W + "manage.blood",
     "{ skip_other(mut s)?; fail bad_field(field, \"'$field' has to be a list, such", "{ fail bad_field(field, \"'$field' has to be a list, such", manage("nothing stops it")),
    ("what stands for a permission isn't read as JSON", W + "manage.blood",
     "{ skip_other(mut s)?; fail bad_permission(", "{ fail bad_permission(", manage("nothing stops it")),
    ("a permission can say something twice", W + "manage.blood",
     ("fill(mut allow, key, field_text(mut s, key)?)?", "fill(mut table, key, field_text(mut s, key)?)?"), ("allow = .Some(field_text(mut s, key)?)", "table = .Some(field_text(mut s, key)?)"), BLOOD_WIRE),
    ("two databases get the same name", S + "manage.blood",
     "if number_of(there, name) is .Some(_) { fail", "if number_of(there, name) is .Some(_) && false { fail", manage("sent again")),

    # Managing: who may, and what a refusal gives away
    ("a manager can list databases", S + "manage.blood",
     (" | .ListUsers | .ListRoles => false,", " | .ListDatabases => true,"), (" | .ListDatabases | .ListUsers | .ListRoles => false,", " => true,"), manage("refusals hide names")),
    ("a manager can make databases", S + "manage.blood",
     (" | .ListUsers | .ListRoles => false,", "            | .CreateDatabase { .. } |"), (" | .CreateDatabase { .. } | .ListUsers | .ListRoles => false,", "            |"), manage("refusals hide names")),
    ("a grant looks for the database before it looks at who asks", S + "manage.blood",
     (" | .ListUsers | .ListRoles => false,", " | .Grant { .. } | .Revoke { .. }\n"), (" | .Grant { .. } | .ListUsers | .ListRoles => false,", " | .Revoke { .. }\n"), manage("refusals hide names")),
    ("a revoke looks for the database before it looks at who asks", S + "manage.blood",
     (" | .ListUsers | .ListRoles => false,", " | .Grant { .. } | .Revoke { .. }\n"), (" | .Revoke { .. } | .ListUsers | .ListRoles => false,", " | .Grant { .. }\n"), manage("refusals hide names")),
    ("someone who can't change anything waits for a turn like everyone else", S + "manage.blood",
     "if entered is .Err(why) { .Err(why) }", "if entered is .Err(why) && false { .Err(why) }", manage("waiting ends")),
    ("a manager counts as an admin", A,
     ".Manager { .. } => .Manager, .Ordinary { .. } => .Ordinary })", ".Manager { .. } => .Admin, .Ordinary { .. } => .Ordinary })", BLOOD_KIND),

    # Managing: what's asked for, and what's said
    ("leaving out the table means all of them", W + "manage.blood",
     "(.None, .Some(true)) => .Rows {", "(.None, _) => .Rows {", BLOOD_WIRE),
    ("leaving out the database means all of them", W + "manage.blood",
     "(.None, .Some(true)) => .Export {", "(.None, _) => .Export {", BLOOD_WIRE),
    ("a field that the action doesn't have is ignored", W + "manage.blood",
     "    if left.len() > 0 { fail", "    if false && left.len() > 0 { fail", BLOOD_WIRE),
    ("the start of an answer about managing passes for all of it", W + "managed.blood",
     "    if !complete { fail AnswerError.Incomplete }\n", "", BLOOD_WIRE),
    ("a password that no login can use is accepted", S + "manage.blood",
     "    if password_length(ready.wanted) > MAX_PASSWORD_BYTES {", "    if password_length(ready.wanted) > 1_000_000 {", manage("nothing stops it")),
    ("the longest password is refused", S + "manage.blood",
     "    if password_length(ready.wanted) > MAX_PASSWORD_BYTES {", "    if password_length(ready.wanted) >= MAX_PASSWORD_BYTES {", manage("nothing stops it")),
    ("a password that no login can use can replace one", S + "manage.blood",
     " | .ReplacePassword { password: .Some(p), .. } => p.len()", " => p.len()", manage("nothing stops it")),
    ("an error has the password in it", W + "manage.blood",
     "        else if key == \"password\" { fill(", "        else if key == \"password\" && f.password is .Some(was) { fail bad_field(key, \"The password is '$was' already.\") }\n        else if key == \"password\" { fill(", manage("passwords stay secret")),
    ("the log has a new password", S + "manage.blood",
     ".Ok(managed) => if body.is_empty() { write_answer(managed, mut body, mut room, shared) } else { .None },",
     ".Ok(managed) => { if managed is .Password(text) { outcome.code = text.clone() }; if body.is_empty() { write_answer(managed, mut body, mut room, shared) } else { .None } },", manage("passwords stay secret")),
    ("what still allows something is worked out too early", S + "manage.blood",
     "        for p in given { let _ = s.revoke(by, role, p) catch { e => fail refusal_for(e) } }\n", "", manage("tables by name")),
    ("a dropped table's permission is listed under the next table's name", S + "manage.blood",
     "if at < list.len() && list[at].number == number {", "if at < list.len() {", manage("tables by name")),
    ("a request to manage can be as big as a structure", S + "settings.blood",
     ".Manage => s.max_manage_body_bytes }", ".Manage => s.max_structure_body_bytes }", manage("nothing stops it")),
    ("an answer that nobody is sure of isn't a 500", S + "users.blood",
     "return .Err(Refusal { status: 500, error: e })", "return .Err(Refusal { status: 503, error: e })", manage("saving fails")),
    ("a new database gets the number of one that was removed", S + "stand_in/registry.blood",
     "            r.list.push(Shop { number: r.next, name: name.clone(), next_table: 1, tables: [] })\n            r.next += 1\n",
     "            let most: u32 = 0\n            for d in r.list { if d.number > most { most = d.number } }\n            r.list.push(Shop { number: most + 1, name: name.clone(), next_table: 1, tables: [] })\n            r.next = most + 2\n",
     manage("databases come and go")),
    ("a request runs in a new database that took the old one's name", S + "stand_in/stand_in.blood",
     "may: work.allowed.may(.Rows { action: .Add, database, table: 1 })", "may: work.allowed.may(.Rows { action: .Add, database: 1, table: 1 })", manage("between looking and running")),
    ("stopping doesn't wait for requests", S + "server.blood",
     "let until = std.sys.Clock.now() + settings.stop_time_ms * MS", "let until = std.sys.Clock.now()", attack("stopping lets a request finish")),
    ("stopping never ends a long request", S + "server.blood",
     "        shared.phase.store(STOPPING, .Release)\n", "", attack("stopping ends a long request")),
    ("a waiting request doesn't hear that the server is stopping", S + "room.blood",
     "if left <= LOOK_NS || phase(shared) >= FINISHING { return false }", "if left <= LOOK_NS { return false }", attack("waiting for a turn")),
    ("a request can wait for longer than its own time", S + "room.blood",
     "let until = std.num.min(std.sys.Clock.now() + s.turn_wait_ms * MS, deadline)", "let until = std.sys.Clock.now() + s.turn_wait_ms * MS", attack("waiting for a turn")),
    ("a request that got its turn too late still runs", S + "room.blood",
     "    room.place = .Some(take_place(shared.free.places))\n    too_late(deadline, shared)\n", "    room.place = .Some(take_place(shared.free.places))\n    .None\n", BLOOD_SERVER),

    # What a client that has gone, or a big request, leaves behind
    ("a client that only closes its own side isn't noticed", S + "stop.blood",
     "std.sys.Interest.of(.Readable)", "std.sys.Interest.of(.Writable)", attack("a client that has gone")),
    ("bytes that wait hide that a client has gone", S + "socket.blood",
     "    for e in events { if e.hangup || e.error { return true } }\n", "    for e in events { if !e.readable && (e.hangup || e.error) { return true } }\n", attack("a client that has gone")),
    ("a client that left while it waited for its turn is still served", S + "run.blood",
     "        if has_left(fd, mut c) { s.cut = true; return .Some(client_left()) }\n", "", attack("waiting for a turn")),

    # Telling a request to stop
    ("a walk goes on when the server has to stop", S + "stop.blood",
     "let stopping = phase(shared) >= STOPPING", "let stopping = false", attack("what a stopped walk says")),
    ("a write is saved although its client has left, because only the flag is looked at and it's old", S + "run.blood",
     # The second change stands for a flag that comes too late for this write.
     ("        if has_left(fd, mut c) { s.cut = true; return .Some(client_left()) }\n", "is .Some(why) { return .Some(our_reason(why)) }"),
     ("", "is .Some(why) && why != .ClientLeft { return .Some(our_reason(why)) }"), attack("just before the save")),
    ("a write that's running when the server stops only hears it from the flag", S + "run.blood",
     ("    if phase(shared) >= STOPPING { return .Some(server_stopping()) }\n    let now", "is .Some(why) { return .Some(our_reason(why)) }"),
     ("    let now", "is .Some(why) && why != .Stopping { return .Some(our_reason(why)) }"), attack("stopping ends a long request")),
    ("a flag is left for the next request", S + "stop.blood",
     "        s.flag.store(false, .Relaxed)\n", "", attack("nobody else is stopped")),
    ("a flag is left, and a test notices", S + "stop.blood",
     "        s.flag.store(false, .Relaxed)\n", "", BLOOD_SERVER),
    ("the flag is set after the lock is let go", S + "stop.blood",
     ("                s.flag.store(true, .Relaxed)\n", "look_at_place(shared.stoppers[i], stopping) { socket => hung_up(mut w, socket) }", "priv const WATCH_PAUSE_NS: u64 = 50 * MS\n"),
     ("", "look_late(shared.stoppers[i], stopping, mut w, shared)",
      "priv const WATCH_PAUSE_NS: u64 = 50 * MS\n\npriv fn look_late(s: Stopper, stopping: bool, mut w: Watcher, shared: Shared) needs { std.sys.Poll } {\n"
      "    look_at_place(s, stopping) { socket => hung_up(mut w, socket) }\n    let is_told = s.now.with() { mut now => now is .Told { .. } }\n"
      "    if is_told { let _ = shared.free.structures.acquire_timeout(1_000_000, std.time.millis(5)); s.flag.store(true, .Relaxed) }\n}\n"),
     attack("nobody else is stopped")),
    ("a stopped write that nobody knows about says that nothing was changed", S + "run.blood",
     "    let said = e.clone()\n", "    let said = ours.clone()\n", attack("what a stopped walk says")),
    ("a write that was saved is reported as stopped", S + "run.blood",
     "        .Ok(_) => if !answer", "        .Ok(_) => if why is .Some(reason) { .Some(our_reason(reason)) } else if !answer", attack("what a stopped walk says")),
    ("a request that was stopped gets the engine's own word for it", S + "run.blood",
     "if why is .Some(reason) && e.code == \"stopped\" {", "if why is .Some(reason) && false {", attack("what a stopped walk says")),
    ("the watcher never ends", S + "server.blood",
     "        shared.nothing_left.notify_all()\n", "", attack("stopping while idle")),
    ("the watcher waits for a request that's beginning or ending", S + "stop.blood",
     "s.now.try_with()", "s.now.with()", BLOOD_SERVER),
    ("the watcher opens a new file for each look", S + "stop.blood", "    w.poll = .Some(poll)\n", "", attack("every file is closed again")),
    ("a look that couldn't be made counts as a client that left", S + "stop.blood",
     "std.sys.Poll.open() catch { std.sys.IoError { .. } => return false } }", "std.sys.Poll.open() catch { std.sys.IoError { .. } => return true } }", attack("no files for looking")),
    ("the watcher starts after the server listens", S + "server.blood",
     ("TURNING_AWAY + 3", "        let watcher = fork { watch_requests(shared) }\n", "            say_listening(shared, address.with_port(port))\n", "        std.tasks.Task.join_ok(move watcher)\n"),
     ("TURNING_AWAY + 2", "", "            say_listening(shared, address.with_port(port))\n            std.sys.Clock.sleep(std.time.millis(300))\n            tasks.push_linear(fork { watch_requests(shared) })\n", ""),
     attack("every thread starts first")),
    ("a client that has gone is looked for while still watching for room to send", S + "socket.blood",
     "    !watch(fd, mut c, false) || is_gone(", "    is_gone(", attack("a client that has gone")),
    ("a big request's buffer stays", S + "socket.blood", "    if c.rx.cap() > 2 * READ_BYTES {", "    if false && c.rx.cap() > 2 * READ_BYTES {", BLOOD_SERVER),
    ("a big answer's buffer stays", S + "socket.blood", "    if c.tx.cap() > 2 * READ_BYTES && ", "    if false && ", BLOOD_SERVER),

    ("every connection keeps the memory of its biggest request", S + "server.blood", "limit_kept_memory() { limit, value => set_limit(limit, value) }", "true", attack("memory comes back")),
    ("every thread has a pool of memory to itself", S + "heap.blood", "POOLS: i32 = 16", "POOLS: i32 = 1_000", attack("memory comes back")),
    ("a pool of memory keeps all it gets", S + "heap.blood", "KEPT_IN_EACH_BYTES: i32 = 8_388_608", "KEPT_IN_EACH_BYTES: i32 = 1_073_741_824", attack("memory comes back")),
    ("a message calls a setting something else", S + "settings.blood", "The setting host_name is", "The setting host_names is", answers("messages name real settings")),
    ("an answer calls a setting something else", S + "head.blood", "with its host_name setting", "with its host_names setting", answers("messages name real settings")),
    ("a pool of memory keeps next to nothing", S + "heap.blood", "KEPT_IN_EACH_BYTES: i32 = 8_388_608", "KEPT_IN_EACH_BYTES: i32 = 131_072", BLOOD_SERVER),
    ("a pool of memory gives back all of its end", S + "heap.blood", "LEFT_IN_EACH_BYTES: i32 = 6_291_456", "LEFT_IN_EACH_BYTES: i32 = 0", BLOOD_SERVER),
    ("long pieces of memory are never used again", S + "heap.blood", "OWN_PIECE_BYTES: i32 = 33_554_432", "OWN_PIECE_BYTES: i32 = 1_048_576", attack("memory is used again")),
    ("nobody hears that the C library won't limit what it keeps", S + "heap.blood", "OWN_PIECE_BYTES) != 0", "OWN_PIECE_BYTES) >= 0", BLOOD_SERVER),
    ("a request's buffer stays with its connection", S + "socket.blood", "    if c.rx.cap() > 2 * READ_BYTES {", "    if false && c.rx.cap() > 2 * READ_BYTES {", attack("memory comes back")),
    ("an answer's buffer stays with its connection", S + "socket.blood", "    if c.tx.cap() > 2 * READ_BYTES && ", "    if false && c.tx.cap() > 2 * READ_BYTES && ", attack("memory comes back")),
    ("small pieces of memory stay with the server", S + "upkeep.blood", "        trim(shared, mut trimmed_at)\n", "", attack("memory comes back")),
    ("nobody says that a request has ended", S + "connection.blood", "shared.leftovers.store(true, .Release)", "shared.leftovers.store(false, .Release)", attack("memory comes back")),
    ("only the first request's memory goes back", S + "heap.blood", "!shared.leftovers.swap(false, .AcqRel) { return }", "!shared.leftovers.swap(false, .AcqRel) || trimmed_at > 0 { return }", attack("memory comes back")),
    ("memory goes back to the machine all the time", S + "heap.blood", "TRIM_PAUSE_NS: u64 = 1_000_000_000", "TRIM_PAUSE_NS: u64 = 0", BLOOD_SERVER),
    # Answers that wait for their readers
    ("answers that nobody reads can take any amount of memory", S + "room.blood",
     "    if wanted > room.answer && !shared.free.answers.try_acquire(wanted - room.answer) { return false }\n",
     "    if wanted > room.answer && !shared.free.answers.try_acquire(wanted - room.answer) { return true }\n", attack("answers that nobody reads")),
    ("a small answer needs room too", S + "room.blood",
     "    let wanted = bytes.saturating_sub(UNCOUNTED_BYTES)\n", "    let wanted = bytes\n", attack("answers that nobody reads")),
    ("a long answer is held twice while it's sent", S + "socket.blood", "    if bytes.len() > COPIED_BYTES {\n", "    if false && bytes.len() > COPIED_BYTES {\n", attack("answers that nobody reads")),
    ("an answer never gives its room back", S + "room.blood",
     "    let _ = hold_answer(mut room, 0, shared)\n    let Room {", "    let Room {", attack("answers give their room back")),
    ("one long row keeps its memory until the answer ends", W + "writer.blood", "    if w.out.cap() > KEPT_BYTES {\n", "    if false && w.out.cap() > KEPT_BYTES {\n", attack("no room for answers")),
    ("a write is saved without room for its answer, and then refused", S + "run.blood",
     "    if fits { give_back(mut room, shared) }\n",
     "    if fits { give_back(mut room, shared) } else { answer.finish_with_error(no_room_for_answer(answer.memory(), shared.settings)) }\n",
     attack("no room for answers")),
    ("an answer that found no room gives up its turn", S + "run.blood",
     "    if fits { give_back(mut room, shared) }\n", "    give_back(mut room, shared)\n", attack("no room for answers")),
    ("rows that were refused for want of room go out all the same", S + "run.blood",
     "        answer.drop_rest()\n        answer.finish_with_error(e)\n", "", attack("no room for answers")),
    ("a dropped ending is taken for one that's been sent", W + "writer.blood", "    w.stage = .Dropped\n", "    if !(w.stage is .Ended) { w.stage = .Dropped }\n", BLOOD_WIRE),
    ("an answer that can never fit is told to try again", S + "room.blood",
     "    if bytes.saturating_sub(UNCOUNTED_BYTES) > s.max_answers_bytes {\n", "    if false && bytes.saturating_sub(UNCOUNTED_BYTES) > s.max_answers_bytes {\n", attack("no room for answers")),
    ("a saved reply takes more memory than it needs", W + "reply.blood", "    w.out = std.bytes.Bytes.with_capacity(reply.len())\n", "    w.out.clear()\n", BLOOD_WIRE),
    ("a long list goes out without room", S + "manage.blood",
     ".Ok(managed) => if body.is_empty() { write_answer(managed, mut body, mut room, shared) } else { .None },",
     ".Ok(managed) => { if body.is_empty() { let _ = write_answer(managed, mut body, mut room, shared) }; .None },", attack("lists that nobody reads")),
    ("a change with a long answer is made without room for it", S + "manage.blood",
     "    if write(done) is .Some(why) { fail why }\n", "    let _ = write(done)\n", attack("lists that nobody reads")),
    ("a change is saved before there's room for its answer, and then refused", S + "manage.blood",
     "try edit_and_write(mut s, ready, write)", "try edit(mut s, ready)", attack("lists that nobody reads")),
    ("the longest row may never fit", S + "settings.blood", "2 * (hemolith.wire.MAX_ROW_BYTES + UNCOUNTED_BYTES), LARGEST_BYTES", "1, LARGEST_BYTES", BLOOD_SERVER),

    # What the client is told
    ("the biggest body is told to try again for ever", S + "settings.blood",
     "body_cost(largest_body(s).saturating_add(2 * READ_BYTES))", "body_cost(largest_body(s))", attack("the biggest body in chunks")),
    ("a write that may have happened is told to try again", S + "reply.blood",
     "{ r.kind is .Busy && !r.maybe_done }", "{ r.kind is .Busy }", answers("failures")),
    ("a long answer doesn't say that the connection will close", S + "run.blood",
     "length: .None, keep: stays_open(s.keep, shared) }", "length: .None, keep: true }", attack("says when it closes")),
    ("an answer while the server stops doesn't say that the connection will close", S + "connection.blood",
     "could && phase(shared) == SERVING", "could", attack("every answer says close")),
    ("an answer is lost because the server closes too soon when it stops", S + "connection.blood",
     "    if ms > 0 { linger(fd, mut c, ms, shared) }\n", "    let _ = ms\n", attack("no answer is lost when")),
    ("an answer from /manage while the server stops doesn't say that the connection will close", S + "manage.blood",
     "let keep = stays_open(ready.keep, shared)", "let keep = ready.keep", attack("every answer says close")),
    ("a detail that's set twice is sent twice", W + "error.blood",
     "        if e.details[i].name == name {", "        if false && e.details[i].name == name {", BLOOD_WIRE),
    ("a client is told to continue before there's room", S + "connection.blood",
     "        hold_body(mut room, if head.chunked { SURE_CHUNKED_BYTES } else { head.content_length }, shared)?\n", "", attack("too many bodies")),
    ("names in JSON aren't counted", S + "connection.blood",
     "    hold_names(mut room, part(c.rx.view_of(), 0, length), shared)?\n", "", attack("names need room")),
    ("names in JSON that comes in chunks aren't counted", S + "connection.blood",
     "    hold_names(mut room, body.view_of(), shared)?\n", "", attack("names need room")),
    ("a body whose names need more room than there is can never get in", S + "room.blood",
     "std.num.min(cost, shared.settings.max_bodies_bytes)", "cost", attack("names need room")),
    ("a client that sends chunks is told to continue before there's room for any", S + "connection.blood",
     "hold_body(mut room, if head.chunked { SURE_CHUNKED_BYTES } else { head.content_length }, shared)?", "hold_body(mut room, if head.chunked { 0 } else { head.content_length }, shared)?", attack("too many bodies")),
    ("a detail that someone put in twice is sent twice", W + "error.blood",
     "            if is_named_later(e.details, i) { continue }\n", "", BLOOD_WIRE),
    ("a field that doesn't work yet is listed with the ones that do", W + "request.blood",
     "row_limit and read_only.\")", "row_limit, read_only and transaction.\")", answers("fields that work")),
    ("a new field that doesn't do anything yet is listed with the ones that do", W + "request.blood",
     ("        else if key == \"transaction\" {", "row_limit and read_only.\")"), ("        else if key == \"cursor\" { fail bad_field(key, \"Not yet.\") }\n        else if key == \"transaction\" {", "row_limit, read_only and cursor.\")"), answers("fields that work")),
    ("a refused HEAD gets a body", S + "connection.blood", "    if c.head_only { return 0 }\n", "", attack("HEAD never has a body")),
    ("a HEAD is only known once its head makes sense", S + "connection.blood",
     "    c.head_only = asks_for_head(c.rx.view_of())\n    let (head, end) = read?\n",
     "    let (head, end) = read?\n    c.head_only = asks_for_head(c.rx.view_of())\n", attack("HEAD never has a body")),
    ("a HEAD that's cut short gets a body", S + "head.blood",
     "    !method.is_empty() && method == part(b\"HEAD \", 0, method.len())\n", "    method == b\"HEAD \"\n", attack("HEAD never has a body")),
    ("a refused HEAD doesn't say how long the body would be", S + "connection.blood",
     "Head { status, length: .Some(body.len()), keep, allow", "Head { status, length: .Some(if c.head_only { 0 } else { body.len() }), keep, allow", attack("HEAD never has a body")),
    ("a HEAD that there's no room for gets a body", S + "connection.blood",
     "            c.head_only = asks_for_head(c.rx.view_of())\n            put_error(", "            put_error(", attack("too many connections")),
    ("a full server only reads once, and gives a HEAD that comes in pieces a body", S + "connection.blood",
     "    while blank_start(c.rx.view_of()) == c.rx.len() && ", "    if blank_start(c.rx.view_of()) == c.rx.len() && ", attack("too many connections")),
    ("nobody hears that accepting couldn't start", S + "server.blood",
     "{ failed = .Some(cannot(\"accept connections\", e)) }", "{ say(shared.log, \"Can't accept connections: ${e.kind.message()}\") }", attack("accepting can't start")),
    ("a web page can ask for /health", S + "head.blood",
     "let from_page = h.origin.is_some() || ", "let from_page = !health && h.origin.is_some() || ", attack("health with an Origin")),
    ("a byte that no character has counts as cut short", W + "scan.blood",
     "if b >= 0xc2 && b <= 0xdf { 2 }", "if b >= 0xc0 && b <= 0xdf { 2 }", answers("broken text")),
    ("two bytes that no character has count as cut short", W + "scan.blood",
     "return if second >= least && second <= most { back } else { 0 }", "return back", BLOOD_WIRE),
    ("anything that starts like JSON counts as JSON", W + "scan.blood",
     "    let _ = take_raw(mut s)?\n    if alone {", "    if alone {", BLOOD_WIRE),
    ("what comes after a value that doesn't belong isn't looked at", W + "scan.blood",
     "    if alone { check_end(mut s)?; return }\n", "    if alone { return }\n", answers("not an object")),
    ("a type can have two names", W + "types.blood",
     "        if at - first == 2 && s[first] == '0' { return .None }\n", "", BLOOD_WIRE),
]


def copy_workspace(base, name):
    folder = Path(base) / name
    folder.mkdir()
    for f in ("workspace.blood", "package.lock"):
        shutil.copy(WORKSPACE / f, folder)
    shutil.copytree(WORKSPACE / "hemolith", folder / "hemolith", ignore=shutil.ignore_patterns("__pycache__"))
    return folder


def run(command, folder):
    env = dict(os.environ, BLOOD_NO_VERDICT_CACHE="1", BLOOD_JOBS=os.environ.get("BLOOD_JOBS", "4"), CHECK_FOLDER=str(folder))
    # A mistake can leave a server that never stops, so the whole group goes when the time is up.
    process = subprocess.Popen(command, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        return process.returncode, process.communicate(timeout=300)[0], process.returncode
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, 9)
        return None, "ran out of time", None


def check(folder, which):
    """Gives back whether the check passed, what noticed if it didn't, and why it couldn't run."""
    kind, words = which
    if kind == "blood":
        _, said, code = run(["blood", "--db", "cache", "test", words], folder)
        if "rejected" in said or not re.search(r"picked=[1-9]", said):
            return False, [], "it doesn't compile: " + said[-900:]
        return code == 0, [f"test: {name}" for name in re.findall(r"assert failed in [\w.]+:hemolith\.\w+\.(.+?) \(", said)] or re.findall(r"^(.+) \(depth.*\n  fail", said, re.M), ""
    if not (folder / "stand_in").exists():
        _, said, code = run(["blood", "--db", "cache", "build", "hemolith/server/stand_in", "-o", "stand_in"], folder)
        if code != 0:
            return False, [], "it doesn't compile: " + said[-900:]
    _, said, code = run([sys.executable, str(HERE / kind), "--program", str(folder / "stand_in"), "--only", words], folder)
    if code == 0 and "fine " not in said:
        return False, [], f"{kind} has nothing called '{words}'"
    noticed = [f"{kind}: {line[9:170]}" for line in said.splitlines() if line.startswith("PROBLEM")]
    return code == 0, noticed, "" if code == 0 or noticed else f"{kind} broke: {said[-900:]}"


def broken_code(folder, mistake):
    """The mistake's file with its changes made, and why that couldn't be done if it couldn't."""
    _, file, old, new, _ = mistake
    path = folder / file
    if not path.exists():
        return "", f"there's no file {file}"
    code = path.read_text()
    # Some mistakes need more than one change, so those have a list of each. Each one is made in what the last one left.
    for before, after in [(old, new)] if isinstance(old, str) else zip(old, new, strict=True):
        if code.count(before) != 1:
            return "", f"this code is in {file} {code.count(before)} times, not once: {before.strip()}"
        code = code.replace(before, after)
    return code, ""


def plant(base, number, mistake):
    _, file, _, _, which = mistake
    folder = copy_workspace(base, f"mistake-{number}")
    try:
        code, trouble = broken_code(folder, mistake)
        if trouble:
            return trouble, []
        (folder / file).write_text(code)
        passed, noticed, trouble = check(folder, which)
        if trouble:
            return trouble, []
        return ("", noticed) if not passed and noticed else (f"{which} didn't notice", [])
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", default="", help="plant only the mistakes with these words in their description, with | between choices")
    parser.add_argument("--at-once", type=int, default=6, help="how many to run at the same time")
    a = parser.parse_args()
    choices = a.only.split("|")
    unknown = [words for words in choices if not any(words in m[0] for m in MISTAKES)]
    # Every mistake, whatever --only says. Otherwise nobody hears about an old one until they pick it.
    old = [(m[0], trouble) for m in MISTAKES if (trouble := broken_code(WORKSPACE, m)[1])]
    for words in unknown:
        print(f"PROBLEM no mistake has '{words}' in its description")
    for what, trouble in old:
        print(f"PROBLEM {what}\n        {trouble}")
    if unknown or old:
        sys.exit(f"\nNothing was run. {len(old)} of {len(MISTAKES)} mistakes don't match the code any more, and {len(unknown)} of {len(choices)} choices match nothing.")
    chosen = [m for m in MISTAKES if any(words in m[0] for words in choices)]
    started = time.monotonic()
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(a.at_once) as pool:
        untouched = copy_workspace(base, "untouched")
        for which in sorted({m[4] for m in chosen}):
            passed, noticed, trouble = check(untouched, which)
            if not passed:
                # Other work on this machine can make a check too slow once. A real problem is still there.
                print(f"{which} failed with nothing planted, so it gets one more try: {trouble or noticed}", flush=True)
                passed, noticed, trouble = check(untouched, which)
            if not passed:
                sys.exit(f"{which} has to pass before planting anything: {trouble or noticed}")
        print(f"Everything passes with nothing planted, after {time.monotonic() - started:.0f} seconds.\n", flush=True)
        for mistake, (problem, noticed) in zip(chosen, pool.map(lambda job: plant(base, *job), enumerate(chosen))):
            print(("PROBLEM " if problem else "noticed ") + mistake[0])
            if problem:
                problems += 1
                print("        " + problem)
            for line in noticed[:3]:
                print("        by " + line)
            sys.stdout.flush()
    print(f"\n{len(chosen) - problems} of {len(chosen)} mistakes noticed, in {time.monotonic() - started:.0f} seconds.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
