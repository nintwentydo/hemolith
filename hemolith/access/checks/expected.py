#!/usr/bin/env python3
"""Works out what hemolith.access should answer, without using any of its code.

It writes three Blood test files next to itself:

  permission_answers_tests.blood  every permission, and every pair, against every need
  history_tests.blood             thousands of random requests, with each reply and the state after it
  password_hashes_tests.blood     a few passwords and their hashes

Run it with no arguments to write them, or with --check to see whether they're up to date.
`--history N --step S` prints the state in words after step S of history N, to help when a digest differs.
"""

import hashlib
import itertools
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# --- What a role allows -------------------------------------------------------------------------
#
# A permission is a tuple of plain words. "*" means all tables, or every database.

ACTIONS = ["read", "add", "change", "delete"]
DATABASES = [1, 2]
OLD_TABLES = [1, 2]
LATER_TABLE = 3  # Made after the roles were set up, so no role names it.

PERMISSIONS = (
    [(a, d, t) for a in ACTIONS for d in DATABASES for t in OLD_TABLES + ["*"]]
    + [("structure", d) for d in DATABASES]
    + [("export", d) for d in DATABASES + ["*"]]
)
NEEDS = (
    [(a, d, t) for a in ACTIONS for d in DATABASES for t in OLD_TABLES + [LATER_TABLE]]
    + [("structure", d) for d in DATABASES]
    + [("export", d) for d in DATABASES]
)


def allows(have, want):
    """Whether one permission is enough for `want`, which may itself cover all tables or databases."""
    if want[0] == "structure":
        return have == want
    if want[0] == "export":
        return have[0] == "export" and have[1] in ("*", want[1])
    if have[0] == want[0]:
        right_action = True
    elif want[0] == "read":
        right_action = have[0] in ("change", "delete")
    else:
        right_action = False
    return right_action and have[1] == want[1] and have[2] in ("*", want[2])


def words(p):
    return p[0] + " " + ".".join(str(x) for x in p[1:])


def permission_file():
    lines = ["permissions " + "|".join(words(p) for p in PERMISSIONS)]
    lines.append("needs " + "|".join(words(n) for n in NEEDS))
    cases = 0

    def answer(first, second):
        nonlocal cases
        cases += len(NEEDS)
        got = "".join("1" if any(allows(p, n) for p in first + second) else "0" for n in NEEDS)
        lines.append("allow " + "+".join(map(words, first)) + ";" + "+".join(map(words, second)) + ";" + got)

    pairs = list(itertools.combinations(PERMISSIONS, 2))
    answer([], [])
    for p in PERMISSIONS:
        answer([p], [])
    for p, q in pairs:
        answer([p, q], [])
        answer([p], [q])

    # After taking one permission away: which of the others still allow it?
    revokes = 0
    for held in [[p] for p in PERMISSIONS] + [list(pair) for pair in pairs]:
        fields = []
        for gone in PERMISSIONS:
            left = [p for p in held if p != gone]
            fields.append("+".join(words(p) for p in left if allows(p, gone)))
            revokes += 1
        lines.append("revoke " + "+".join(map(words, held)) + ";" + "|".join(fields))
    return blood_file(
        "Every permission, alone and in pairs, against every need. Then what still allows each one after it's taken away.",
        "PERMISSION_ANSWERS", lines, {"PERMISSION_CASES": cases, "REVOKE_CASES": revokes})


# --- Users and managers -------------------------------------------------------------------------


class Refused(Exception):
    pass


class Person:
    def __init__(self, number, name, kind, maker, roles, password):
        self.number, self.name, self.kind, self.maker = number, name, kind, maker
        self.roles, self.password = set(roles), password
        self.list = set()


class Role:
    def __init__(self, name):
        self.name, self.permissions = name, set()


