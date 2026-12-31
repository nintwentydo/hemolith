#!/usr/bin/env python3
"""Does what hemolith/client/driver does, in Python, and can make mistakes on purpose.

    stub_driver.py [--mistake NAME] HOST:PORT USER PASSWORD_FILE [setting=number …]

Without a mistake it has to pass every check here, so the checks don't ask for too much. With one it has to
fail, so the checks do notice. `histories.py --mistakes` runs all of them.
"""

import json
import os
import random
import re
import secrets
import sys
import threading
import time
import traceback
import uuid
from decimal import Decimal

import typed
from typed import NotRun, Refused, Typed, Unsure

MISTAKES = {
    "new_id": "sends a write again with a new ID",
    "trusts_busy": "takes a refusal of a later copy as the answer for the first",
    "trusts_given": "takes any refusal as the answer for an ID the app gave",
    "short_answer": "takes an answer without its ending as a whole one",
    "leftovers": "uses a connection again with bytes left on it",
    "cut_is_refusal": "says that a write that was cut off didn't happen",
    "never_retries": "gives up after one try",
    "any_reply": "takes a reply to another request",
    "wrong_id": "gives another ID with an unknown write",
    "retries_all": "tries again after an error that won't go away",
    "changes_form": "writes the request differently the second time",
    "ignores_time": "keeps trying after its time has run out",
    "ignores_tries": "keeps trying after its tries have run out",
    "trusts_500": "says that a write didn't happen when the server isn't sure",
    "rounds": "reads every number as a float",
    "loses_rows_before": "says that no rows were given when some were",
    "rows_again": "tries again after it gave some rows, and gives them twice",
    "keeps_half_sent": "uses a connection again after sending part of a request",
    "forgets_time": "only looks at the time when there's nothing to read",
    "deaf_while_sending": "doesn't notice a reply until it has sent everything",
    "early_is_refusal": "says that the server refused a request that it never had all of",
    "trusts_nameless": "takes a reply to a write that doesn't say which request it's for",
    "other_id_worked": "gives another ID with a write that worked",
    "ignores_http_end": "takes a whole answer from HTTP that stopped too soon",
    "reads_a_change": "takes an answer that says something changed for a read",
    "shows_reply": "puts what it was sent in its error",
    "loses_places": "drops the zeros at the end of a decimal",
    "empty_is_missing": "takes empty text for a missing value",
    "sorts_json": "reads JSON and writes it again",
}

# The same for users, roles and databases. managing.py plants these.
MANAGING_MISTAKES = {
    "change_again": "sends a change again when nobody knows what became of it",
    "change_cut_is_refusal": "says that a change that was cut off didn't happen",
    "change_trusts_nameless": "takes a refusal that doesn't say which change it's for",
    "change_trusts_500": "says that a change didn't happen when the server isn't sure",
    "change_any_reply": "takes the answer to another request",
    "change_any_password": "takes any text for a password that was made",
    "change_shows_reply": "puts what came back in its error",
    "change_kept": "sends a change on a connection that was used before",
    "change_gives_up": "doesn't send a change again when the server was busy, and surely did nothing",
    "change_sounds_sure": "doesn't say that a change may have happened",
    "list_unknown": "says that nobody knows what a list changed",
    "list_once": "gives up on a list after one try",
}

AGAIN = {408, 502, 503, 504}


def unsure_after(e):
    """Whether a write may have happened, going by this refusal alone. A refusal without the mark isn't sure, and neither is a 500."""
    return e.error.get("maybe_done") is not False or e.code == "write_id_reused" or e.status == 500


# What some of the mistakes do to each value.
CHANGES = {
    "rounds": lambda v: int(float(v)) if type(v) is int else v,
    "loses_places": lambda v: v.normalize() if type(v) is Decimal else v,
    "empty_is_missing": lambda v: None if v == "" else v,
    "sorts_json": lambda v: typed.Json(json.dumps(json.loads(v), sort_keys=True)) if type(v) is typed.Json else v,
}


class Ended(Exception):
    def __init__(self, outcome, code, message, tries, rows_before=0):
        super().__init__(message)
        self.outcome, self.code, self.message, self.tries, self.rows_before = outcome, code, message, tries, rows_before


