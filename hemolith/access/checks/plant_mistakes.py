#!/usr/bin/env python3
"""Plants one mistake at a time in hemolith.access and checks that a test notices.

Each mistake goes into its own copy of the workspace, so nothing here changes your files. It fails if:

  - the tests don't pass before anything is planted
  - a mistake's code isn't there any more, or is there more than once
  - the broken code doesn't compile
  - no test notices, or one only ran out of time

The quick tests go first. The slow models only run for a mistake the quick ones miss, unless you ask for
--everything, which lists every test that notices each mistake and takes a few minutes.

Usage: plant_mistakes.py [--only WORDS] [--at-once N] [--everything]
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
PACKAGE = Path("hemolith/access")
ACCESS, SAVED = "access.blood", "saved.blood"

# What goes wrong, the file, the code as it is, and the broken version.
MISTAKES = [
    # Handing out roles
    ("a manager hands out a role off its list", ACCESS,
     "    if id == NO_ID || !s.can_hand_out(boss, id) {", "    if id == NO_ID {"),
    ("a manager gives a role it has, but can't hand out", ACCESS,
     ".Manager { hands_out } => has_id(hands_out, role),", ".Manager { hands_out } => has_id(hands_out, role) || has_id(u.roles, role),"),
    ("an admin gives a manager's user a role off the list", ACCESS,
     "            if !may_hand_out(maker, role_id) {", "            if false && !may_hand_out(maker, role_id) {"),
    ("taking a role off a list leaves it on the users", ACCESS,
     "if u.maker() == .Some(id) && drop_id(mut u.roles, role_id) {", "if false && u.maker() == .Some(id) && drop_id(mut u.roles, role_id) {"),
    ("taking a role off one list takes it from everyone's users", ACCESS,
     "if u.maker() == .Some(id) && drop_id(mut u.roles, role_id) {", "if drop_id(mut u.roles, role_id) {"),
    ("taking a role off a list doesn't take it off the list", ACCESS,
     "if u.id == id { u.set_hands_out(role_id, false) }", "if false && u.id == id { u.set_hands_out(role_id, false) }"),
    ("a removed role stays on users", ACCESS,
     "        let _ = drop_id(mut u.roles, id)\n", ""),
    ("a removed role stays on lists", ACCESS,
     "        u.set_hands_out(id, false)\n", ""),
    # Reaching other people's users
    ("a manager replaces the password of a user it didn't make", ACCESS,
     "    let id = s.user_for(boss, name)?.id\n    let (hash, made)", "    let id = s.user_for(.Admin, name)?.id\n    let (hash, made)"),
    ("a manager removes a user it didn't make", ACCESS,
     "    let user = s.user_for(boss, name)?\n", "    let user = s.user_for(.Admin, name)?\n"),
    ("a manager gives a role to a user it didn't make", ACCESS,
     "    let found = s.user_for(boss, user)?\n", "    let found = s.user_for(.Admin, user)?\n"),
    ("a manager takes a role from a user it didn't make", ACCESS,
     "    let id = s.user_for(boss, user)?.id\n", "    let id = s.user_for(.Admin, user)?.id\n"),
    ("a manager can touch itself", ACCESS,
     ".Manager { id } => u.maker() == .Some(id) }", ".Manager { id } => u.maker() == .Some(id) || u.id == id }"),
    ("a manager's users aren't marked as its own", ACCESS,
     "(.Ordinary, .Manager { id }) => .Ordinary { maker: .Some(id) },", "(.Ordinary, .Manager { .. }) => .Ordinary { maker: .None },"),
    # Doing what only admins can
    ("a manager makes a manager", ACCESS,
     "        (.Manager | .Admin, .Manager { .. }) => fail Error.NotAllowed,",
     "        (.Manager, .Manager { .. }) => .Manager { hands_out: [] },\n        (.Admin, .Manager { .. }) => fail Error.NotAllowed,"),
    ("a manager makes an admin", ACCESS,
     "        (.Manager | .Admin, .Manager { .. }) => fail Error.NotAllowed,",
     "        (.Admin, .Manager { .. }) => .Admin,\n        (.Manager, .Manager { .. }) => fail Error.NotAllowed,"),
    ("a manager changes what a role allows", ACCESS,
     "    s.require_admin(by)?\n    let id = s.role_for(.Admin, role)?\n    for r in mut s.roles { if r.id == id { r.add(permission) } }",
     "    let _ = s.boss(by)?\n    let id = s.role_for(.Admin, role)?\n    for r in mut s.roles { if r.id == id { r.add(permission) } }"),
    ("a manager makes a role", ACCESS,
     "    s.require_admin(by)?\n    check_name(name)?", "    let _ = s.boss(by)?\n    check_name(name)?"),
    ("a manager removes a role", ACCESS,
     "    s.require_admin(by)?\n    let id = s.role_for(.Admin, name)?", "    let _ = s.boss(by)?\n    let id = s.role_for(.Admin, name)?"),
    ("a manager changes a list", ACCESS,
     "    s.require_admin(by)?\n    let user = s.user_for(.Admin, manager)?", "    let _ = s.boss(by)?\n    let user = s.user_for(.Admin, manager)?"),
    ("an ordinary user can manage", ACCESS,
     "        .Ordinary { .. } => fail Error.NotAllowed,\n", "        .Ordinary { .. } => .Manager { id: by.user },\n"),
    # Removing people
    ("removing a manager leaves its users", ACCESS,
     "{ u.id == id || u.maker() == .Some(id) }", "{ u.id == id }"),
    ("removing a manager doesn't say who went with it", ACCESS,
     "    let gone = [u.name.clone() for u in s.users if u.goes_with(id)]\n", "    let gone = [u.name.clone() for u in s.users if u.id == id]\n"),
    ("the last admin can be removed", ACCESS,
     "s.count_admins() == 1 {", "s.count_admins() == 0 {"),
    ("no admin can be removed", ACCESS,
     "s.count_admins() == 1 {", "s.count_admins() >= 1 {"),
    ("a removed user passes a check that needs nothing", ACCESS,
     "    let .Some(user) = find_user(s, by.user) else { fail Error.NotAllowed }\n    if user.standing",
     "    if needs.len == 0 { return }\n    let .Some(user) = find_user(s, by.user) else { fail Error.NotAllowed }\n    if user.standing"),
    ("a user ID is used again", ACCESS,
     "    s.users.retain { u => !u.goes_with(id) }\n",
     "    s.users.retain { u => !u.goes_with(id) }\n    s.next_user = if s.users.is_empty() { 0 } else { s.users[s.users.len() - 1].id + 1 }\n"),
    ("a role ID is used again", ACCESS,
     "    s.roles.retain { r => r.id != id }\n",
     "    s.roles.retain { r => r.id != id }\n    s.next_role = if s.roles.is_empty() { 0 } else { s.roles[s.roles.len() - 1].id + 1 }\n    if s.users.len() > 90_000 { return }\n"),
    ("running out of IDs traps", ACCESS,
     "    let id = s.next_user\n    if id == NO_ID { fail Error.IdsRunOut }\n", "    let id = s.next_user\n"),
    # What permissions include
    ("adding includes reading", ACCESS,
     "{ READ | CHANGE | DELETE }", "{ READ | ADD | CHANGE | DELETE }"),
    ("changing doesn't include reading", ACCESS,
     "{ READ | CHANGE | DELETE }", "{ READ | DELETE }"),
    ("deleting doesn't include reading", ACCESS,
     "{ READ | CHANGE | DELETE }", "{ READ | CHANGE }"),
    ("changing the structure includes reading", ACCESS,
     "{ READ | CHANGE | DELETE }", "{ READ | CHANGE | DELETE | STRUCTURE }"),
    ("deleting includes changing", ACCESS,
     "{ READ | CHANGE | DELETE } else { bit }", "{ READ | CHANGE | DELETE } else if bit == CHANGE { CHANGE | DELETE } else { bit }"),
    ("all tables of one database reaches another", ACCESS,
     "        .Rows { action, database, tables: .All } => (.Database { database }, action.bit()),\n        .Structure { database } => (.Database { database }, STRUCTURE),\n        .Export { databases: .One",
     "        .Rows { action, tables: .All, .. } => (.Everywhere, action.bit()),\n        .Structure { database } => (.Database { database }, STRUCTURE),\n        .Export { databases: .One"),
    ("all tables misses one made later", ACCESS,
     "        .Table { database, .. } => .Some(.Database { database }),",
     "        .Table { database, table } => if table > 2 { .None } else { .Some(.Database { database }) },"),
    ("a table is the same table in every database", ACCESS,
     "        .Rows { action, database, table } => (.Table { database, table }, action.bit()),",
     "        .Rows { action, database: _, table } => (.Table { database: 1, table }, action.bit()),"),
    ("exporting one database reaches another", ACCESS,
     "        .Export { databases: .One(database) } => (.Database { database }, EXPORT),",
     "        .Export { databases: .One(_) } => (.Everywhere, EXPORT),"),
    ("a refusal names the last need, not the first", ACCESS,
     "    for need in needs {\n        if !s.allows(user.roles, need) { fail Error.MissingPermission { need } }\n    }",
     "    let bad: Option<Need> = .None\n    for need in needs { if !s.allows(user.roles, need) { bad = .Some(need) } }\n    if bad is .Some(need) { fail Error.MissingPermission { need } }"),
    ("only the first need is checked", ACCESS,
     "        if !s.allows(user.roles, need) { fail Error.MissingPermission { need } }\n    }",
     "        if !s.allows(user.roles, need) { fail Error.MissingPermission { need } }\n        break\n    }"),
    ("only a user's first role counts", ACCESS,
     "            if role.allows(place, bit) { return true }", "            return role.allows(place, bit)"),
    ("checking takes memory", ACCESS,
     "    for need in needs {\n        if !s.allows(user.roles, need)", "    for need in needs.to_vec() {\n        if !s.allows(user.roles.clone(), need)"),
    ("taking a permission away takes everything at that place", ACCESS,
     "g.allowed = g.allowed & ~bit", "g.allowed = 0"),
    ("taking a permission away doesn't mention what still allows it", ACCESS,
     "            still = r.ways_to(permission)\n", ""),
    ("taking a permission away only looks at the same place", ACCESS,
     "        let .Some(wider) = at.wider() else { break }\n        continue(wider)\n    }\n    ways", "        break\n    }\n    ways"),
    # Passwords and logging in
    ("19 characters are accepted", ACCESS,
     "< MIN_PASSWORD_CHARACTERS", "< MIN_PASSWORD_CHARACTERS - 1"),
    ("20 characters are refused", ACCESS,
     "< MIN_PASSWORD_CHARACTERS", "<= MIN_PASSWORD_CHARACTERS"),
    ("bytes are counted instead of characters", ACCESS,
     "std.text.char_count(text) <", "text.len() <"),
    ("an unknown user gets in with the stand-in hash", ACCESS,
     "if exists && matches {", "if matches {"),
    ("an unknown name gets in with the password of whoever it's sent to instead", ACCESS,
     "    std.crypto.ct_copy_if(if exists { 1 } else { 0 }, mut kept, found)\n    // Both answers are in before either is looked at.\n    let matches = std.crypto.ct_eq(hash, kept)\n    if exists && matches {",
     "    std.crypto.ct_copy_if(1, mut kept, found)\n    let matches = std.crypto.ct_eq(hash, kept)\n    if matches {"),
    ("any password gets in", ACCESS,
     "if exists && matches {", "if exists {"),
    ("only half of the hash is compared", ACCESS,
     "std.crypto.ct_eq(hash, kept)", "std.crypto.ct_eq(hash[0..16], kept[0..16])"),
    ("the old password still works", ACCESS,
     "        if u.id == id && u.hash != hash {\n", "        if u.id == id && u.hash != hash && hash[0] == 0 {\n"),
    ("made passwords favour some letters", ACCESS,
     "if b < 248 && text.len()", "if text.len()"),
    ("made passwords are short when random bytes run out", ACCESS,
     "    if text.len() == MADE_PASSWORD_LEN { text } else { fail Error.RandomFailed }", "    text"),
    ("a refused user is left behind", ACCESS,
     "    let (hash, made) = choose_password(password)?\n    s.next_user = id + 1\n",
     "    s.user_ids.insert(name.clone(), id)\n    let (hash, made) = choose_password(password)?\n    s.next_user = id + 1\n"),
    ("a refused user uses up an ID", ACCESS,
     "    let (hash, made) = choose_password(password)?\n    s.next_user = id + 1\n",
     "    s.next_user = id + 1\n    let (hash, made) = choose_password(password)?\n"),
    # What answers give away
    ("a refused password change still happens", ACCESS,
     "    let id = s.user_for(boss, name)?.id\n    let (hash, made) = choose_password(password)?\n",
     "    let id = s.user_for(boss, name)?.id\n    for u in mut s.users { if u.id == id { u.hash = STAND_IN_HASH } }\n    let (hash, made) = choose_password(password)?\n"),
    ("a manager can tell another's user from a missing one", ACCESS,
     "    if find_user(s, id) is .Some(u) { if boss.manages(u) { return u } }\n    fail",
     "    if find_user(s, id) is .Some(u) { if boss.manages(u) { return u } else { fail Error.NotAllowed } }\n    fail"),
    ("a manager can tell a role off its list from a missing one", ACCESS,
     "    if id == NO_ID || !s.can_hand_out(boss, id) { fail",
     "    if id != NO_ID && !s.can_hand_out(boss, id) { fail Error.NotAllowed }\n    if id == NO_ID { fail"),
    ("names are looked up before the right to ask", ACCESS,
     "    let boss = s.boss(by)?\n    let user = s.user_for(boss, name)?\n",
     "    let _ = s.user_for(.Admin, name)?\n    let boss = s.boss(by)?\n    let user = s.user_for(boss, name)?\n"),
    ("a manager sees every user", ACCESS,
     "[s.user_info(u) for u in s.users if boss.manages(u)]", "[s.user_info(u) for u in s.users]"),
    ("a manager sees what roles allow", ACCESS,
     "if boss is .Admin { .Some(r.permissions()) } else { .None }", ".Some(r.permissions())"),
    ("a manager sees every role", ACCESS,
     "        if !s.can_hand_out(boss, r.id) { continue }\n", ""),
    # Names
    ("an empty name is accepted", ACCESS,
     "    if name.is_empty() { fail Error.NameEmpty }\n", ""),
    ("setup accepts an empty name", ACCESS,
     "    s.check_new_user(name)?\n    s.add_user(name, .Admin, [], password)?", "    if !name.is_empty() { s.check_new_user(name)? }\n    s.add_user(name, .Admin, [], password)?"),
    ("a name can be 129 bytes", ACCESS,
     "if name.len() > MAX_NAME_BYTES {", "if name.len() > MAX_NAME_BYTES + 1 {"),
    ("two users can have one name", ACCESS,
     "    if s.user_ids.contains_str(name) { fail Error.NameTaken { name: name.clone() } }\n}", "}"),
    # Saved bytes
    ("reading accepts a role off the maker's list", SAVED,
     "        for role in roles { if !may_hand_out(m, role) { fail .RoleOffMakersList } }\n", ""),
    ("reading accepts a maker that isn't a manager", SAVED,
     "        if !(m.standing is .Manager { .. }) { fail .UnknownMaker }\n        for role in roles { if", "        for role in roles { if m.standing is .Manager { .. } && "),
    ("reading accepts trailing bytes", SAVED,
     "    if r.remaining() > 0 { fail .TrailingBytes }\n", ""),
    ("reading accepts a list out of order", SAVED,
     "if id <= before { fail .OutOfOrder }", "if id < before { fail .OutOfOrder }"),
    ("reading accepts an ID that hasn't been given out", SAVED,
     "    if id >= next { fail .IdNotGivenOut }\n", ""),
    ("reading accepts a role that isn't there", SAVED,
     "        if find_role(s, id) is .None { fail .UnknownRole }\n", ""),
    ("reading accepts a name twice", SAVED,
     "    if s.user_ids.contains_str(name) { fail .NameTwice }\n", ""),
    ("reading accepts a permission that means nothing", SAVED,
     "        if bit != 0 && permission_at(place, bit) is .None { fail .UnknownValue }\n", "        if bit > 63 { fail .UnknownValue }\n"),
    ("reading reserves memory for a length it hasn't checked", SAVED,
     "    let ids: Vec<u64> = []\n    let last: Option<u64> = .None\n    let count = next_u32(mut r)?\n",
     "    let last: Option<u64> = .None\n    let count = next_u32(mut r)?\n    let ids: Vec<u64> = Vec.with_capacity(std.num.min(count.to_u64(), 1_000_000))\n"),
    ("reading traps on a name that's cut short", SAVED,
     "    let .Some(raw) = r.take(len) else { fail .CutShort }\n", "    assert r.remaining() >= len\n    let .Some(raw) = r.take(len) else { fail .CutShort }\n"),
    ("refused bytes don't say where reading stopped", SAVED,
     "BadBytes { at: r.pos(), damage }", "BadBytes { at: 0, damage }"),
    ("refused bytes give the length instead of where reading stopped", SAVED,
     "BadBytes { at: r.pos(), damage }", "BadBytes { at: bytes.len, damage }"),
    ("saving forgets who made a user", SAVED,
     "                out.push(3)\n                out.push_u64_le(id)\n", "                let _ = id\n                out.push(2)\n"),
]


def test(folder, which=()):
    """Runs the tests in `folder` and answers with Blood's own report. Its cache stays in there too, so it goes
    when the folder does."""
    env = dict(os.environ, BLOOD_NO_VERDICT_CACHE="1", BLOOD_JOBS=os.environ.get("BLOOD_JOBS", "4"))
    command = ["blood", "--db", str(folder / "cache"), "--json", "test", "--release", str(PACKAGE), *which]
    run = subprocess.run(command, cwd=folder, env=env, capture_output=True, text=True)
    try:
        return json.loads(run.stdout)
    except ValueError:
        return {"passed": 0, "failed": 0, "refused": 1, "choices": [], "refusals": [{"why": run.stdout + run.stderr}]}


def copy_workspace(base, name):
    folder = Path(base) / name
    folder.mkdir()
    for f in ("workspace.blood", "package.lock"):
        shutil.copy(WORKSPACE / f, folder)
    # All of it, because every package that workspace.blood lists has to be there.
    shutil.copytree(WORKSPACE / "hemolith", folder / "hemolith", ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    return folder


def plant(base, number, mistake, everything):
    """Answers with what went wrong, or "", and the tests that noticed."""
    what, file, old, new = mistake
    folder = copy_workspace(base, f"mistake-{number}")
    try:
        path = folder / PACKAGE / file
        code = path.read_text()
        if code.count(old) != 1:
            return f"this code is there {code.count(old)} times", []
        path.write_text(code.replace(old, new))
        for which in [()] if everything else [("--skip-tag", "slow"), ("--tag", "slow")]:
            report = test(folder, which)
            if report["refused"]:
                whys = [r["why"] for r in report["refusals"]] + [c["refusal"] for c in report["choices"] if c["refusal"]]
                return "the broken code doesn't compile: " + whys[0][:600], []
            stops = [(c["name"].removeprefix("hemolith.access."), c["observation"]["stop"]) for c in report["choices"]]
            noticed = [name for name, stop in stops if stop == "Failed"]
            if noticed:
                return "", noticed
            # Running out of time isn't noticing: a busy machine could do that to any test.
            unsure = [f"{name} ({stop})" for name, stop in stops if stop != "Complete"]
            if unsure:
                return "a test stopped without passing or failing: " + ", ".join(unsure), []
        return "no test noticed", []
    finally:
        shutil.rmtree(folder)


def main():
    args = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    args.add_argument("--only", default="", help="plant only the mistakes with these words in their description")
    args.add_argument("--at-once", type=int, default=6, help="how many to run at the same time")
    args.add_argument("--everything", action="store_true", help="run every test for every mistake")
    args = args.parse_args()
    chosen = [m for m in MISTAKES if args.only in m[0]]
    started = time.monotonic()
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-mistakes-") as base:
        report = test(copy_workspace(base, "untouched"))
        if report["failed"] or report["refused"] or not report["passed"]:
            sys.exit("the tests have to pass before planting anything: " + json.dumps(report["refusals"])[:2000])
        print(f"{report['passed']} tests pass with nothing planted.\n")
        with ThreadPoolExecutor(args.at_once) as pool:
            results = pool.map(lambda job: plant(base, *job, args.everything), enumerate(chosen))
            for mistake, (problem, noticed) in zip(chosen, results):
                print(("PROBLEM " if problem else "noticed ") + mistake[0])
                if problem:
                    problems += 1
                    print("        " + problem)
                for name in noticed:
                    print("        by: " + name)
                sys.stdout.flush()
    print(f"\n{len(chosen) - problems} of {len(chosen)} mistakes noticed, in {time.monotonic() - started:.0f} seconds.")
    sys.exit(1 if problems or not chosen else 0)


if __name__ == "__main__":
    main()
