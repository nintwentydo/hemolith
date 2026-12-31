#!/usr/bin/env python3
"""Compares what a client said about a change to users, roles or databases with what the server's own lists say.

    managing.py                      every check, with the Blood driver
    managing.py --driver stub        the same, with the driver written in Python
    managing.py --mistakes           plants one mistake at a time in the Python driver, and fails if nothing notices

A proxy between the two spoils things on purpose, as in histories.py. The lists come straight from the server, past the
proxy. What they should be is worked out by hemolith/access/checks/expected.py. See `RULES` for what has to be true.
"""

import argparse
import copy
import itertools
import json
import multiprocessing
import os
import random
import re
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field

import conformance_target
import typed
from programs import STUB, Driver, Stopped, add_arguments, ready
from proxy import BAD_GATEWAY, BROKEN_PAGE, EMPTY, GATEWAY_TIMEOUT, RUBBISH, WRONG_PAGE, Fault, Proxy, http, length_of, managed_by, refusal
from stub_driver import MANAGING_MISTAKES

import manage as rules  # noqa: E402  (typed.py puts the server's checks on the path)
import expected  # noqa: E402  (and manage.py puts this one there)
from client import Refused, Server, permission  # noqa: E402

RULES = {
    "sent again": "A change is only sent again if the last copy surely did nothing.",
    "didn't happen": "A change that worked happened, and once.",
    "did happen": "A change that was refused, or had no answer, didn't happen.",
    "wrong ending": "The ending is the one that the format gives for what came back.",
    "wrong answer": "What came back from a change or a list is what the server said.",
    "sounds sure": "If nobody knows, the error says so, and nothing in it sounds like a refusal.",
    "password": "No password is in anything the driver says, apart from one that Hemolith made and that worked.",
    "own connection": "A change never goes on a connection that was used before.",
    "changed on the way": "The server gets what was asked, and every copy is the same.",
    "lists": "The lists are what the rules make of the changes that happened.",
    "time": "Nothing takes longer than its time limit.",
    "stopped": "The driver never stops or hangs.",
}
SLACK = 30.0            # Seconds. A busy machine has added 23, so this only finds what hangs. hostile.py looks at the times.
SURE = re.compile("(?i)refused|nothing (was )?(changed|sent)|no answer|didn't happen|never started")
QUICK = {"first_wait_ms": 2, "longest_wait_ms": 20}
OLD, NEW, KEEPERS = "Marmalade-Trombone-9914", "Zeppelin-Rhubarb-2207", "Pistachio-Accordion-3381"


@dataclass
class Asked:
    """One request, what the driver said became of it, and every copy that the proxy saw."""

    change: dict
    said: object
    copies: list
    faults: tuple

    @property
    def is_list(self):
        return self.change["action"].startswith("list_")

    @property
    def answer(self):
        return {k: v for k, v in json.loads(self.said.answer_text).items() if k != "complete"}

    def __repr__(self):
        change = {k: v if k != "password" else "…" for k, v in self.change.items()}
        return f"{change} with {[f.kind + (f' {f.at}' if f.at else '') for f in self.faults]}"


def read_reply(reply):
    """The status of a whole reply, and what's in it if that's JSON."""
    head, body = reply.split(b"\r\n\r\n", 1)
    try:
        return int(head.split(b" ")[1]), json.loads(body)
    except ValueError:
        return int(head.split(b" ")[1]), None


def came(seen):
    """The status and the JSON of the reply that the client got to this copy, if it was a whole one that names it."""
    try:
        whole = seen.given.startswith(b"HTTP/1.1 ") and length_of(seen.given)
    except ValueError:
        whole = None
    if not whole:
        return None
    head = seen.given.split(b"\r\n\r\n")[0] + b"\r\n"
    if re.findall(rb"\r\nHemolith-Request: *([^\r\n]*)", head) != [seen.name.encode()] or b"\r\ncontent-length" not in head.lower():
        return None
    status, found = read_reply(seen.given[:whole])
    return (status, found) if isinstance(found, dict) else None


def plain_refusal(seen):
    """The code and whether to try again, if this copy surely did nothing."""
    status, found = came(seen) or (200, {})
    if status in (200, 500, 502, 504) or "error" not in found:
        return None
    error = found["error"]
    if error.get("maybe_done") is not False or error["code"] in typed.LOOK_FIRST:
        return None
    head = seen.given.split(b"\r\n\r\n")[0].lower()
    return error["code"], status == 408 or status == 503 and b"\r\nretry-after:" in head


def from_the_server(copies):
    """Whether what the client got in the end was the server's own reply."""
    return bool(copies and copies[-1].reply) and came(copies[-1]) == read_reply(copies[-1].reply)


def right_answer(seen, change):
    """Whether what came is the answer to this very request."""
    status, found = came(seen) or (0, {})
    try:
        return status == 200 and typed.Managed([json.dumps(found)], change) is not None
    except typed.Bad:
        return False


