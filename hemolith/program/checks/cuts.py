#!/usr/bin/env python3
"""Cuts the power at every step of setting up a server, and of making and removing a database, then checks what's left.

    python3 hemolith/program/checks/cuts.py [--program HEMOLITH] [--only WORDS] [--every N] [--at-once N] [--seed N]

plug.c kills the real program just before its Nth change to the disk, for every N. That's tried as it is, and then as a power cut:
plug.py takes away all of what wasn't flushed, and in another copy some mix of it. After each of those the server has to start, with
nothing half there:

  setting up   the password that was shown works. If none was shown, setting up again works, or it does with another name.
  making       the new database is there and works, or it isn't there at all. If the command said it was made, it's there.
  removing     the same, the other way round, and with every row if it's still there.
  loading      the same for a database that's made from an export: every row, or no database.
  exporting    a folder with the export's name has every row, or it isn't there. The database is as it was.
  new users    users and roles from an export are all there, or there are none and loading them again works.
  serving      the same for databases that are made and removed over HTTP, one after another, until the power goes.

Nothing else may change, and no files may be left over from a database that isn't on the list. Someone has also put a folder there by
hand, with the number that the next database would get. It has to stay as it is, and it's the only one the server may call unknown.
"""

import argparse
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import plug
from real import ANY_DISK, Real, Refused, build

ROWS = 30


def numbers_in(name):
    """The rows of each database are its own, so that nobody can take one for another."""
    first = zlib.crc32(name.encode()) % 1_000_000
    return [first + n for n in range(ROWS)]


BY_HAND = "put here by hand.txt"
HOW = {"none": "and nothing was lost", "all": "without anything that wasn't flushed", "some": "without some of what wasn't flushed"}


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def copy(a, b):
    subprocess.run(["cp", "-a", "--reflink=auto", a, b], check=True)


def fill(client, name, made=lambda: None):
    """`made` is called as soon as the table is sure to be there."""
    client.ask("create table T (n int unique)", database=name)
    made()
    client.ask(";".join(f"insert into T set n = {n}" for n in numbers_in(name)), database=name)


def whole(client, name, like=None):
    """Whether it has its own rows, or the ones of the database that it was made from."""
    return client.ask("select n from T order by n", database=name)["rows"] == [[n] for n in numbers_in(like or name)]


def template(program, folder, names):
    """A server's folder with these databases in it, and everyone's passwords."""
    with Real(program, names) as server:
        server.start()
        c = server.client()
        for name in names:
            fill(c, name)
        c.manage("create_role", role="reader")
        c.manage("grant", role="reader", permissions=[{"allow": "read", "database": "old", "table": "T"}])
        need(server.stop() == 0, "the template didn't stop")
        copy(server.data, folder)
        put_there = folder / "databases" / str(max(numbers(folder)) + 1)
        put_there.mkdir()
        (put_there / BY_HAND).write_text("mine")
        return server.passwords


def run_until(program, library, case, words, stop):
    """Runs one command and stops it at this step. Gives back what it printed, and whether it got to its end."""
    env = {**os.environ, "LD_PRELOAD": str(library), "PLUG_ROOT": str(case), "PLUG_JOURNAL": str(case / "journal"), "PLUG_STOP": str(stop)}
    ran = subprocess.run([program, *words], env=env, capture_output=True, text=True, timeout=120)
    need(ran.returncode in (0, -9), f"it ended with {ran.returncode}: {ran.stderr[-400:]}")
    return ran.stdout, ran.returncode == 0


def numbers(data):
    """The folders of databases, without the one that was put there by hand."""
    folder = data / "databases"
    return sorted(int(p.name) for p in folder.iterdir() if not (p / BY_HAND).exists()) if folder.exists() else []


def by_hand(data):
    return {p.parent.name: ([f.name for f in p.parent.iterdir()], p.read_text()) for p in (data / "databases").glob(f"*/{BY_HAND}")}