class World:
    """Users and roles as Python objects. A new one with an old name is a new object, so nothing carries over."""

    def __init__(self):
        self.people = []  # In the order they were made.
        self.roles = []
        self.logins = []  # Everyone ever made, removed ones included. A login is a position in here.
        self.issued = []  # Every (name, password) ever set.

    # Finding things

    def person(self, name):
        return next((p for p in self.people if p.name == name), None)

    def role(self, name):
        return next((r for r in self.roles if r.name == name), None)

    def actor(self, login):
        who = self.logins[login]
        return who if who in self.people else None

    def boss(self, login):
        who = self.actor(login)
        if who is None or who.kind == "ordinary":
            raise Refused("not_allowed")
        return who

    def admin(self, login):
        who = self.boss(login)
        if who.kind != "admin":
            raise Refused("not_allowed")
        return who

    def person_for(self, boss, name):
        who = self.person(name)
        if who is None or (boss.kind == "manager" and who.maker is not boss):
            raise Refused("unknown_user " + name)
        return who

    def role_for(self, boss, name):
        role = self.role(name)
        if role is None or (boss.kind == "manager" and role not in boss.list):
            raise Refused("unknown_role " + name)
        return role

    # Changes

    def check_new_name(self, name, taken):
        if name == "":
            raise Refused("name_empty")
        if len(name.encode()) > 128:
            raise Refused("name_too_long")
        if taken:
            raise Refused("name_taken " + name)

    def check_password(self, password):
        if len(password) < 20:
            raise Refused("password_too_short")

    def add(self, name, kind, maker, roles, password):
        who = Person(len(self.logins), name, kind, maker, roles, password)
        self.people.append(who)
        self.logins.append(who)
        self.issued.append((name, password))

    def setup(self, name, password):
        self.check_new_name(name, self.person(name))
        self.check_password(password)
        self.add(name, "admin", None, [], password)
        return "ok"

    def create(self, login, name, kind, roles, password):
        boss = self.boss(login)
        if boss.kind == "manager" and kind != "ordinary":
            raise Refused("not_allowed")
        self.check_new_name(name, self.person(name))
        found = [self.role_for(boss, r) for r in roles]
        self.check_password(password)
        self.add(name, kind, boss if boss.kind == "manager" else None, found, password)
        return "ok"

    def remove(self, login, name):
        who = self.person_for(self.boss(login), name)
        if who.kind == "admin" and sum(p.kind == "admin" for p in self.people) == 1:
            raise Refused("last_admin")
        gone = [p for p in self.people if p is who or p.maker is who]
        self.people = [p for p in self.people if p not in gone]
        return "ok " + ",".join(p.name for p in gone)

    def password(self, login, name, password):
        who = self.person_for(self.boss(login), name)
        self.check_password(password)
        who.password = password
        self.issued.append((name, password))
        return "ok"

    def give(self, login, name, role):
        boss = self.boss(login)
        who, what = self.person_for(boss, name), self.role_for(boss, role)
        if who.maker is not None and what not in who.maker.list:
            raise Refused(f"maker_cannot_hand_out {name} {role} {who.maker.name}")
        who.roles.add(what)
        return "ok"

    def take(self, login, name, role):
        boss = self.boss(login)
        who, what = self.person_for(boss, name), self.role_for(boss, role)
        who.roles.discard(what)
        return "ok"

    def manager_and_role(self, login, name, role):
        boss = self.admin(login)
        who = self.person_for(boss, name)
        if who.kind != "manager":
            raise Refused("not_a_manager " + name)
        return who, self.role_for(boss, role)

    def hand(self, login, name, role):
        who, what = self.manager_and_role(login, name, role)
        who.list.add(what)
        return "ok"

    def unhand(self, login, name, role):
        who, what = self.manager_and_role(login, name, role)
        who.list.discard(what)
        lost = [p for p in self.people if p.maker is who and what in p.roles]
        for p in lost:
            p.roles.discard(what)
        return "ok " + ",".join(p.name for p in lost)

    def newrole(self, login, name):
        self.admin(login)
        self.check_new_name(name, self.role(name))
        self.roles.append(Role(name))
        return "ok"

    def delrole(self, login, name):
        role = self.role_for(self.admin(login), name)
        self.roles.remove(role)
        for p in self.people:
            p.roles.discard(role)
            p.list.discard(role)
        return "ok"

    def grant(self, login, name, permission):
        self.role_for(self.admin(login), name).permissions.add(permission)
        return "ok"

    def revoke(self, login, name, permission):
        role = self.role_for(self.admin(login), name)
        role.permissions.discard(permission)
        return "ok " + ",".join(sorted(words(p) for p in role.permissions if allows(p, permission)))

    # Questions

    def login(self, name, password):
        who = self.person(name)
        if who is None or who.password != password:
            raise Refused("bad_login")
        return f"ok {who.number}"

    def can(self, who, need):
        return who.kind == "admin" or any(allows(p, need) for r in who.roles for p in r.permissions)

    def check(self, login, needs):
        who = self.actor(login)
        if who is None:
            raise Refused("not_allowed")
        for n in needs:
            if not self.can(who, n):
                raise Refused("missing_permission " + words(n))
        return "ok"

    def in_order(self, roles):
        return ",".join(r.name for r in self.roles if r in roles)

    def users(self, login):
        boss = self.boss(login)
        shown = [p for p in self.people if boss.kind == "admin" or p.maker is boss]
        return "ok " + " ".join(
            f"[{p.name} {p.kind} {p.maker.name if p.maker else '-'} {self.in_order(p.roles)} / {self.in_order(p.list)}]"
            for p in shown)

    def rolelist(self, login):
        boss = self.boss(login)
        if boss.kind == "admin":
            return "ok " + " ".join(f"[{r.name} {','.join(sorted(map(words, r.permissions)))}]" for r in self.roles)
        return "ok " + " ".join(f"[{r.name} ?]" for r in self.roles if r in boss.list)

    def state(self):
        """Everything anyone can see: both lists for every login ever made, which passwords work, and who may do what."""
        out = []
        for login in range(len(self.logins)):
            out.append(f"users {login} " + reply(self.users, login))
            out.append(f"roles {login} " + reply(self.rolelist, login))
            who = self.actor(login)
            can = "gone" if who is None else "".join("1" if self.can(who, n) else "0" for n in NEEDS)
            out.append(f"can {login} {can}")
        for name, password in self.issued:
            out.append(f"login {name} " + reply(self.login, name, password))
        return "\n".join(out) + "\n"