class Bench:
    """One scene: a server and a proxy of its own, and a driver for each login."""

    def __init__(self, stand_in, command, folder, **settings):
        self.command, self.folder, self.settings = command, folder, {**QUICK, **settings}
        self.problems, self.secrets, self.drivers, self.count, self.kinds = [], set(), {}, Counter(), Counter()
        self.server = Server(stand_in, users=("ada",))
        self.server.__enter__()
        self.password = self.server.passwords["ada"]
        self.secrets.add(self.password)
        self.root, self.proxy = self.server.client(), Proxy(self.server.port)

    def close(self):
        for driver in self.drivers.values():
            code = driver.close()
            if code:
                self.fail("stopped", f"the driver ended with {code}")
        for problem in self.proxy.problems:
            self.fail("stopped", f"the proxy broke: {problem}")
        self.proxy.close()
        self.root.close()
        self.server.__exit__()

    def fail(self, rule, what):
        assert rule in RULES, rule
        self.problems.append((rule, what))

    def driver(self, user, password):
        if (user, password) not in self.drivers:
            self.secrets.add(password)
            self.drivers[user, password] = Driver(self.command, f"127.0.0.1:{self.proxy.port}", user, password, self.folder, **self.settings)
        return self.drivers[user, password]

    def forget_driver(self, user, password):
        driver = self.drivers.pop((user, password), None)
        if driver is not None:
            driver.close()

    def ask(self, change, *faults, user="ada", password=None):
        """Has the driver make one change, or get one list, and checks what can be checked without the server."""
        if "password" in change:
            self.secrets.add(change["password"])
        driver = self.driver(user, password or self.password)
        self.proxy.plan(managed_by(user), faults)
        said = driver.ask("manage", json.dumps(change))
        if said.outcome == "unknown":
            # On a busy machine the client can give up before the proxy has read its request. It gets there all the same.
            self.proxy.wait_for_copies(managed_by(user), said.tries)
        asked = Asked(change, said, self.proxy.copies_of(managed_by(user)), faults)
        self.count[said.outcome] += 1
        self.kinds[change["action"], said.code if said.outcome == "refused" else said.outcome] += 1
        self.check_words(asked)
        self.check_copies(asked)
        self.check_ending(asked)
        return asked

    def check_words(self, asked):
        said, line = asked.said, asked.said.line
        if said.outcome == "worked" and "password" in asked.answer:
            line = line.replace(json.dumps(asked.answer["password"]), "")
            self.secrets.add(asked.answer["password"])
        # What the server made and the client never passed on counts too.
        made = [read_reply(s.reply)[1].get("password") for s in asked.copies if s.reply and isinstance(read_reply(s.reply)[1], dict)]
        for secret in {*self.secrets, *filter(None, made)}:
            if secret in line:
                self.fail("password", f"{asked}: a password is in {line[:400]}")
        if said.outcome == "unknown" and ("may or may not have happened" not in said.message or SURE.search(said.message)):
            self.fail("sounds sure", f"{asked}: nobody knows, and it says {said.message!r}")

    def check_copies(self, asked):
        """What went to the server, and how often."""
        forms = {s.body for s in asked.copies}
        if len(forms) > 1:
            self.fail("changed on the way", f"{asked}: the copies aren't the same: {len(forms)} forms")
        plain = lambda c: {k: v for k, v in c.items() if (k, v) not in (("kind", "ordinary"), ("roles", []))}
        if any(plain(json.loads(body)) != plain(asked.change) for body in forms):
            self.fail("changed on the way", f"{asked}: the server got something else")
        if asked.is_list:
            return
        for before, after in zip(asked.copies, asked.copies[1:]):
            if plain_refusal(before) is None:
                self.fail("sent again", f"{asked}: copy {after.copy + 1} went out when nobody knew what became of the one before")
        for one in asked.copies:
            if any(s.connection == one.connection and s.at < one.at for s in list(self.proxy.seen)):
                self.fail("own connection", f"{asked}: it went on a connection that was used before")

    def check_ending(self, asked):
        said, copies = asked.said, asked.copies
        one_try = self.settings.get("time_limit_ms", 30_000) + self.settings.get("extra_wait_ms", 5_000)
        most = max(self.settings.get("total_ms", 60_000), one_try) if asked.is_list or len(copies) > 1 else one_try + self.settings.get("connect_ms", 5_000)
        if said.seconds > most / 1000 + SLACK:
            self.fail("time", f"{asked} took {said.seconds:.1f} s, and its limit was {most} ms")
        if asked.is_list:
            status, found = copies and came(copies[-1]) or (0, {})
            wanted = "worked" if copies and right_answer(copies[-1], asked.change) else "refused" if "error" in found and status not in (200, 502, 504) else "no_answer"
            if said.outcome == "unknown" or said.outcome != wanted and said.seconds < one_try / 1000 * 0.8:
                self.fail("wrong ending", f"{asked}: a list ended as {said.outcome} {said.code}, and should be {wanted}")
            return
        # If it ran out of time, whatever came later doesn't count.
        in_time = said.seconds < one_try / 1000 * 0.8
        wanted = set()
        if not copies:
            wanted = {("no_answer", None)}
        elif refused := plain_refusal(copies[-1]):
            wanted = {("refused", refused[0]), ("refused", "unknown_refusal")}
            if refused[1] and len(copies) < self.settings.get("tries", 6) and in_time:
                self.fail("wrong ending", f"{asked}: it gave up after {refused[0]}, and that goes away")
        elif right_answer(copies[-1], asked.change):
            wanted = {("worked", None)}
        else:
            wanted = {("unknown", None)}
        # A reset can throw away what was sent just before it.
        if not in_time or copies and copies[-1].fault.reset:
            wanted.add(("unknown", None))
        if not any(said.outcome == ending and code in (None, said.code) for ending, code in wanted):
            self.fail("wrong ending", f"{asked}: it ended as {said.outcome} {said.code}, and should be one of {sorted(map(str, wanted))}")

    def check_truth(self, asked):
        """What the driver said against what the server did, once all of it has arrived."""
        done = [s for s in asked.copies if s.reply and read_reply(s.reply)[0] == 200]
        said = asked.said
        if len(done) > 1 and not asked.is_list:
            self.fail("sent again", f"{asked}: the server did it {len(done)} times")
        if said.outcome == "worked":
            if not done:
                self.fail("didn't happen", f"{asked}: it said that it worked, and the server never did it")
            elif all(asked.answer != {k: v for k, v in read_reply(s.reply)[1].items() if k != "complete"} for s in done):
                self.fail("wrong answer", f"{asked}: it gave another answer than the server's")
        elif said.outcome in ("refused", "no_answer") and done and not asked.is_list:
            self.fail("did happen", f"{asked}: it said {said.outcome} {said.code}, and it happened")
        return len(done)