def after(program, case, passwords, expected, put_there=(), login="ann"):
    """Starts a server on what's left. `expected` gets a client and the names there are, and says what's wrong with them."""
    used, others = numbers(case / "data"), by_hand(case / "data")
    need(list(others.values()) == list(put_there), f"what someone put there by hand is {others}")
    with Real(program, there=(case, passwords)) as server:
        server.start()
        c = server.client(login)
        names = sorted(c.manage("list_databases")["databases"])
        expected(c, names)
        until = time.monotonic() + 20
        while len(numbers(server.data)) != len(names) and time.monotonic() < until:
            time.sleep(0.02)
        need(len(numbers(server.data)) == len(names), f"there are files for {numbers(server.data)}, and the databases are {names}")
        before = set(numbers(server.data))
        c.manage("create_database", database="after")
        (number,) = set(numbers(server.data)) - before
        need(number > max(used, default=0), f"the next database got number {number}, and there were {used}")
        fill(c, "after")
        need(whole(c, "after"), "a new database doesn't work")
        said = server.odd_lines()
        need([line for line in said if f"server's list: {', '.join(others)}. " not in line] == [] and len(said) == len(others), f"the server said {said}")
        need(by_hand(server.data) == others, f"what someone put there by hand was {others}, and now it's {by_hand(server.data)}")
        need(server.stop() == 0, "the server didn't stop")


def setting_up(program, case, first, finished):
    shown = first.strip()
    if not shown:
        need(not finished, "it finished and showed no password")
        again = subprocess.run([program, "setup", case / "data", "ann", ANY_DISK], capture_output=True, text=True, timeout=120)
        if again.returncode:
            # The admin was saved, and nobody saw their password. The way back is the one it says: another name.
            need("already a user or role called 'ann'. Pick another name" in again.stderr, f"setting up again said: {again.stderr}")
            again = subprocess.run([program, "setup", case / "data", "bea", ANY_DISK], capture_output=True, text=True, timeout=120)
            need(again.returncode == 0, f"setting up with another name said: {again.stderr}")
            after(program, case, {"bea": again.stdout.strip()}, lambda c, names: need(names == [], f"there are databases: {names}"), login="bea")
            return "another name works"
        shown = again.stdout.strip()
    after(program, case, {"ann": shown}, lambda c, names: need(names == [], f"there are databases: {names}"))
    return "the password works"


def works(client, name, state):
    """Whether a database is as it should be: `full` has every row, `like old` has every row of `old`, `new` never had a table, `filling` can have one or not, and `made` has
    its table. The rows are all there or none of them are."""
    if state in ("full", "like old"):
        need(whole(client, name, "old" if state == "like old" else None), f"{name} lost rows, or has other ones")
        return
    try:
        (n,), = client.ask("select count(*) as n from T", database=name)["rows"]
    except Refused as e:
        need(e.code == "unknown_table" and state != "made", f"{name}, which is {state}: {e}")
        n = 0
    else:
        need(state != "new", f"{name} is new, and it has a table")
    need(n == 0 or whole(client, name), f"{name} has {n} of the {ROWS} rows that were added together, or other ones")
    client.ask("create table U (n int unique); insert into U set n = 7", database=name)
    need(client.ask("select n from U", database=name)["rows"] == [[7]], f"{name} doesn't work")


def with_databases(program, case, passwords, sure, maybe):
    """The databases in `sure` have to be there, and the ones in `maybe` can be. Both say what state each has to be in."""
    found = []

    def expected(c, names):
        need(set(sure) <= set(names) <= set(sure) | set(maybe), f"the databases are {names}. {sorted(sure)} have to be there, and {sorted(maybe)} can be.")
        for name in names:
            works(c, name, {**sure, **maybe}[name])
        found.append("still there" if set(names) & set(maybe) else "not there")

    after(program, case, passwords, expected, [([BY_HAND], "mine")])
    return found[0]


