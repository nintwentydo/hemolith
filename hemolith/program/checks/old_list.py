#!/usr/bin/env python3
"""Puts back an older copy of the `users` folder, which has the list of databases, and makes sure that no database is lost by it.

    python3 hemolith/program/checks/old_list.py [--program HEMOLITH] [--only WORDS]

An older list doesn't have the newest databases on it, and can have one as being made or removed that has come to be since. The server
can't know better. But it may only delete what it made or removed itself, and it has to say which folders it knows nothing about. Each
of these ends by putting the right list back, and then every row has to be there.
"""

import argparse
import re
import shutil
import signal
import sys
import threading
import time
import traceback

from real import Real, Refused, build


class Bad(Exception):
    pass


def need(is_right, what):
    if not is_right:
        raise Bad(what)


def fill(client, name, n):
    client.ask(f"create table T (n int); insert into T set n = {n}", database=name)


def rows(client, name):
    try:
        return [n for n, in client.ask("select n from T", database=name)["rows"]]
    except Refused as e:
        return e.code


class Lists:
    """Copies of the `users` folder, taken at different times."""

    def __init__(self, server):
        self.server = server

    def keep(self, name):
        """While the server is held still, this is what a power cut at that moment would leave too."""
        running = self.server.process and self.server.alive()
        if running:
            self.server.process.send_signal(signal.SIGSTOP)
        try:
            shutil.copytree(self.server.data / "users", self.server.folder / f"users-{name}")
        finally:
            if running:
                self.server.process.send_signal(signal.SIGCONT)

    def put_back(self, name):
        shutil.rmtree(self.server.data / "users")
        shutil.copytree(self.server.folder / f"users-{name}", self.server.data / "users")


def folders(server):
    return sorted(p.name for p in (server.data / "databases").iterdir())


def contents(server, name):
    return {p.name: p.read_bytes() for p in (server.data / "databases" / name).iterdir() if p.is_file()}


def end(server):
    need(server.stop() == 0, f"it didn't stop: {server.log()[-500:]}")
    need("trap" not in server.log(), f"it trapped: {server.log()[-500:]}")


def unknown(server):
    """The folders that the server said it knows nothing about, when it started."""
    found = re.search(r"don't belong to any database.*?: (.*?)\. ", server.log())
    return found[1].split(", ") if found else []


def until(is_so, what, seconds=30):
    stop = time.monotonic() + seconds
    while not is_so():
        need(time.monotonic() < stop, f"this never came to be: {what}")
        time.sleep(0.01)


def settle(server, client):
    """Makes and removes one more, so that anything the server means to delete has gone."""
    before = folders(server)
    client.manage("create_database", database="one more")
    client.manage("remove_database", database="one more")
    until(lambda: set(folders(server)) <= set(before), "the files of a removed database are gone")


def newest_missing(program):
    """The list is from before the databases were made. Their numbers aren't taken again, and their files stay."""
    with Real(program, ()) as server:
        lists = Lists(server)
        lists.keep("empty")
        server.start()
        c = server.client()
        for n, name in enumerate(("shop", "people")):
            c.manage("create_database", database=name)
            fill(c, name, n)
        need(folders(server) == ["1", "2"], f"the folders are {folders(server)}")
        end(server)
        lists.keep("right")

        lists.put_back("empty")
        server.start()
        need(unknown(server) == ["1", "2"], f"it said this about 1 and 2: {server.log()}")
        c = server.client()
        need(c.manage("list_databases")["databases"] == [], "the old list was the wrong one, so this tests nothing")
        c.manage("create_database", database="other")
        fill(c, "other", 5)
        settle(server, c)
        need(rows(c, "other") == [5], "the new database doesn't work")
        c.manage("remove_database", database="other")
        until(lambda: len(folders(server)) == 2, "the new database's files are gone")
        end(server)
        # The same with commands, which is how slice 18 found it.
        made = server.command("create-database", server.data, "again")
        need("1, 2" in made.stderr, f"the command said nothing about the folders: {made.stderr}")
        server.command("remove-database", server.data, "again")
        need(folders(server) == ["1", "2"], f"the folders are {folders(server)}")

        lists.put_back("right")
        server.start()
        need(not unknown(server) and not server.odd_lines(), f"with the right list back it still said: {server.log()}")
        c = server.client()
        need((rows(c, "shop"), rows(c, "people")) == ([0], [1]), f"rows are gone: {rows(c, 'shop')} and {rows(c, 'people')}")
        end(server)