# --- Every byte --------------------------------------------------------------------------------------------


def office(b):
    """What the changes below start from."""
    m = b.root.manage
    for role in ("orders", "spare"):
        m("create_role", role=role)
    m("grant", role="orders", permissions=[permission("read:1.1"), permission("read:1")])
    m("create_user", user="keeper", kind="manager", password=KEEPERS)
    m("allow_handing_out", user="keeper", role="orders")
    m("create_user", user="app", roles=["orders"], password=OLD)
    b.server.log_in("keeper", KEEPERS).manage("create_user", user="kept", roles=["orders"], password=OLD)
    m("create_database", database="farm")


def keeper_again(b):
    b.root.manage("create_user", user="keeper", kind="manager", password=KEEPERS)
    b.root.manage("allow_handing_out", user="keeper", role="orders")
    b.server.log_in("keeper", KEEPERS).manage("create_user", user="kept", roles=["orders"], password=OLD)


def hand_again(b):
    b.root.manage("allow_handing_out", user="keeper", role="orders")
    b.root.manage("give_role", user="kept", role="orders")


ALL_ORDERS = [permission("read:1.1")]
# Each change, and what puts everything back.
ACTIONS = {
    "a user": ({"action": "create_user", "user": "new", "roles": ["orders"]}, ("remove_user", {"user": "new"})),
    "a user with a password": ({"action": "create_user", "user": "new", "password": NEW}, ("remove_user", {"user": "new"})),
    "a new password": ({"action": "replace_password", "user": "app"}, ("replace_password", {"user": "app", "password": OLD})),
    "a password that's chosen": ({"action": "replace_password", "user": "app", "password": NEW}, ("replace_password", {"user": "app", "password": OLD})),
    "a manager goes": ({"action": "remove_user", "user": "keeper"}, keeper_again),
    "a role is given": ({"action": "give_role", "user": "app", "role": "spare"}, ("take_role", {"user": "app", "role": "spare"})),
    "a role is taken": ({"action": "take_role", "user": "app", "role": "orders"}, ("give_role", {"user": "app", "role": "orders"})),
    "handing out": ({"action": "allow_handing_out", "user": "keeper", "role": "spare"}, ("stop_handing_out", {"user": "keeper", "role": "spare"})),
    "no more handing out": ({"action": "stop_handing_out", "user": "keeper", "role": "orders"}, hand_again),
    "a role": ({"action": "create_role", "role": "new"}, ("remove_role", {"role": "new"})),
    "a role goes": ({"action": "remove_role", "role": "spare"}, ("create_role", {"role": "spare"})),
    "a permission": ({"action": "grant", "role": "spare", "permissions": [permission("export:*")]}, ("revoke", {"role": "spare", "permissions": [permission("export:*")]})),
    "a permission goes": ({"action": "revoke", "role": "orders", "permissions": ALL_ORDERS}, ("grant", {"role": "orders", "permissions": ALL_ORDERS})),
    "a database": ({"action": "create_database", "database": "new"}, ("remove_database", {"database": "new"})),
    "a database goes": ({"action": "remove_database", "database": "farm"}, ("create_database", {"database": "farm"})),
    "users": ({"action": "list_users"}, None),
    "roles": ({"action": "list_roles"}, None),
    "databases": ({"action": "list_databases"}, None),
}


def picture(b, change):
    """All that the lists say, in an order of its own, because something that's made again goes to the end."""
    users, roles, databases = (b.root.manage(f"list_{w}")[w] for w in ("users", "roles", "databases"))
    seen = [sorted(json.dumps(x, sort_keys=True) for x in found) for found in (users, roles, databases)]
    # No list shows a password.
    return (*seen, rules.works(b.server, "app", OLD)) if change["action"] == "replace_password" else (*seen, None)


def put_back(b, undo):
    undo(b) if callable(undo) else b.root.manage(undo[0], **undo[1])


def every_byte(b, name, side, reset, part, parts):
    """Cuts one exchange after every byte. A change has to end as unknown, and go out once. A list has to come all the same."""
    office(b)
    change, undo = ACTIONS[name]
    before = picture(b, change)
    whole = b.ask(change)
    if whole.said.outcome != "worked":
        return b.fail("wrong ending", f"{whole}: with nothing wrong, it ended as {whole.said}")
    after = picture(b, change)
    if undo is None:
        after = before
    elif after == before:
        b.fail("didn't happen", f"{whole}: the lists don't show it")
    else:
        put_back(b, undo)
        if picture(b, change) != before:
            raise SystemExit(f"{name}: putting it back doesn't work")
    seen = whole.copies[0]
    # Each request has a longer name than the first, once they're counted in tens.
    for at in range(part, (seen.length + 3 if side == "cut_request" else len(seen.reply)) + 1, parts):
        asked = b.ask(change, Fault(side, at, reset=reset))
        b.proxy.wait_for_all()
        done, now = b.check_truth(asked), picture(b, change)
        # The server only had all of it if the reply was what got cut, or if the cut came after the end of the request.
        reached = side == "cut_reply" or at >= asked.copies[0].length
        if now != (after if reached else before):
            b.fail("lists", f"{asked}: it {'reached' if reached else 'never reached'} the server, and the lists {'are as before' if now == before else 'changed'}")
        if undo is None:
            if asked.said.outcome != "worked":
                b.fail("wrong ending", f"{asked}: a list that was cut once ended as {asked.said}")
        elif now != before:
            put_back(b, undo)
        if len(b.problems) > 20:
            return


