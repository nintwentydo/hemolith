#!/usr/bin/env python3
"""Tries same_answers.py itself. It mustn't say that two builds agree when they don't, or when nobody got to compare them.

    python3 hemolith/program/checks/try_same_answers.py

It needs no server. It makes up pairs of answers, and it gives the conformance runner a program that stops half way.
"""

import argparse
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path

import same_answers
from real import uuid7

HOUR, TODAY = 3600, datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
A, B = "a" * 32, "B7" * 16
SMALLEST = "04-missing-values"

# A program for the runner. It answers this many times, always with this, and then it stops.
ANSWERS = """
import json, sys
from pathlib import Path
most, reply, tally = int(sys.argv[1]), sys.argv[2], Path(sys.argv[3] + ".count")
for n, _ in zip(range(most), sys.stdin):
    print(reply, flush=True)
    tally.write_text(json.dumps([n + 1, 0]))
"""


def reply(body, status="200 OK", date=TODAY, length=None, pieces=False):
    body = (body if isinstance(body, str) else json.dumps(body, separators=(",", ":"))).encode()
    size = b"Transfer-Encoding: chunked" if pieces else b"Content-Length: %d" % (len(body) if length is None else length)
    if pieces:
        body = b"".join(b"%x\r\n%s\r\n" % (len(part), part) for part in (body[:9], body[9:], b""))
    return f"HTTP/1.1 {status}\r\nDate: {date:%a, %d %b %Y %H:%M:%S GMT}\r\n".encode() + size + b"\r\n\r\n" + body


def rows(*values, **more):
    return {"columns": [{"name": "v", "type": "json"}], "rows": [[v] for v in values], "changed": 0, "complete": True, **more}


def error(code, before=(), **more):
    return {**dict(before), "error": {"code": code, "message": "Words.", **more}}


def ask(query="select v from Sample", **more):
    return b"POST /query HTTP/1.1\r\n\r\n" + json.dumps({"database": "shop", "query": query, **more}).encode()


def manage(action, **more):
    return b"POST /manage HTTP/1.1\r\n\r\n" + json.dumps({"action": action, "user": "u", **more}).encode()