def made_by_hand(program):
    """Folders that someone put there. The next number skips them, and nothing in them changes, however many databases come and go."""
    with Real(program, ("shop",)) as server:
        for name in ("2", "3", "5", "old shop"):
            (server.data / "databases" / name).mkdir()
        for name in ("2", "3", "old shop"):
            (server.data / "databases" / name / "notes.txt").write_text(f"mine, in {name}")
        (server.data / "databases/2/data.new").write_text("this looks like a database that was never finished")
        (server.data / "databases/2/log0").write_text("and so does this")
        before = {name: contents(server, name) for name in ("2", "3", "5", "old shop")}
        server.start()
        need(unknown(server) == ["2", "3", "5", "old shop"], f"it said: {server.log()}")
        c = server.client()
        for i in range(3):
            c.manage("create_database", database=f"new {i}")
            fill(c, f"new {i}", i)
        need(set(folders(server)) == {"1", "2", "3", "4", "5", "6", "7", "old shop"}, f"the folders are {folders(server)}")
        c.manage("remove_database", database="new 1")
        settle(server, c)
        end(server)
        server.start()
        settle(server, server.client())
        end(server)
        for name, had in before.items():
            need(contents(server, name) == had, f"{name} had {sorted(had)}, and now it has {sorted(contents(server, name))}")


def old_stages(program):
    """The list has a database as being made or removed, and since then a real one has come to be in that folder."""
    with Real(program, (), slow=(150, "databases/")) as server:
        lists = Lists(server)
        lists.keep("empty")
        server.start()
        c = server.client(timeout=60)
        making = threading.Thread(target=lambda: server.client(timeout=60).manage("create_database", database="shop"))
        making.start()
        until(lambda: (server.data / "databases/1/data.new").exists(), "the first database is being made")
        lists.keep("being made")
        need(making.is_alive(), "it was made too fast to be caught at it, so this tests nothing")
        making.join()
        fill(c, "shop", 1)
        lists.keep("ready")
        end(server)

        server.slow = server.plug = None
        lists.put_back("being made")
        server.start()
        settle(server, server.client())
        end(server)
        need("1" in folders(server), "a database was deleted because an old list has it as being made")
        need("databases/1" in server.log(), f"it said nothing about the folder that it left: {server.log()}")
        server.start()
        need(unknown(server) == ["1"], f"it said this about 1: {server.log()}")
        end(server)

        # Now `shop` goes, while someone is still using it. So the list has it as being removed for a while.
        lists.put_back("ready")
        server.start()
        c = server.client(timeout=60)
        need(rows(c, "shop") == [1], f"the row is gone: {rows(c, 'shop')}")
        c.ask(";".join(f"insert into T set n = {n}" for n in range(4000)), database="shop")
        asking = threading.Thread(target=rows_slowly, args=(server.client(timeout=60),))
        asking.start()
        time.sleep(0.3)
        c.manage("remove_database", database="shop")
        lists.keep("being removed")
        need(asking.is_alive() and "1" in folders(server), "nobody was using it any more, so this tests nothing")
        asking.join()
        until(lambda: folders(server) == [], "its files are gone")
        end(server)

        # With the first list back, another database gets number 1. No later list means that one.
        lists.put_back("empty")
        server.start()
        c = server.client()
        c.manage("create_database", database="other")
        fill(c, "other", 2)
        need(folders(server) == ["1"], f"the folders are {folders(server)}")
        end(server)
        lists.keep("right")
        for old in ("being made", "being removed"):
            lists.put_back(old)
            server.start()
            settle(server, server.client())
            end(server)
            need("1" in folders(server), f"another database was deleted because an old list has number 1 as {old}")
        lists.put_back("ready")
        server.start()
        need(unknown(server) == ["1"], f"it said this about 1: {server.log()}")
        found = rows(server.client(), "shop")
        need(found == "database_unavailable", f"another database's rows were given out as this one's: {found}")
        refused = False
        try:
            server.client().manage("remove_database", database="shop")
        except Refused:
            refused = True
        settle(server, server.client())
        end(server)
        need("1" in folders(server), f"removing `shop`, which was {'refused' if refused else 'done'}, deleted another database")

        lists.put_back("right")
        server.start()
        need(rows(server.client(), "other") == [2], f"the row is gone: {rows(server.client(), 'other')}")
        need(not server.odd_lines(), f"with the right list back it still said: {server.odd_lines()}")
        end(server)


def rows_slowly(client):
    """Keeps a database busy for a few seconds."""
    try:
        client.ask("select count(*) as n from T as a where exists(T as b where a.n + b.n < 0)", database="shop")
    except (Refused, OSError):
        pass


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program")
    options.add_argument("--only", default="")
    given = options.parse_args()
    program, problems = given.program or build(), 0
    for check in (newest_missing, made_by_hand, old_stages):
        name = check.__name__.replace("_", " ")
        if given.only not in name:
            continue
        started = time.monotonic()
        try:
            check(program)
            print(f"{name}: fine, in {time.monotonic() - started:.0f} s", flush=True)
        except Bad as e:
            problems += 1
            print(f"PROBLEM  {name}: {e}", flush=True)
        except (Exception, SystemExit):
            problems += 1
            print(f"PROBLEM  {name} broke: {traceback.format_exc()[-900:]}", flush=True)
    if problems:
        sys.exit(f"{problems} problems")


if __name__ == "__main__":
    main()