def exported(program, case, finished):
    """Whether there's an export. If there is, it has to be whole."""
    out = case / "out"
    if not out.exists():
        need(not finished, "it finished, and there's no export")
        return "no export"
    ran = subprocess.run([program, "full-check", out], capture_output=True, text=True, timeout=120)
    need(ran.returncode == 0 and f"{ROWS} rows" in ran.stderr, f"the export isn't whole: {ran.stderr}")
    return "whole export"


def with_users(program, case, passwords, finished):
    """Everyone is there, or nobody is. Then they can be loaded again."""
    ran = subprocess.run([program, "load-users", case / "data", case / "users", ANY_DISK], capture_output=True, text=True, timeout=120)
    need(ran.returncode == 0 and not finished or "already" in ran.stderr, f"loading them again said: {ran.stderr}")
    with Real(program, there=(case, passwords)) as server:
        server.start()
        found = server.client().manage("list_users")["users"], server.client().manage("list_roles")["roles"]
        need([len(x) for x in found] == [1, 1], f"there are {found}")
        need(server.stop() == 0, "the server didn't stop")
    return "nobody was there" if ran.returncode == 0 else "everyone was there"


def serve_until(program, library, case, passwords, stop, rng):
    """Makes and removes databases over HTTP until the server is stopped at this step. Gives back what's certain and what isn't."""
    with_plug = Real(program, there=(case, passwords))
    with_plug.plug, with_plug.env = library, {"PLUG_STOP": str(stop)}
    sure, maybe = {"old": "full", "gone": "full"}, {}
    try:
        with_plug.start()
        c = with_plug.client()
        for i in range(1000):
            others = sorted(set(sure) - {"old"})
            if others and rng.random() < 0.5:
                name = rng.choice(others)
                maybe = {name: sure.pop(name)}
                c.manage("remove_database", database=name)
                maybe = {}
            else:
                name = f"new {i}"
                maybe = {name: "new"}
                c.manage("create_database", database=name)
                maybe, sure[name] = {}, "filling"
                fill(c, name, lambda: sure.update({name: "made"}))
                sure[name] = "full"
    except Refused as e:
        raise Bad(f"{e}") from None
    except (OSError, SystemExit):
        pass
    need(with_plug.process.wait(60) == -9, f"it ended with {with_plug.process.returncode}: {with_plug.log()[-300:]}")
    return sure, maybe