# --- One thing going wrong ---------------------------------------------------------------------------------


BUSY = refusal(503, "management_busy")
FULL = http(503, json.dumps({"error": {"code": "too_many_connections", "message": "Full.", "settled": False, "maybe_done": False}}), "application/json", "Retry-After: 0")
ODD = {
    "busy, then an answer": (Fault("page", page=BUSY), Fault("page", page=refusal(503, "too_busy"))),
    "busy, and it may have happened": (Fault("page", page=refusal(503, "management_busy", maybe_done=True), reaches=True),),
    "busy, with no name": (Fault("page", page=BUSY, names=False),),
    "a full server": (Fault("page", page=FULL, names=False),),
    "busy, then a cut": (Fault("page", page=BUSY), Fault("cut_reply", 90)),
    "a refusal with no name": (Fault("page", page=refusal(409, "name_taken"), names=False, reaches=True),),
    "a refusal with no marks": (Fault("page", page=refusal(409, "name_taken", settled=None, maybe_done=None), reaches=True),),
    "a 500 that sounds sure": (Fault("page", page=refusal(500, "not_saved"), reaches=True),),
    "a code that means to look first": (Fault("page", page=refusal(409, "saved_without_answer"), reaches=True),),
    "a proxy's page": (Fault("page", page=BAD_GATEWAY, reaches=True),),
    "a proxy that waited too long": (Fault("page", page=GATEWAY_TIMEOUT, reaches=True),),
    "a page that isn't JSON": (Fault("page", page=WRONG_PAGE, reaches=True),),
    "nothing in it": (Fault("page", page=EMPTY, reaches=True),),
    "not HTTP": (Fault("page", page=RUBBISH, reaches=True),),
    "no name on the answer": (Fault(names=False),),
    "an answer that says it goes on": (Fault("longer"),),
    "half an answer that looks whole": (Fault("short", 9),),
    "half a password": (Fault("page", page=http(200, '{"password":"Jr7wPq20cVn","complete":true}'), reaches=True),),
    "the answer twice": (Fault("twice"),),
    "something after the answer": (Fault("leftover"),),
    "someone else's answer": (Fault("old", reaches=True),),
    "someone else's answer, and the server had nothing": (Fault("old"),),
    "no answer at all": (Fault("drop"),),
    "an answer that's late": (Fault("late", ms=1200),),
}


def one_thing(b, part, parts):
    """Each odd reply to each change, against the lists."""
    office(b)
    b.root.manage("create_role", role="noise")
    for number, (name, (change, undo)) in enumerate(ACTIONS.items()):
        if number % parts != part:
            continue
        before = picture(b, change)
        for odd, faults in ODD.items():
            if undo is None and not all(f.names for f in faults):
                continue        # Nobody can tell that an old reply with no name isn't for this list.
            # Someone else's answer has to be there first.
            b.ask({"action": "list_databases"} if change["action"] != "list_databases" else {"action": "list_users"})
            b.ask({"action": "give_role", "user": "kept", "role": "orders"})
            asked = b.ask(change, *faults)
            b.proxy.wait_for_all()
            done, now = b.check_truth(asked), picture(b, change)
            if (now != before) != (done == 1 and undo is not None):
                b.fail("lists", f"{odd}: {asked}: the server did it {done} times, and the lists {'are as before' if now == before else 'changed'}")
            if undo is None and asked.said.outcome not in ("worked", "refused") and odd != "no answer at all":
                b.fail("wrong ending", f"{odd}: {asked}: one odd reply was the end of a list: {asked.said}")
            if now != before:
                put_back(b, undo)
    # A list that never comes changes nothing, so that's sure too.
    asked = b.ask({"action": "list_users"}, *[Fault("cut_reply", 50)] * 6)
    if (asked.said.outcome, len(asked.copies)) != ("no_answer", 6):
        b.fail("wrong ending", f"{asked}: it was cut every time, and it ended as {asked.said}")
    # A server that isn't there. Nothing went out.
    b.proxy.refuse()
    b.proxy.close_all()
    for name in ("a user", "users"):
        asked = b.ask(ACTIONS[name][0])
        if (asked.said.outcome, asked.said.code, len(asked.copies)) != ("no_answer", "no_connection", 0):
            b.fail("wrong ending", f"{asked}: with no server, it ended as {asked.said}")
    b.proxy.listen()


# --- The server's own failures ------------------------------------------------------------------------------


def bad_disk(b):
    """The stand-in's disk fails in each way it can. Sometimes the server knows that nothing changed, and sometimes nobody does."""
    office(b)
    sure = 0
    for fates in ("n", "f", "o", "w", "oO", "wO", "wW", "wN", "wF"):
        for name, (change, undo) in ACTIONS.items():
            if undo is None:
                continue
            before = picture(b, change)
            b.root.ask(f"disk {fates}")
            asked = b.ask(change)
            done = b.check_truth(asked)
            if done:
                b.fail("didn't happen", f"{asked}: a bad disk ({fates}), and the server said that it worked")
            sure += asked.said.outcome == "refused"
            if len(asked.copies) != 1:
                b.fail("sent again", f"{asked}: a bad disk ({fates}), and it went out {len(asked.copies)} times")
            if asked.said.outcome == "unknown" and "database" not in change:
                # The server isn't sure yet, so it says so even for a list.
                shown = b.ask({"action": "list_users"})
                if shown.said.outcome != "refused" or shown.said.code != "not_saved":
                    b.fail("wrong ending", f"{shown}: after a bad disk ({fates}), a list ended as {shown.said}")
            b.root.ask("disk y")
            now = settled(b, change)
            if asked.said.outcome == "refused" and now != before:
                b.fail("did happen", f"{asked}: a bad disk ({fates}), it said {asked.said.code}, and the lists changed")
            if now != before:
                put_back(b, undo)
    if not sure:
        b.fail("wrong ending", "the server was never sure")