def pairs():
    """What it's about, how it should end, and each request with its two answers. They go through one comparison, in this order, and the
    last one counts."""
    same, different, chance = "same", "different", "by chance"
    password = lambda text: reply(f'{{"password":"{text}","complete":true}}')
    near = lambda seconds: (TODAY + datetime.timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
    old_id, new_id, mine, long_ago = uuid7(), uuid7(), uuid7(), uuid7(1_700_000_000_000)

    yield "the same answer", same, [(ask(), reply(rows(1)), reply(rows(1)))]
    yield "another value", different, [(ask(), reply(rows(1)), reply(rows(2)))]
    yield "another status", different, [(ask(), reply(rows(1)), reply(rows(1), "201 Created"))]
    yield "the same in pieces, and not", different, [(ask(), reply(rows(1)), reply(rows(1), pieces=True))]
    yield "a header that's gone", different, [(ask(), reply(rows(1)), reply(rows(1)).replace(b"Date: ", b"Dat: "))]

    yield "a new password", same, [(manage("create_user", kind="ordinary"), password(A), password(B))]
    yield "a password with a _ in it", different, [(manage("create_user", kind="ordinary"), password(A), password("_" + B[1:]))]
    yield "a password that's too short", different, [(manage("create_user", kind="ordinary"), password(A), password(B[1:]))]
    yield "a row that looks like a password", different, [(ask(), reply(rows({"password": A})), reply(rows({"password": B})))]
    yield "a query's answer that looks just like a new password", different, [(ask(), password(A), password(B))]
    yield "a password in a refusal", different, [(manage("create_user"), reply(error("x", password=A), "400 Bad Request"), reply(error("x", password=B), "400 Bad Request"))]

    yield "an ID that each made up", same, [(ask(), reply(rows(old_id)), reply(rows(new_id)))]
    yield "the same two IDs again", same, [(ask(), reply(rows(old_id)), reply(rows(new_id)))] * 2
    yield "an ID that stands for two", different, [(ask(), reply(rows(old_id)), reply(rows(new_id))), (ask(), reply(rows(old_id)), reply(rows(uuid7())))]
    yield "two IDs that stand for one", different, [(ask(), reply(rows(old_id)), reply(rows(new_id))), (ask(), reply(rows(uuid7())), reply(rows(new_id)))]
    yield "an ID that was sent", different, [(ask(parameters={"a": {"id": mine}}), reply(rows(mine)), reply(rows(new_id)))]
    yield "an ID that was sent earlier", different, [(ask(parameters={"a": {"id": mine}}), reply(rows()), reply(rows())), (ask(), reply(rows(old_id)), reply(rows(mine)))]
    yield "an ID from long ago", different, [(ask(), reply(rows(old_id)), reply(rows(long_ago)))]
    yield "two IDs from long ago", different, [(ask(), reply(rows("018f0000-0000-7000-8000-000000000001")), reply(rows("018f0000-0000-7000-8000-000000000002")))]
    yield "an ID that isn't a UUIDv7", different, [(ask(), reply(rows(old_id)), reply(rows(new_id[:14] + "4" + new_id[15:])))]
    yield "more IDs on one side", different, [(ask(), reply(rows(old_id)), reply(rows(new_id, uuid7())))]

    yield "a time from just now", same, [(ask(), reply(rows(near(0))), reply(rows(near(1).replace("Z", ".25Z"))))]
    yield "a time from another day", different, [(ask(), reply(rows(near(0))), reply(rows(near(-24 * HOUR))))]
    yield "a time that was sent", different, [(ask(parameters={"a": near(3)}), reply(rows(near(3))), reply(rows(near(4))))]
    yield "a wrong length beside a time", different, [(ask(), reply(rows(near(0))), reply(rows(near(1)), length=500))]
    yield "a Date a moment later", same, [(ask(), reply(rows(1)), reply(rows(1), date=TODAY + datetime.timedelta(seconds=2)))]
    yield "a Date from another day", different, [(ask(), reply(rows(1)), reply(rows(1), date=TODAY - datetime.timedelta(days=1)))]
    yield "a Date with the wrong weekday", different, [(ask(), reply(rows(1)), reply(rows(1)).replace(f"{TODAY:%a}, ".encode(), b"Xyz, "))]

    yield "one that ran out of time", chance, [(ask(), reply(rows(1)), reply(error("out_of_time"), "422 Unprocessable Content"))]
    yield "one that ran out of time after its first rows", chance, [(ask(), reply(rows(1), pieces=True), reply(error("out_of_time", {"columns": [], "rows": [[1]]}), pieces=True))]
    yield "a busy code in a row", different, [(ask(), reply(rows({"code": "too_busy", "n": 1})), reply(rows({"code": "too_busy", "n": 2})))]
    yield "a busy code in a row, in pieces", different, [(ask(), reply(rows({"error": {"code": "too_busy"}, "n": 1}), pieces=True), reply(rows({"error": {"code": "too_busy"}, "n": 2}), pieces=True))]
    yield "a busy code in a message", different, [(ask(), reply(error("x", message='"code":"too_busy" 1')), reply(error("x", message='"code":"too_busy" 2')))]
    yield "another code", different, [(ask(), reply(error("x")), reply(error("y")))]


def how_it_ended(folder, number, asked):
    compared = same_answers.Compared(folder / f"pair-{number}")
    for sent, old, new in asked:
        found, chance = compared.path.exists(), compared.chance
        compared.look(sent, old, new)
    return "different" if compared.path.exists() and not found else "by chance" if compared.chance > chance else "same" if not compared.path.exists() else "different before that"


def runner(folder, most, answer, counted=0):
    """What it says is wrong when the runner's program is like this. With `counted`, that many answers have been compared already."""
    compared = same_answers.Compared(folder / f"runner-{most}-{counted}")
    if counted:
        Path(f"{compared.path}.count").write_text(json.dumps([counted, 0]))
    same_answers.adapter = lambda given, compared: [sys.executable, "-c", ANSWERS, str(most), json.dumps(answer), str(compared.path)]
    same_answers.by_questions(argparse.Namespace(here=SMALLEST, program="", before=""), compared)
    if not compared.done:
        return ["nothing was compared"]
    return [json.loads(line)[0] for line in compared.path.read_text().splitlines()] if compared.path.exists() else []


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("--program", help="not used, but every check here can be given one")
    options.parse_args()
    wrong, tried = [], 0
    with tempfile.TemporaryDirectory(prefix="hemolith-try-", dir=os.environ.get("CHECK_FOLDER")) as folder:
        folder = Path(folder)
        for number, (what, want, asked) in enumerate(pairs()):
            tried += 1
            got = how_it_ended(folder, number, asked)
            if got != want:
                wrong.append(f"{what}: it should be {want}, and it's {got}")
        # Every question fails, and still every one got its answer.
        if said := runner(folder, 1_000_000, error("x")):
            wrong.append(f"a runner that went through everything: it says {said[:3]}")
        for most in (1, 5):
            if not any("The program stopped" in line for line in runner(folder, most, error("x"))):
                wrong.append(f"a program that stops after {most} answers: nobody heard")
        if not runner(folder, 1_000_001, []):
            wrong.append("a program whose answers make no sense: nobody heard")
        same_answers.conformance_runner = [sys.executable, "-c", "print('1 passed, 1 failed')"]
        if not any("went through 2 questions" in line for line in runner(folder, 1, error("x"), counted=1)):
            wrong.append("a runner that left most questions out: nobody heard")
    for what in wrong:
        print(f"PROBLEM  {what}")
    if wrong:
        sys.exit(f"{len(wrong)} problems")
    print(f"{tried} pairs and 5 runs of the questions went as they should.")


if __name__ == "__main__":
    main()