def one(program, library, base, kind, given, stop, seed):
    """Every check for one step. Gives back what was left each time, or raises Bad."""
    rng = random.Random(seed * 1_000_003 + stop)
    case = Path(tempfile.mkdtemp(prefix=f"{kind}-{stop}-", dir=base))
    try:
        data, passwords = case / "data", {}
        if kind == "new users":
            shutil.copy(base / "users", case)
        if given:
            copy(given[0], data)
            passwords = given[1]
        sure, maybe, first, finished = {}, {}, "", False
        if kind == "serving":
            sure, maybe = serve_until(program, library, case, passwords, stop, rng)
        else:
            words = {"setting up": ("setup", data, "ann", ANY_DISK), "making": ("create-database", data, "new", ANY_DISK), "removing": ("remove-database", data, "gone"),
                     "loading": ("load", data, "new", base / "export", ANY_DISK), "exporting": ("export", data, "old", case / "out"), "new users": ("load-users", data, case / "users", ANY_DISK)}[kind]
            first, finished = run_until(program, library, case, words, stop)
            sure = {"old": "full"} if given else {}
            if kind == "making" and finished:
                sure["new"] = "new"
            if kind == "loading" and finished:
                sure["new"] = "like old"
            maybe = {} if finished else {"making": {"new": "new"}, "loading": {"new": "like old"}, "removing": {"gone": "full"}}.get(kind, {})
        if data.exists():
            data.rename(case / "killed")
        left = []
        if (case / "out").exists() or (case / "out.partial").exists():
            (case / "outs").mkdir()
            for name in ("out", "out.partial"):
                if (case / name).exists():
                    (case / name).rename(case / "outs" / name)
        for how in HOW:
            if (case / "killed").exists():
                copy(case / "killed", data)
            for name in ("out", "out.partial"):
                shutil.rmtree(case / name, ignore_errors=True)
                if (case / "outs" / name).exists():
                    copy(case / "outs" / name, case / name)
            plug.pull(case / "journal", rng, how)
            try:
                if kind == "new users":
                    left.append(with_users(program, case, passwords, finished))
                    continue
                if kind == "exporting":
                    left.append(exported(program, case, finished))
                now = setting_up(program, case, first, finished) if kind == "setting up" else with_databases(program, case, passwords, sure, maybe)
                if kind != "exporting":
                    left.append(now)
            except Bad as e:
                raise Bad(f"{kind}, stopped at step {stop}, {HOW[how]}: {e}") from None
            except (Exception, SystemExit):
                raise Bad(f"{kind}, stopped at step {stop}, {HOW[how]}: {traceback.format_exc()[-900:]}") from None
            finally:
                shutil.rmtree(data, ignore_errors=True)
        return finished, left
    finally:
        shutil.rmtree(case, ignore_errors=True)


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--only", default="")
    options.add_argument("--every", type=int, default=1, help="only every Nth step, for a quicker look")
    options.add_argument("--at-once", type=int, default=4)
    options.add_argument("--seed", type=int, default=1)
    given = options.parse_args()
    if not any(given.only in kind for kind in ("setting up", "making", "removing", "loading", "exporting", "new users", "serving")):
        sys.exit(f"nothing here is called {given.only}")
    program = Path(given.program or build()).resolve()
    problems = 0
    with tempfile.TemporaryDirectory(prefix="hemolith-cuts-", dir=os.environ.get("CHECK_FOLDER")) as base, ThreadPoolExecutor(given.at_once) as pool:
        base = Path(base).resolve()
        library = plug.build(base)
        passwords = template(program, base / "old", ["old"])
        both = template(program, base / "both", ["old", "gone"])
        # A server without users, and what goes in it.
        for words in (("export", base / "old", "old", base / "export"), ("export-users", base / "old", base / "users"), ("load", base / "empty", "old", base / "export", ANY_DISK)):
            subprocess.run([program, *words], check=True, capture_output=True)
        for kind, start in (("setting up", None), ("making", (base / "old", passwords)), ("removing", (base / "both", both)), ("loading", (base / "old", passwords)),
                            ("exporting", (base / "old", passwords)), ("new users", (base / "empty", passwords)), ("serving", (base / "both", both))):
            if given.only not in kind:
                continue
            started, tried, counts, last = time.monotonic(), 0, {}, False
            # It goes on until a run gets to its end. A server doesn't have one.
            first = 1 + given.seed % given.every
            while not last and tried * given.every < 400 and problems < 10:
                stops = range(first, first + given.every * given.at_once * 2, given.every)
                first = stops[-1] + given.every
                for job in [pool.submit(one, program, library, base, kind, start, stop, given.seed) for stop in stops]:
                    tried += 1
                    try:
                        finished, left = job.result()
                        last = last or finished
                        for what in left:
                            counts[what] = counts.get(what, 0) + 1
                    except Bad as e:
                        problems += 1
                        print("PROBLEM ", str(e)[:1200], flush=True)
            print(f"{kind}: {tried} steps in {time.monotonic() - started:.0f} s. Afterwards: {counts}", flush=True)
            if kind != "serving" and not last and given.every == 1:
                problems += 1
                print(f"PROBLEM  {kind} never got to its end", flush=True)
    if problems:
        sys.exit(f"{problems} problems")
    print("Every step left all of it or none of it.")


if __name__ == "__main__":
    main()