def settled(b, change):
    """The lists, once the server knows what's on its disk."""
    until = time.monotonic() + 30
    while True:
        try:
            return picture(b, change)
        except Refused as e:
            if e.code != "not_saved" or time.monotonic() > until:
                raise
            time.sleep(0.05)


def tables_are_shut(b):
    """No tables can be read, so a permission for one can't be given."""
    office(b)
    change = {"action": "grant", "role": "spare", "permissions": [permission("add:1.2")]}
    before = picture(b, change)
    for how in ("yes", "maybe"):        # Nothing was saved either way, and the server says so.
        b.root.ask(f"shut {how}")
        asked = b.ask(change)
        b.root.ask("shut no")
        b.check_truth(asked)
        if asked.said.outcome != "refused" or picture(b, change) != before:
            b.fail("wrong ending", f"{asked}: with the tables shut ({how}), it ended as {asked.said}")


def held(b):
    """The server is still at it when the client stops waiting. The change happens after that, once."""
    office(b)
    change = {"action": "grant", "role": "spare", "permissions": [permission("add:1.2")]}
    for _ in range(3):
        before = picture(b, change)
        b.root.ask("hold tables")
        asked = b.ask(change)
        if asked.said.outcome != "unknown":
            b.fail("wrong ending", f"{asked}: the server never answered, and it ended as {asked.said}")
        if picture(b, change) != before:
            b.fail("lists", f"{asked}: it happened while the server was held")
        b.root.ask("hold nothing")
        b.proxy.wait_for_all()
        # The client has gone by then. The server may do the change all the same, or see that nobody's there.
        if b.check_truth(asked) == 1:
            if picture(b, change) == before:
                b.fail("lists", f"{asked}: the server said that it worked, and the lists don't show it")
            b.root.manage("revoke", role="spare", permissions=change["permissions"])


# --- Passwords that come back --------------------------------------------------------------------------------


def turned(password, how):
    """A password, as something could send it back."""
    import base64
    import urllib.parse
    return {"as it is": password, "backwards": password[::-1], "in capitals": password.upper(), "in base64": base64.b64encode(password.encode()).decode(),
            "in hex": password.encode().hex(), "with %": "".join(f"%{c:02X}" for c in password.encode()), "in halves": f"{password[:12]} … {password[12:]}",
            "quoted": urllib.parse.quote(json.dumps(password)), "its start": password[:9], "its end": password[-9:]}[how]


HOWS = ("as it is", "backwards", "in capitals", "in base64", "in hex", "with %", "in halves", "quoted", "its start", "its end")


def comes_back(b):
    """A server or a proxy that sends the request back, in every place an error has. None of it may come out."""
    office(b)
    for name in ("a user with a password", "a password that's chosen"):
        change, undo = ACTIONS[name]
        for how in HOWS:
            text = turned(NEW, how)
            pages = [http(status, json.dumps({"error": error})) for status in (400, 409, 500, 503) for error in (
                {"code": "name_taken", "message": f"Bad: {text}", "settled": False, "maybe_done": False}, {"code": text, "message": "Odd.", "settled": False, "maybe_done": False},
                {"code": "bad_json", "message": "Odd.", "settled": False, "maybe_done": True, "details": {"body": text}})]
            pages += [http(200, json.dumps({"password": text, "complete": True})), http(200, json.dumps({text: 1, "complete": True})), http(502, f"<html>{text}</html>", "text/html"), text.encode(),
                      f"HTTP/1.1 {text} X\r\n\r\n".encode(), http(200, '{"complete":true}').replace(b"\r\n", f"\r\nX: {text}\r\nHemolith-Request: {text}\r\n".encode(), 1)]
            for page, names in itertools.product(pages, (True, False)):
                asked = b.ask(change, Fault("page", page=page, names=names), Fault("page", page=page, names=names))
                line = asked.said.line
                for secret in (NEW, *(turned(NEW, h) for h in HOWS)):
                    # Any 8 characters in a row are too many.
                    if any(secret[i:i + 8] in line for i in range(len(secret) - 7)):
                        b.fail("password", f"{name}, {how}: part of the password is in {line[:400]}")
                        break


# --- Many users at once --------------------------------------------------------------------------------------


NAMES = rules.NAMES
KINDS = ["create", "remove", "password", "give", "take", "hand", "unhand", "newrole", "delrole", "grant", "revoke", "users", "rolelist"]
WEIGHTS = [24, 5, 6, 14, 6, 10, 5, 7, 3, 9, 5, 5, 4]


@dataclass
class Move:
    """What one user asks for: for the rules, and for the server."""

    what: str
    login: int          # Its place in `World.logins`.
    password: str       # What that login used.
    args: tuple
    change: dict
    answer: str | None  # The field that comes back.
    asked: Asked = None

    def play(self, w):
        """What the rules say. The login is looked at first, and it can be gone by then."""
        who = w.actor(self.login)
        if who is None or who.password != self.password:
            return "bad_login"
        return expected.reply(getattr(w, self.what), self.login, *self.args)