def reply(call, *args):
    try:
        return call(*args)
    except Refused as r:
        return str(r)


USER_NAMES = ["ada", "bo", "cam", "dee", "eli", "fay", "zoë"]
ROLE_NAMES = ["reader", "writer", "backup", "owner"]


def one_history(seed, steps):
    """Yields (request, reply, world) for one random history. It leans towards managers trying their luck."""
    rng = random.Random(seed)
    w = World()
    count = 0

    def new_password():
        nonlocal count
        count += 1
        if rng.random() < 0.05:
            return "x" * rng.choice([0, 1, 19]) if rng.random() < 0.5 else "é" * 19
        return f"a-password-numbered-{count:04d}" if rng.random() < 0.9 else "é" * 16 + f"{count:04d}"

    def some_login():
        here = [p.number for p in w.people]
        managers = [p.number for p in w.people if p.kind == "manager"]
        admins = [p.number for p in w.people if p.kind == "admin"]
        x = rng.random()
        if x < 0.45 and admins:
            return rng.choice(admins)
        if x < 0.85 and managers:
            return rng.choice(managers)
        gone = [n for n in range(len(w.logins)) if n not in here]
        return rng.choice(gone if gone and x > 0.90 else here)

    # Half the time the request makes sense for whoever sends it. The rest are shots in the dark.
    def user(login, wanted=lambda p: True):
        who = w.actor(login)
        mine = [p.name for p in w.people if wanted(p) and (who is None or who.kind != "manager" or p.maker is who)]
        return rng.choice(mine) if mine and rng.random() < 0.6 else rng.choice(USER_NAMES)

    def role(login):
        who = w.actor(login)
        known = [r.name for r in w.roles if who is None or who.kind != "manager" or r in who.list]
        return rng.choice(known) if known and rng.random() < 0.6 else rng.choice(ROLE_NAMES)

    def new_name(names):
        return rng.choice(names) if rng.random() < 0.94 else rng.choice(["", "n" * 128, "n" * 129, "é" * 65])

    opening = [("setup", "ada", "a-password-for-the-first-admin")]
    if rng.random() < 0.8:  # A manager with something to hand out, so the rest has something to work on.
        opening += [("newrole", 0, "reader"), ("newrole", 0, "writer"), ("create", 0, "fay", "manager", [], new_password()),
                    ("hand", 0, "fay", "reader"), ("hand", 0, "fay", "writer")]
    for request in opening:
        yield request, reply(getattr(w, request[0]), *request[1:]), w
    for _ in range(steps - len(opening)):
        what = "setup" if not w.logins else rng.choices(
            ["create", "remove", "password", "give", "take", "hand", "unhand", "newrole", "delrole", "grant", "revoke",
             "login", "check", "setup"],
            [24, 5, 5, 16, 4, 16, 7, 9, 1, 8, 6, 3, 7, 1])[0]
        if what == "setup":
            args = (new_name(USER_NAMES), new_password())
        else:
            by = some_login()
            if what == "create":
                kind = rng.choices(["admin", "manager", "ordinary"], [1, 5, 14])[0]
                roles = [role(by) for _ in range(rng.choice([0, 0, 1, 1, 2]))]
                free = [n for n in USER_NAMES if w.person(n) is None]
                name = rng.choice(free) if free and rng.random() < 0.6 else new_name(USER_NAMES)
                args = (by, name, kind, roles, new_password())
            elif what == "remove":
                makers = [p.maker.name for p in w.people if p.maker]
                args = (by, rng.choice(makers) if makers and rng.random() < 0.3 else user(by))
            elif what == "password":
                args = (by, user(by), new_password())
            elif what in ("give", "take"):
                args = (by, user(by, lambda p: p.maker or rng.random() < 0.3), role(by))
            elif what in ("hand", "unhand"):
                holders = [p.maker.name for p in w.people if p.maker and p.roles]
                name = user(by, lambda p: p.kind == "manager")
                if what == "unhand" and holders and rng.random() < 0.7:
                    name = rng.choice(holders)
                who = w.person(name)
                handed = [r.name for p in w.people if who and p.maker is who for r in w.roles if r in p.roles]
                args = (by, name, rng.choice(handed) if what == "unhand" and handed else role(by))
            elif what == "newrole":
                args = (by, new_name(ROLE_NAMES))
            elif what == "delrole":
                args = (by, role(by))
            elif what in ("grant", "revoke"):
                args = (by, role(by), rng.choice(PERMISSIONS))
            elif what == "login":
                args = rng.choice(w.issued) if rng.random() < 0.7 else (rng.choice(USER_NAMES), new_password())
            else:
                args = (by, [rng.choice(NEEDS) for _ in range(rng.choice([0, 1, 1, 2, 3]))])
        yield (what,) + args, reply(getattr(w, what), *args), w


