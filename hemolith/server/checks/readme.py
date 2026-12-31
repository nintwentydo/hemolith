#!/usr/bin/env python3
"""Checks that everything hemolith/wire/README.md tells people who write clients is true.

  - every curl example is run, and has to print exactly the answer that follows it
  - every request on its own is sent, and has to work
  - every row of the table of types is sent as a parameter, and has to come back as it says
  - every action in the table of actions is sent twice, with and without each field
  - the table of codes has to have exactly the codes and statuses that are in the source
  - each refusal that it says can't name the request has to come without the name, and the ones that sometimes can't
    have to come both ways

Usage: readme.py [--program STAND_IN]
"""

import argparse
import json
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from client import Server, basic, build

HEMOLITH = Path(__file__).resolve().parents[2]
STATUS = {"BadRequest": 400, "NotAllowed": 403, "NotFound": 404, "Conflict": 409, "Limit": 422, "Busy": 503, "Broken": 503, "Full": 507}
# Only the log has this one, because the client has gone.
NEVER_SENT = {"client_left"}
# What reading a parameter can say, out of the codes in hemolith.value.
FROM_VALUES = {"wrong_type", "bad_text", "overflow", "underflow", "inexact", "out_of_range", "no_time_zone", "too_long", "json_too_deep", "bad_json", "bad_utf8",
               "json_name_twice", "json_int_too_big", "json_too_many_digits"}

problems = 0


def check(is_right, what):
    global problems
    if not is_right:
        problems += 1
        print(f"PROBLEM  {what}")


def as_written(text):
    """JSON where the order of the fields counts, and a number keeps its digits and isn't the same as text."""
    number = lambda digits: ("number", digits)
    return json.loads(text, object_pairs_hook=lambda pairs: ("object", pairs), parse_float=number, parse_int=number)


def rows_under(text, heading):
    """The cells of the first table under a heading."""
    part = text.split(f"\n{heading}\n", 1)[1]
    table = re.search(r"(?:^\|.*\n)+", part, re.M)[0]
    return [[cell.strip() for cell in line.strip("|\n ").split("|")] for line in table.splitlines()[2:]]


def codes_in_source():
    """Each status and code, the codes that always have maybe_done, and the ones that go away by waiting."""
    found, maybe_done, without, soon = set(), set(), set(), {"head_too_slow", "request_too_slow"}
    for path in [*HEMOLITH.glob("wire/*.blood"), *HEMOLITH.glob("server/*.blood"), *HEMOLITH.glob("engine/*.blood")]:
        if path.name.endswith("_tests.blood") or path.name == "setup.blood":
            continue
        text = path.read_text()
        for status, kind, code in re.findall(r'\brefus(?:e|al)\((\d+), \.(\w+), "(\w+)"', text):
            found.add((int(status), code))
            without.add(code)
            if kind == "Busy":
                soon.add(code)
        for kind, code in re.findall(r'Error\.new\(\.(\w+), "(\w+)"', text):
            found.add((STATUS[kind], code))
            if kind == "Busy":
                soon.add(code)
        for new in re.finditer(r'Error\.new\(\.\w+, "(\w+)",((?:(?!Error\.new).)*?\)\.with_maybe_done\(\))?', text, re.S):
            (maybe_done if new[2] else without).add(new[1])
        for code in re.findall(r'\bbusy\("(\w+)"', text):
            found.add((503, code))
            soon.add(code)
        if path.parent.name == "wire":
            for code in re.findall(r'\brefuse\("(\w+)"', text) + re.findall(r'=> \("(\w+)", "The request', text):
                found.add((400, code))
    # What users and roles refuse has its code in one file and its status in another.
    codes = dict(re.findall(r'^        \.(\w+)(?: \{ \.\. \})? => "(\w+)",$', (HEMOLITH / "access/access.blood").read_text(), re.M))
    said = (HEMOLITH / "server/manage.blood").read_text().split("\npriv fn refusal_for(", 1)[1].split("// Nothing here asks for these.", 1)[0]
    statuses = {name: int(status) for name, status in re.findall(r"^        \.(\w+)(?: \{[^}]*\})? =>\s*\((\d+), ", said, re.M)}
    check(set(codes) - set(statuses) == {"MissingPermission", "BadBytes"}, f"these refusals have no status: {set(codes) - set(statuses)}")
    found |= {(status, codes[name]) for name, status in statuses.items()}
    # The storage's own codes for a write that nobody knows about. They reach a client as they are.
    storage = set(re.findall(r'\.MaybeSaved\(hemolith\.run\.ReadError \{ code: "(\w+)"', "".join(p.read_text() for p in HEMOLITH.glob("tables/*.blood") if not p.name.endswith("_tests.blood"))))
    storage |= set(re.findall(r'^        \.Stopped => "(\w+)",$', (HEMOLITH / "store/store.blood").read_text(), re.M))
    check(len(storage) == 2, f"found {storage} in the storage, and there were two")
    maybe_done = maybe_done - without | storage
    found |= {(503, code) for code in storage}
    # Nobody knowing what happened is a 500, apart from the one refusal that's about an earlier try.
    found = {(500 if code in maybe_done and code != "write_id_too_old" else status, code) for status, code in found if code not in NEVER_SENT}
    return found, maybe_done, soon