def some_fault(rng, is_list):
    kind = rng.choices(["pass", "cut_request", "cut_reply", "drop", "late", "slow", "short", "twice", "leftover", "old", "swap", "page", "longer", "unended"], [16, 3, 5, 0.3, 1, 1, 1, 1, 1, 2, 2, 6, 0.5, 0.5])[0]
    at, reset, names = rng.choice([0, rng.randrange(400), rng.randrange(400)]), rng.random() < 0.3, rng.random() < 0.8 or is_list
    if kind in ("late", "slow"):
        return Fault(kind, at, ms=rng.choice([5, 30, 700]), reset=reset)
    if kind == "swap":
        return Fault(kind, ms=rng.choice([5, 50]))
    if kind == "old":
        return Fault(kind, rng.randrange(20), reaches=rng.random() < 0.5)
    if kind == "page":
        unsure = rng.random() < 0.6
        page = rng.choice([BAD_GATEWAY, GATEWAY_TIMEOUT, BROKEN_PAGE, WRONG_PAGE, EMPTY, RUBBISH, refusal(500, "not_saved"), refusal(503, "management_busy", maybe_done=True)]) if unsure else BUSY
        # A sure refusal from something in between would be a lie if the server had the request.
        return Fault("page", page=page, names=names, reaches=unsure and rng.random() < 0.6 or page is BUSY and not names)
    return Fault(kind, at, reset=reset)


class History:
    """Several users change things at once, for a while. After each round, some order of what happened has to explain the lists."""

    def __init__(self, b, seed):
        self.b, self.rng, self.world, self.number = b, random.Random(seed), expected.World(), 0
        self.seed = seed
        self.world.setup("ada", b.password)
        for role in ("reader", "writer"):
            b.root.manage("create_role", role=role)
            self.world.newrole(0, role)
        for name, kind in (("bo", "admin"), ("fay", "manager"), ("eli", "manager")):
            password = self.new_password()
            b.root.manage("create_user", user=name, kind=kind, password=password)
            self.world.create(0, name, kind, [], password)
        for name, role in (("fay", "reader"), ("fay", "writer"), ("eli", "reader")):
            b.root.manage("allow_handing_out", user=name, role=role)
            self.world.hand(0, name, role)

    def new_password(self):
        self.number += 1
        return f"a-password-numbered-{self.seed}-{self.number:04d}"

    def move(self, who):
        """Something for this user to ask for. More than half the time it makes sense."""
        w, rng = self.world, self.rng
        what = rng.choices(KINDS, WEIGHTS)[0]
        mine = [p for p in w.people if p.name != "ada" and (who.kind == "admin" or p.maker is who)]
        # ada is who asks for the lists, so nobody touches that one.
        person = lambda wanted=lambda p: True: rng.choice([p.name for p in mine if wanted(p)] or ["dee"]) if rng.random() < 0.8 else rng.choice([n for n in expected.USER_NAMES if n != "ada"])
        known = [r.name for r in w.roles if who.kind == "admin" or r in who.list]
        role = lambda: rng.choice(known) if known and rng.random() < 0.8 else rng.choice(expected.ROLE_NAMES)
        password, made = (self.new_password() if rng.random() < 0.95 else "Qz7-kumquat"), rng.random() < 0.4
        if what == "create":
            free = [n for n in expected.USER_NAMES if w.person(n) is None]
            kind = "ordinary" if who.kind == "manager" and rng.random() < 0.9 else rng.choices(["admin", "manager", "ordinary"], [1, 4, 6])[0]
            args = (rng.choice(free) if free and rng.random() < 0.8 else rng.choice(expected.USER_NAMES), kind, sorted({role() for _ in range(rng.choice([0, 1, 2]))}), password)
        elif what == "remove":
            args = (person(),)
        elif what == "password":
            args = (person(), password)
        elif what in ("give", "take"):
            args = (person(), role())
        elif what in ("hand", "unhand"):
            args = (person(lambda p: p.kind == "manager"), role())
        elif what in ("newrole", "delrole"):
            args = (rng.choice(expected.ROLE_NAMES) if what == "newrole" else role(),)
        elif what in ("grant", "revoke"):
            args = (role(), rng.choice(expected.PERMISSIONS))
        else:
            return Move(what, who.number, who.password, (), {"action": "list_users" if what == "users" else "list_roles"}, None)
        fields, answer = rules.fields_for(what, (who.number, *args), rng)
        if what in ("create", "password") and made:
            # Hemolith makes it. The rules get a stand-in for it, which says that nobody knows it yet.
            self.number += 1
            del fields["password"]
            args, answer = (*args[:-1], f"made by Hemolith, number {self.number}"), "password"
        return Move(what, who.number, who.password, args, {"action": NAMES[what], **fields}, answer)

    def round(self, pool, at_once):
        b, w, rng = self.b, self.world, self.rng
        able = [p for p in w.people if p.kind != "ordinary" and not p.password.startswith("made by")]
        chosen = [w.people[0]] + [p for p in able if p.name != "ada"]
        chosen = rng.sample(chosen, min(at_once, len(chosen)))
        moves = [self.move(p) for p in chosen]
        faults = [tuple(some_fault(rng, m.what in ("users", "rolelist")) for _ in range(rng.choice([1, 1, 2]))) for m in moves]
        for p in chosen:
            b.driver(p.name, p.password)

        def go(move, person, plan):
            move.asked = b.ask(move.change, *plan, user=person.name, password=person.password)

        for done in [pool.submit(go, m, p, f) for m, p, f in zip(moves, chosen, faults)]:
            done.result()
        b.proxy.wait_for_all()
        for move in moves:
            b.check_truth(move.asked)
        self.explain(moves)

    def explain(self, moves):
        """Looks for an order, and for what became of each unknown change, that give what the lists and the endings say."""
        b = self.b
        users, roles = rules.shown_users(b.root.manage("list_users")), rules.shown_roles(b.root.manage("list_roles"))
        open_ones = [m for m in moves if m.asked.said.outcome == "unknown"]
        # These say nothing about the rules: nothing reached the server, or something in between refused it.
        apart = [m for m in moves if m.asked.said.outcome == "no_answer" or m.asked.said.outcome == "refused" and not from_the_server(m.asked.copies)]
        works = {}
        for order in itertools.permutations(m for m in moves if m not in apart):
            for happened in itertools.product((True, False), repeat=len(open_ones)):
                skipped = [m for m, did in zip(open_ones, happened) if not did]
                w = copy.deepcopy(self.world)
                if all(self.fits(m, m.play(w)) for m in order if m not in skipped) and w.users(0) == users and w.rolelist(0) == roles and self.passwords_fit(w, moves, works):
                    self.world = w
                    return self.tidy(moves)
        b.fail("lists", f"history {self.seed}: no order of these explains the lists: {[(m.asked, m.asked.said) for m in moves]}\n    before: {self.world.users(0)}\n            {self.world.rolelist(0)}\n    now:    {users}\n            {roles}")
        raise StopIteration

    def fits(self, move, right):
        """Whether the driver's ending is what the rules say, in this order."""
        said = move.asked.said
        if said.outcome == "unknown":
            return True
        if said.outcome == "refused":
            return right.split(" ")[0] in (said.code, "bad_login" if said.code == "bad_login" else said.code)
        if not right.startswith("ok"):
            return False
        answer = move.asked.answer
        if move.what in ("users", "rolelist"):
            return right == (rules.shown_users if move.what == "users" else rules.shown_roles)(answer)
        if move.answer in (None, "password"):
            return set(answer) == ({"password"} if move.answer else set())
        got = sorted(map(rules.as_words, answer[move.answer])) if move.answer == "still_allowed_by" else answer[move.answer]
        return {move.answer: got} == {move.answer: [x for x in right[3:].split(",") if x]}

    def passwords_fit(self, w, moves, works):
        """No list shows a password, so this logs in with each one that may have changed."""
        def can(name, password):
            if (name, password) not in works:
                works[name, password] = rules.works(self.b.server, name, password)
            return works[name, password]

        given = {m.args[-1]: m.asked.answer["password"] for m in moves if m.answer == "password" and m.asked.said.outcome == "worked"}
        for p in w.people:
            if p.name in {m.args[0] for m in moves if m.args}:
                before = next((q.password for q in self.world.people if q.number == p.number), None)
                password = given.get(p.password, p.password)
                if password.startswith("made by"):
                    if before and not before.startswith("made by") and can(p.name, before):
                        return False
                elif not can(p.name, password):
                    return False
        return True

    def tidy(self, moves):
        """Puts the real passwords in place of the stand-ins. One that nobody knows is replaced, as someone would."""
        given = {m.args[-1]: m.asked.answer["password"] for m in moves if m.answer == "password" and m.asked.said.outcome == "worked"}
        for p in self.world.people:
            p.password = given.get(p.password, p.password)
            if p.password.startswith("made by"):
                p.password = self.new_password()
                self.b.root.manage("replace_password", user=p.name, password=p.password)
        live = {(p.name, p.password) for p in self.world.people}
        for key in [k for k in self.b.drivers if k not in live]:
            self.b.forget_driver(*key)