class Stub:
    def __init__(self, address, user, password, settings, mistake):
        self.host, _, port = address.rpartition(":")
        self.port, self.user, self.password, self.mistake = int(port), user, password, mistake
        self.settings = {"tries": 6, "total_ms": 60_000, "first_wait_ms": 50, "longest_wait_ms": 2_000, "threads": 1,
                         "time_limit_ms": 30_000, "extra_wait_ms": 5_000} | settings
        if self.settings["total_ms"] < self.settings["time_limit_ms"] + self.settings["extra_wait_ms"]:
            raise SystemExit("total_ms is too short for one try. It has to be at least time_limit_ms and extra_wait_ms together.")
        self.lock, self.idle = threading.Lock(), []

    def client(self):
        with self.lock:
            if self.idle:
                return self.idle.pop()
        made = Typed(self.port, self.user, self.password, host=self.host)
        made.checks_reply = self.mistake != "any_reply"
        made.checks_leftovers = self.mistake != "leftovers"
        made.closes_half_sent = self.mistake != "keeps_half_sent"
        made.needs_name = self.mistake != "trusts_nameless"
        made.checks_http_end = self.mistake != "ignores_http_end"
        made.checks_change = self.mistake != "reads_a_change"
        made.watches_time = self.mistake != "forgets_time"
        made.listens_as_it_sends = self.mistake != "deaf_while_sending"
        if self.mistake == "leftovers":
            made.checks_reply = False       # Otherwise that catches it, and nobody would see the mistake.
        return made

    def give_back(self, client):
        with self.lock:
            self.idle.append(client)

    def run(self, do, request):
        """The answer and the write ID, with the number of tries."""
        writes = do in ("write", "structure")
        parts = typed.members_of(request)
        given = json.loads(parts["write_id"]) if "write_id" in parts else None
        write_id = given or (str(v7()) if writes else None)
        if writes and given is None:
            request = f'{{"write_id":"{write_id}",{request[1:]}'
        limit = json.loads(parts.get("time_limit_ms", "null"))
        if limit is None:
            limit = self.settings["time_limit_ms"]
            request = f'{{"time_limit_ms":{limit},{request[1:]}'
        one_try = (limit + self.settings["extra_wait_ms"]) / 1000
        # The real library looks at every statement. These checks only ever send one.
        if not writes and not json.loads(parts["query"]).startswith("select "):
            raise Ended("refused", "not_a_read", "Only a request that starts with select can be sent as a read.", 0)
        until = time.monotonic() + max(self.settings["total_ms"] / 1000, one_try)
        maybe = writes and given is not None and self.mistake != "trusts_given"
        wait, tries, self_client = self.settings["first_wait_ms"], 0, self.client()
        try:
            while True:
                tries += 1
                progress = [0]
                if tries == 1 or do != "read_each" or self.mistake != "rows_again":
                    rows = []
                try:
                    answer = self.one(self_client, do, request, min(until, time.monotonic() + one_try), progress, rows)
                    return answer, write_id, tries
                except Refused as e:
                    last = Ended("refused", e.code, e.message, tries, progress[0])
                    retry = e.status in AGAIN or self.mistake == "retries_all"
                    if writes and unsure_after(e) and self.mistake != "trusts_500":
                        maybe = True
                    elif writes and maybe and e.settled or self.mistake == "trusts_busy":
                        maybe, retry = False, retry and self.mistake != "trusts_busy"
                    after = (e.retry_after or 0) * 1000
                except NotRun as e:
                    last, retry, after = Ended("no_answer", e.code, str(e), tries), True, 0
                    if self.mistake == "early_is_refusal":
                        last, retry = Ended("refused", "wrong_reply", str(e), tries), False
                except Unsure as e:
                    if self.mistake == "shows_reply":
                        e = Unsure(e.code, f"{e}: {self_client.last.last_piece!r}")
                    last, retry, after = Ended("no_answer", e.code, str(e), tries, progress[0]), True, 0
                    maybe = maybe or writes and self.mistake != "cut_is_refusal"
                pause = max(after, random.uniform(wait / 2, wait)) / 1000
                wait = min(wait * 2, self.settings["longest_wait_ms"])
                in_time = time.monotonic() + pause < until
                if self.mistake == "ignores_time" and not in_time:
                    in_time, until = True, time.monotonic() + 10
                if progress[0] and self.mistake != "rows_again" or not retry or not in_time or self.mistake == "never_retries":
                    break
                if tries >= self.settings["tries"] and self.mistake != "ignores_tries":
                    break
                time.sleep(pause)
                if self.mistake == "new_id" and writes and given is None:
                    old, write_id = write_id, str(v7())
                    request = request.replace(old, write_id)
                if self.mistake == "changes_form":
                    request = request[:-1] + " }"
            if self.mistake == "loses_rows_before":
                last.rows_before = 0
            if maybe:
                last.outcome, last.write_id = "unknown", str(v7()) if self.mistake == "wrong_id" else write_id
            raise last
        finally:
            self.give_back(self_client)

    def manage(self, request):
        """What came back, with the number of tries. A change is only sent again if the last try surely did nothing."""
        asked = json.loads(request)
        is_list = asked["action"].startswith("list_")
        one_try = (self.settings["time_limit_ms"] + self.settings["extra_wait_ms"]) / 1000
        until = time.monotonic() + max(self.settings["total_ms"] / 1000, one_try)
        wait, tries, client = self.settings["first_wait_ms"], 0, self.client()
        client.checks_reply = self.mistake != "change_any_reply"
        client.needs_name = self.mistake != "change_trusts_nameless"
        client.trusts_500 = self.mistake == "change_trusts_500"
        client.any_password = self.mistake == "change_any_password"
        client.keeps_for_changes = self.mistake == "change_kept"
        try:
            while True:
                tries += 1
                client.timeout = min(until - time.monotonic(), one_try)
                after = 0
                try:
                    return client.manage(**asked), tries
                except Refused as e:
                    last, retry, after = Ended("refused", e.code, e.message, tries), e.status == 408 or e.status == 503 and e.retry_after is not None, (e.retry_after or 0) * 1000
                    retry = retry and (is_list or self.mistake != "change_gives_up")
                except NotRun as e:
                    last, retry = Ended("no_answer", e.code, "The change didn't happen. No answer came.", tries), True
                except Unsure as e:
                    said = f"{e}: {client.last.last_piece!r}" if self.mistake == "change_shows_reply" else str(e)
                    last, retry = Ended("no_answer" if is_list else "unknown", e.code, said, tries), is_list or self.mistake == "change_again"
                    if self.mistake == "change_cut_is_refusal" and not is_list:
                        last.outcome = "no_answer"
                    if self.mistake == "change_sounds_sure" and not is_list:
                        last.message = "Something went wrong."
                    if self.mistake == "list_unknown" and is_list:
                        last.outcome = "unknown"
                pause = max(after, random.uniform(wait / 2, wait)) / 1000
                wait = min(wait * 2, self.settings["longest_wait_ms"])
                if not retry or tries >= self.settings["tries"] or time.monotonic() + pause >= until or is_list and self.mistake == "list_once":
                    raise last
                time.sleep(pause)
        finally:
            self.give_back(client)

    def one(self, client, do, request, until, progress, rows):
        """One try. Each row goes on `rows`, and `progress` counts the ones that the app has been given."""
        path = "/structure" if do == "structure" else "/query"
        with client.start(request.encode(), path, until, do in ("write", "structure")) as reading:
            try:
                for row in reading:
                    rows.append(row)
                    progress[0] += do == "read_each"
            except Unsure:
                if self.mistake != "short_answer":
                    raise
                reading.changed = 0
        if self.mistake in CHANGES:
            rows = [tuple(CHANGES[self.mistake](v) for v in row) for row in rows]
        return typed.Whole(reading.columns, rows if reading.columns is not None else None, reading.changed)