def check_codes(text):
    now = {(int(status), code.strip("`")): again for status, code, _, again in rows_under(text, "## Error codes")}
    source, maybe_done, soon = codes_in_source()
    source |= {(400, code) for code in FROM_VALUES}
    value_codes = set(re.findall(r'=> "(\w+)",', (HEMOLITH / "value/error.blood").read_text()))
    check(FROM_VALUES <= value_codes, f"hemolith.value has no {FROM_VALUES - value_codes}")
    check(source - set(now) == set(), f"the README leaves out {sorted(source - set(now))}")
    check(set(now) - source == set(), f"nothing sends {sorted(set(now) - source)}")
    for (status, code), again in now.items():
        check(again in ("soon", "fix it", "same ID", "look first"), f"{code} says '{again}'")
        # Only waiting helps with these, and nothing happened.
        check((again == "soon") == (code in soon), f"{code} is a {status} and says '{again}'")
        check((status == 500) == (code in maybe_done and code != "write_id_too_old"), f"{code} is a {status}")
        # A mark that's always there, and the one refusal that's about another write.
        check((again in ("same ID", "look first")) == (code in maybe_done or code == "write_id_reused"), f"{code} says '{again}', and {'has' if code in maybe_done else 'never has'} maybe_done")
    print(f"      {len(now)} codes in the README, {len(source)} in the source")


def check_examples(text, server):
    blocks = re.findall(r"^```(\w+)\n(.*?)^```$", text, re.M | re.S)
    ran = 0
    for i, (kind, body) in enumerate(blocks):
        if kind == "sh":
            for name in server.passwords:
                sent = name.replace("%", "%25").replace(":", "%3A")
                body = body.replace(f"'{sent}:PASSWORD'", f"'{sent}:{server.passwords[name]}'")
            check("PASSWORD" not in body and ":7654/" in body, f"this example has a user or port I don't know:\n{body}")
            said = subprocess.run(["bash", "-c", body.replace("curl ", "curl -sS ").replace(":7654/", f":{server.port}/")], capture_output=True, text=True, timeout=10).stdout
            check(blocks[i + 1][0] == "json", "an example has no answer after it")
            want = re.escape(blocks[i + 1][1].strip()).replace("MADE_PASSWORD", "[A-Za-z0-9]{32}")
            check(re.fullmatch(want, said), f"this example:\n{body}said:\n{said}")
            ran += 1
        elif kind == "json" and body.startswith('{"action"'):
            for line in body.splitlines():
                status, answer = server.client().post("/manage", line)
                check(status == 200, f"this request got {status} {answer}:\n{line}")
                if b'"password"' in answer:
                    server.passwords[json.loads(line)["user"]] = json.loads(answer)["password"]
                ran += 1
        elif kind == "json" and '"query"' in body:
            now = int(time.time() * 1000)
            status, answer = server.client().send(body.replace("WRITE_ID", f"{now >> 16:08x}-{now & 0xffff:04x}-7000-8000-000000000001"))
            check(status == 200 and answer.endswith(b'"complete":true}'), f"this request got {status} {answer[:300]}:\n{body}")
            ran += 1
        else:
            check(kind == "json" and i > 0 and blocks[i - 1][0] == "sh", f"nothing checks this:\n{body}")
    print(f"      {ran} examples ran")