def history(b, seed, rounds):
    h = History(b, seed)
    with ThreadPoolExecutor(4) as pool:
        for _ in range(rounds):
            try:
                h.round(pool, h.rng.choice([1, 2, 3, 3, 4]))
            except StopIteration:
                return


# --- The program that runs conformance's questions ------------------------------------------------------------


def a_database_for_each_question(b):
    """conformance_target.py makes a database and removes the one before it, and leaves none behind."""
    client = typed.Typed(b.server.port, "ada", b.password)
    before, made, names = b.root.manage("list_databases"), [], set()
    for _ in range(5):
        conformance_target.make_empty_database(client, made)
        names.add(client.database)
        if b.root.manage("list_databases")["databases"] != before["databases"] + [client.database] or made != [client.database]:
            b.fail("lists", f"there should be one database for a question, and there are {b.root.manage('list_databases')}")
    b.root.manage("remove_database", database=client.database)     # Someone else was quicker.
    conformance_target.remove_databases(client, made)
    if len(names) != 5 or made or b.root.manage("list_databases") != before:
        b.fail("lists", "conformance_target.py left something behind")
    client.close()


# --- Running them -------------------------------------------------------------------------------------------


SHORT = {"time_limit_ms": 700, "extra_wait_ms": 100, "total_ms": 1600}


def scenes(histories, rounds, seed):
    """Every scene by name, with its settings."""
    found = {}
    for name in ACTIONS:
        for side, reset in itertools.product(("cut_request", "cut_reply"), (False, True)):
            for part in range(2):
                found[f"every byte: {name}, {side}{', reset' if reset else ''}, part {part + 1}"] = (every_byte, (name, side, reset, part, 2), {})
    for part in range(6):
        found[f"one thing, part {part + 1}"] = (one_thing, (part, 6), SHORT)
    found |= {"a bad disk": (bad_disk, (), {}), "tables are shut": (tables_are_shut, (), {}), "held": (held, (), SHORT), "comes back": (comes_back, (), {"tries": 2}),
              "a database for each question": (a_database_for_each_question, (), {})}
    for n in range(histories):
        found[f"history {seed + n}"] = (history, (seed + n, rounds), {"time_limit_ms": 400, "extra_wait_ms": 100, "total_ms": 1500})
    return found