def shown(value):
    if isinstance(value, list):
        return "+".join(words(v) if isinstance(v, tuple) else v for v in value)
    return words(value) if isinstance(value, tuple) else str(value)


HISTORIES, STEPS = 40, 110
WANTED = [
    "unhand ok, and users lost the role", "remove ok, and users went with their manager", "remove last_admin",
    "give maker_cannot_hand_out", "give unknown_user", "give unknown_role", "give ok", "create not_allowed",
    "create unknown_role", "create password_too_short", "create name_taken", "create name_too_long",
    "password unknown_user", "check not_allowed", "check missing_permission", "login bad_login", "login ok",
    "hand not_a_manager", "delrole ok", "revoke ok", "take ok",
]


def history_file():
    lines = []
    seen = {}
    for h in range(HISTORIES):
        lines.append("start")
        for request, answer, world in one_history(1000 + h, STEPS):
            digest = hashlib.sha256(world.state().encode()).hexdigest()[:8]
            lines.append("|".join(map(shown, request)) + "=" + answer + "=" + digest)
            key = request[0] + " " + answer.split(" ")[0]
            if key == "unhand ok" and answer != "ok ":
                key += ", and users lost the role"
            if key == "remove ok" and "," in answer:
                key += ", and users went with their manager"
            seen[key] = seen.get(key, 0) + 1
    print(f"{HISTORIES * STEPS} requests. How often each reply came up:", file=sys.stderr)
    for key in sorted(seen):
        print(f"  {key}: {seen[key]}", file=sys.stderr)
    rare = [k for k in WANTED if seen.get(k, 0) < 5]
    assert not rare, f"came up fewer than 5 times: {rare}"
    return blood_file(
        "Random requests, each with the reply it should get and a digest of everything visible afterwards.",
        "HISTORY", lines, {"HISTORY_REQUESTS": HISTORIES * STEPS})


def hash_file():
    """SHA-256 either side of its 55, 56 and 64 byte edges, and with longer characters."""
    texts = ["a" * n for n in (20, 32, 55, 56, 63, 64, 65, 119, 120, 1000)]
    texts += ["é" * 20, "correct horse battery staple", "🔑" * 21]
    lines = [t + " = " + hashlib.sha256(t.encode()).hexdigest() for t in texts]
    return blood_file("Passwords and their SHA-256.", "PASSWORD_HASHES", lines, {"PASSWORD_HASH_CASES": len(lines)})


# --- Writing the Blood files --------------------------------------------------------------------


def blood_file(about, name, lines, counts):
    body = "\n".join(lines)
    assert '"#' not in body
    out = [f"/// {about}", "/// Written by checks/expected.py. Don't edit it by hand.", "namespace hemolith.access", ""]
    out += [f"priv const {k}: u64 = {v}" for k, v in counts.items()]
    out += ["", f'priv const {name}: str = r#"{body}"#', ""]
    return "\n".join(out)


def main():
    args = sys.argv[1:]
    if args[:1] == ["--history"]:
        for i, (request, answer, world) in enumerate(one_history(1000 + int(args[1]), STEPS)):
            if i == int(args[3]):
                print("request:", "|".join(map(shown, request)))
                print("reply:  ", answer)
                print(world.state(), end="")
        return
    files = {"permission_answers_tests.blood": permission_file(), "history_tests.blood": history_file(),
             "password_hashes_tests.blood": hash_file()}
    stale = [n for n, text in files.items() if not (HERE / n).exists() or (HERE / n).read_text() != text]
    if args == ["--check"]:
        sys.exit("out of date: " + ", ".join(stale) if stale else 0)
    for n in stale:
        (HERE / n).write_text(files[n])
        print("wrote", n)


if __name__ == "__main__":
    main()