def check_types(text, server):
    client, sent = server.client(), 0
    seen = set()
    for name, answer, parameters in rows_under(text, "## Values"):
        # A vector goes as text, and the stand-in has no fields that could say what it is.
        query = "vectors" if name.startswith("`vector(") else "echo"
        for parameter in re.findall(r"`([^`]+)`", parameters):
            status, body = client.send('{"database":"shop","query":"%s","parameters":{"v":%s}}' % (query, parameter))
            want = '{"columns":[{"name":"v","type":"%s"}],"rows":[[%s]],"changed":0,"complete":true}' % (name.strip("`"), answer.strip("`"))
            check(status == 200 and as_written(body) == as_written(want), f"{parameter} came back as {status} {body.decode()}")
            seen.add(name.strip("`").split("(")[0])
            sent += 1
    source = (HEMOLITH / "wire/types.blood").read_text().split("pub fn ColumnType.name", 1)[1].split("\n}\n", 1)[0]
    # A vector has its length after the name, as in `vector(3)`.
    known = set(re.findall(r'=> "(\w+)(?:\(\$\w+\))?",', source))
    check(seen == known, f"the README's types and the source's differ by {seen ^ known}")
    print(f"      {sent} parameters sent, of {len(seen)} types")


def wait_for(what, ready):
    """A fixed wait is too short on a busy machine."""
    until = time.monotonic() + 10
    while not ready():
        if time.monotonic() > until:
            raise AssertionError(f"waited 10 seconds for {what}")
        time.sleep(0.01)


def all_read(port, s):
    """Whether the server has read everything that was sent on this connection, from Linux's table of connections."""
    ends = f":{port:04X}", f":{s.getsockname()[1]:04X}"
    waiting = {}
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        _, local, remote, _, queues, *_ = line.split()
        waiting[local[-5:], remote[-5:]] = [int(bytes_, 16) for bytes_ in queues.split(":")]
    return waiting[ends][1] == 0 and waiting[ends[::-1]][0] == 0


def check_names(text, program):
    """Which refusals come without the name that the request had."""
    never, sometimes = set(), set()
    for codes, why in rows_under(text, "### Naming a request"):
        (sometimes if "Sometimes" in why else never).update(re.findall(r"`(\w+)`", codes))
    came = {}
    with Server(program, head_time_ms=1000) as server:
        login = "Authorization: " + basic("ann", server.passwords["ann"])

        def ask(first="POST /query HTTP/1.1", *more, name="r-1", end="\r\n\r\n", before_reading=lambda s: None):
            s = socket.create_connection(("127.0.0.1", server.port), 10)
            s.sendall("\r\n".join([first, "Host: localhost", f"Hemolith-Request: {name}", login, "Content-Type: application/json", *more]).encode() + end.encode())
            before_reading(s)
            got = b""
            while b"\r\n\r\n" not in got or not got.endswith(b"}"):
                piece = s.recv(65536)
                if not piece:
                    break
                got += piece
            s.close()
            head, _, body = got.partition(b"\r\n\r\n")
            names = [value.strip().decode() for key, _, value in (line.partition(b":") for line in head.split(b"\r\n")) if key.lower() == b"hemolith-request"]
            check(names in ([], [name]), f"a refusal of a request called {name} is called {names}")
            came.setdefault(json.loads(body)["error"]["code"], set()).add(any(names))

        ask("POST /query")
        ask("POST /query HTTP/1.1", "X: " + "x" * 20_000)
        ask("POST /query HTTP/1.1", "Content-Length: 2", end="\r\n")
        ask("POST /query HTTP/1.1", "Expect: 200-ok", "Content-Length: 2")
        ask(name="a_b")
        for version in ("HTTP/1.0", "HTTP/3.0"):
            ask(f"POST /query {version}", "Content-Length: 2")
        for length in (10_000_000, 2**64 - 1, 2**64):
            ask("POST /query HTTP/1.1", f"Content-Length: {length}")
        ask("POST /query HTTP/1.1", "Transfer-Encoding: gzip, chunked")
        body = '{"database":"shop","query":"who","transaction":"a-name"}'
        ask("POST /query HTTP/1.1", f"Content-Length: {len(body)}", end="\r\n\r\n" + body)
    # With a server of its own, so that no connection from before can still be open and take one of the four.
    with Server(program, connections=4) as server:
        login = "Authorization: " + basic("ann", server.passwords["ann"])
        full = [server.client() for _ in range(4)]
        for c in full:
            c.value("who")
        ask()
        for c in full:
            c.close()
    # Once while the headers arrive, and once while the body does.
    for end in ("\r\n", "\r\n\r\n"):
        with Server(program) as server:
            login = "Authorization: " + basic("ann", server.passwords["ann"])

            def stop(s):
                if end == "\r\n":
                    wait_for("the server to read the first headers", lambda: all_read(server.port, s))
                else:
                    wait_for("the server to hold the body", lambda: server.held()["bodies"] > 0)
                server.process.send_signal(signal.SIGTERM)

            ask("POST /query HTTP/1.1", "Content-Length: 5", end=end, before_reading=stop)
    for code in never:
        check(came.get(code) == {False}, f"the README says that {code} never has the name, and it came {came.get(code, 'never')}")
    for code in sometimes:
        check(came.get(code) == {False, True}, f"the README says that {code} has the name now and then, and it came {came.get(code, 'never')}")
    without = {code for code, named in came.items() if False in named}
    check(without == never | sometimes, f"the README doesn't say that {without - never - sometimes} can come without the name")
    print(f"      {len(without)} refusals can come without the name")