def run_scene(job):
    name, (scene, args, settings), stand_in, command, folder = job
    b = None
    try:
        b = Bench(stand_in, command, folder, **settings)
        try:
            scene(b, *args)
        except Stopped as e:
            b.fail("stopped", str(e))
        finally:
            b.close()
        return name, b.problems, b.count, b.kinds
    except BaseException:       # A mistake in the check mustn't look like one in the client.
        return name, [("the check broke", traceback.format_exc())] + (b.problems if b else []), Counter(), Counter()


def run_all(chosen, stand_in, command, folder, at_once):
    jobs = [(name, scene, stand_in, command, folder) for name, scene in chosen.items()]
    with ProcessPoolExecutor(at_once, mp_context=multiprocessing.get_context("fork")) as pool:
        yield from pool.map(run_scene, jobs)


# What each mistake breaks, and a scene that notices.
NOTICED_BY = {
    "change_again": ("sent again", "every byte: a role, cut_reply, part 1"),
    "change_cut_is_refusal": ("did happen", "every byte: a role, cut_reply, part 1"),
    "change_trusts_nameless": ("wrong ending", "one thing, part 1"),
    "change_trusts_500": ("wrong ending", "one thing, part 1"),
    "change_any_reply": ("wrong ending", "one thing, part 1"),
    "change_any_password": ("wrong ending", "one thing, part 1"),
    "change_shows_reply": ("password", "comes back"),
    "change_kept": ("own connection", "one thing, part 1"),
    "change_gives_up": ("wrong ending", "one thing, part 1"),
    "change_sounds_sure": ("sounds sure", "every byte: a role, cut_reply, part 1"),
    "list_unknown": ("wrong ending", "one thing, part 4"),
    "list_once": ("wrong ending", "every byte: users, cut_reply, part 1"),
}


# Refusals by the server's own rules, which the histories have to come across.
WANTED = ("not_allowed", "bad_login", "unknown_user", "unknown_role", "name_taken", "password_too_short", "not_a_manager", "maker_cannot_hand_out")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    parser.add_argument("--mistakes", action="store_true")
    parser.add_argument("--only", default="", help="only the scenes with these words in their name, with | between choices")
    parser.add_argument("--histories", type=int, default=60)
    parser.add_argument("--rounds", type=int, default=40)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--at-once", type=int, default=8)
    o = parser.parse_args()
    every = scenes(o.histories, o.rounds, o.seed)
    if o.mistakes:
        o.driver = "stub"
    with ready(o) as (stand_in, command, folder):
        if o.mistakes:
            assert set(NOTICED_BY) == set(MANAGING_MISTAKES), set(NOTICED_BY) ^ set(MANAGING_MISTAKES)
            wanted = {scene: every[scene] for _, scene in NOTICED_BY.values()}
            broken = [(name, problems[:2]) for name, problems, _, _ in run_all(wanted, stand_in, STUB, folder, o.at_once) if problems]
            if broken:
                raise SystemExit(f"These have to pass with no mistake: {broken}")
            print("Every scene passes with no mistake.", flush=True)
            missed = 0
            for mistake, (rule, scene) in NOTICED_BY.items():
                (_, problems, _, _), = run_all({scene: every[scene]}, stand_in, [*STUB, "--mistake", mistake], folder, 1)
                broke = Counter(rule for rule, _ in problems)
                missed += rule not in broke
                print(f"{'noticed' if rule in broke else 'MISSED '} {mistake} ({MANAGING_MISTAKES[mistake]}): {dict(broke)} in '{scene}'", flush=True)
            print(f"\n{len(NOTICED_BY) - missed} of {len(NOTICED_BY)} mistakes noticed")
            return 1 if missed else 0
        chosen = {name: scene for name, scene in every.items() if any(w in name for w in o.only.split("|"))}
        started, count, kinds, bad = time.monotonic(), Counter(), Counter(), 0
        for name, problems, counts, seen in run_all(chosen, stand_in, command, folder, o.at_once):
            count += counts
            kinds += seen if name.startswith("history") else Counter()
            bad += bool(problems)
            for rule, what in problems[:5]:
                print(f"PROBLEM [{name}] {RULES.get(rule, rule)}\n    {what[:1500] if rule in RULES else what[-1500:]}", flush=True)
        rare = []
        if o.histories >= 60 and not o.only:
            # Everything has to have come up a few times, or the histories show nothing.
            rare = [f"{a} {ending}" for a in typed.GIVES if "database" not in a for ending in ("worked", *(() if a.startswith("list_") else ("unknown",))) if kinds[a, ending] < 5]
            codes = Counter()
            for (_, ending), n in kinds.items():
                codes[ending] += n
            rare += [code for code in WANTED if codes[code] < 5]
            if rare:
                print(f"PROBLEM These came up fewer than 5 times in the histories: {rare}")
        endings = ", ".join(f"{n} {ending}" for ending, n in sorted(count.items()))
        print(f"\n{len(chosen) - bad} of {len(chosen)} scenes fine, with {sum(count.values())} requests ({endings}), in {time.monotonic() - started:.0f} seconds.")
        return 1 if bad or rare or not chosen else 0


if __name__ == "__main__":
    sys.exit(main())