def v7():
    return uuid.UUID(int=int(time.time() * 1000) << 80 | 7 << 76 | secrets.randbits(12) << 64 | 2 << 62 | secrets.randbits(62))


def line_for(stub, line):
    parts = typed.members_of(line)
    number, do = int(parts["id"]), json.loads(parts["do"])
    if do == "manage":
        try:
            found, _ = stub.manage(parts["request"])
        except Ended as e:
            return json.dumps({"id": number, "tries": e.tries, "outcome": e.outcome, "code": e.code, "message": e.message})
        return json.dumps({"id": number, "outcome": "worked", "answer": found | {"complete": True}})
    try:
        answer, write_id, tries = stub.run(do, parts["request"])
    except Ended as e:
        found = {"id": number, "tries": e.tries, "outcome": e.outcome, "code": e.code, "message": e.message}
        if e.outcome == "unknown":
            found["write_id"] = e.write_id
        if do == "read_each":
            found["rows_before"] = e.rows_before
        return json.dumps(found)
    if stub.mistake == "other_id_worked":
        write_id = v7()
    named = f',"write_id":"{write_id}"' if do in ("write", "structure") else ""
    return f'{{"id":{number},"tries":{tries},"outcome":"worked"{named},"answer":{typed.write_answer(answer)}}}'


def main(args):
    mistake = None
    if args and args[0] == "--mistake":
        mistake, args = args[1], args[2:]
        if mistake not in MISTAKES | MANAGING_MISTAKES:
            raise SystemExit(f"There's no mistake called {mistake}. They are: {', '.join(MISTAKES | MANAGING_MISTAKES)}")
    if len(args) < 3:
        raise SystemExit(__doc__)
    settings = {}
    for one in args[3:]:
        if not re.fullmatch(r"[a-z_]+=[0-9]+", one):
            raise SystemExit(f"{one!r} isn't a setting and a number")
        settings[one.split("=")[0]] = int(one.split("=")[1])
    with open(args[2], encoding="utf-8") as f:
        password = f.read().removesuffix("\n")
    stub, lock = Stub(args[0], args[1], password, settings, mistake), threading.Lock()

    def work():
        while True:
            with taking:
                line = sys.stdin.readline()
            if not line:
                return
            try:
                said = line_for(stub, line)
            except BaseException:       # A thread that ends quietly would leave the check waiting.
                traceback.print_exc()
                sys.stderr.flush()
                os._exit(3)
            with lock:
                print(said, flush=True)

    taking = threading.Lock()
    workers = [threading.Thread(target=work) for _ in range(stub.settings["threads"])]
    for w in workers:
        w.start()
    for w in workers:
        w.join()


if __name__ == "__main__":
    main(sys.argv[1:])