PERMISSIONS = [{"allow": "read", "database": "shop", "all_tables": True}]
# What to send for each action, once `check_actions` has made what they need.
SAMPLES = {
    "create_user": {"user": "new"}, "replace_password": {"user": "u"}, "remove_user": {"user": "gone"}, "give_role": {"user": "u", "role": "r"}, "take_role": {"user": "u", "role": "r"},
    "allow_handing_out": {"user": "m", "role": "r"}, "stop_handing_out": {"user": "m", "role": "r"}, "create_role": {"role": "new"}, "remove_role": {"role": "gone"},
    "grant": {"role": "r", "permissions": PERMISSIONS}, "revoke": {"role": "r", "permissions": PERMISSIONS}, "list_users": {}, "list_roles": {}, "create_database": {"database": "new"},
    "remove_database": {"database": "gone"}, "list_databases": {},
}
ANY = {"user": "u", "role": "r", "database": "shop", "kind": "manager", "roles": ["r"], "password": "a password that is long enough", "permissions": PERMISSIONS}


def check_actions(text, server):
    client = server.client()

    def send(action, fields):
        status, body = client.post("/manage", json.dumps({"action": action, **fields}))
        answer = json.loads(body)
        return answer["error"]["code"] if "error" in answer else [k for k in answer if k != "complete"]

    for action, fields in [("create_role", {"role": "r"}), ("create_role", {"role": "gone"}), ("create_user", {"user": "u"}), ("create_user", {"user": "gone"}), ("create_user", {"user": "m", "kind": "manager"}), ("create_database", {"database": "gone"})]:
        check(send(action, fields) in ([], ["password"]), f"{action} {fields} didn't work")
    named = lambda cell: re.findall(r"`(\w+)`", cell)
    source = set(re.findall(r'=> "(\w+)",', (HEMOLITH / "wire/manage.blood").read_text().split("pub fn Manage.action", 1)[1].split("\n}\n", 1)[0]))
    rows = rows_under(text, "## Managing users, roles and databases")
    check({named(row[0])[0] for row in rows} == source == set(SAMPLES), f"the table's actions, the source's and these samples differ: {source ^ {named(row[0])[0] for row in rows}}")
    for action, needs, can_have, answer, again in rows:
        action, needs, can_have = named(action)[0], named(needs), named(can_have)
        sample = SAMPLES[action]
        check(sorted(sample) == sorted(needs), f"{action} is sent with {sorted(sample)}, and the README says it needs {needs}")
        for field in needs:
            check(send(action, {k: v for k, v in sample.items() if k != field}) == "missing_request_field", f"{action} works without {field}")
        for field in set(ANY) - set(needs):
            # The body is read whole before anything happens, so a wrong name shows whether the field was fine.
            got = send(action, {**{k: v if k == "permissions" else "" for k, v in sample.items()}, field: ANY[field]}) if sample else send(action, {field: ANY[field]})
            check((got != "unknown_request_field") == (field in can_have), f"{action} with {field} got {got}")
        first, second = send(action, sample), send(action, sample)
        check(first == named(answer)[:1], f"{action} answered {first}, and the README says {answer}")
        want = named(again) or first
        check(second == (want[0] if named(again) else first), f"{action} sent again got {second}, and the README says {again}")
    allowed = 0
    for row in rows_under(text, "### Permissions"):
        check(send("grant", {"role": "r", "permissions": [json.loads(row[0].strip("`"))]}) == [], f"{row[0]} was refused")
        allowed += 1
    print(f"      {len(rows)} actions sent twice, and {allowed} permissions granted")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--program")
    a = parser.parse_args()
    signal.alarm(60)
    text = (HEMOLITH / "wire/README.md").read_text()
    check_codes(text)
    program = a.program or build()
    check_names(text, program)
    with Server(program, ("ann", "sales:east")) as server:
        check_examples(text, server)
        check_types(text, server)
        check_actions(text, server)
    print(f"{problems} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
