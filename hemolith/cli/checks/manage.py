#!/usr/bin/env python3
"""Runs the tool's commands for users, roles and databases, and checks what they did by asking the server itself.

Every run is searched for passwords, as in `checks.py`. One that Hemolith made has to be on standard output once, on a
line of its own. No other may be anywhere.

Usage: manage.py [--tool PATH] [--stand-in PATH] [--only WORDS]
"""

import csv
import io
import json
import os
import random
import re
import select
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import checks
from checks import MADE, NASTY, SURE, UNSAFE, Relay, Terminal, client, ends, hostile, in_bash, wait_until

CHECKS = []
MINE = "Marmalade-Trombone-9914"          # A new password that someone chose.
OTHER = "Zeppelin-Rhubarb-2207"
READ = {"allow": "read", "database": "shop", "table": "Order"}


def check(f):
    CHECKS.append(f)
    return f


class Own(checks.Bench):
    """A bench with a server of its own, and none of the settings that only a query needs."""

    def __init__(self, b, name="own", **settings):
        self.folder = b.folder / name
        self.folder.mkdir()
        self.held = client.Server(b.server.program, **settings)
        super().__init__(b.tool, self.held.__enter__(), self.folder)
        self.secrets |= {MINE, OTHER}
        self.new, self.newer = self.write("new", MINE + "\n"), self.write("newer", OTHER + "\n")
        self.root = self.server.client()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.held.__exit__()

    def env(self, port=None, **more):
        return {k: v for k, v in super().env(port, **more).items() if k != "HEMOLITH_DATABASE"}

    def users(self):
        return {u["name"]: u for u in self.root.manage("list_users")["users"]}

    def roles(self):
        return {r["name"]: r["permissions"] for r in self.root.manage("list_roles")["roles"]}

    def databases(self):
        return self.root.manage("list_databases")["databases"]

    def everything(self):
        return self.users(), self.roles(), self.databases()

    def logs_in(self, name, password):
        """The server looks at the login before anything else, so any other refusal means that it works."""
        try:
            self.server.log_in(name, password).value("who")
        except client.Refused as e:
            return e.code != "bad_login"
        return True


def bodies(server):
    """What a made-up server was sent, without the login."""
    return [json.loads(s[4]) for s in server.seen]


@check
def every_command_does_what_it_says(b):
    with Own(b) as m:
        def does(*args, words, out=""):
            code, got, said = m.run(*args)
            assert (code, got, said) == (0, out, f"hemolith-cli: {words}\n"), f"{args} gave {(code, got, said)}"

        does("role", "add", "orders", words="Made the role 'orders'. It allows nothing yet.")
        does("role", "grant", "orders", "--allow", "read", "--allow", "add", "--in", "shop", "--table", "Order", words="The role 'orders' allows that now.")
        assert sorted(p["allow"] for p in m.roles()["orders"]) == ["add", "read"]
        does("user", "add", "keeper", "--kind", "manager", "--role", "orders", "--new-password-file", m.new, words="Made the manager 'keeper'.")
        does("user", "add", "boss", "--kind", "admin", "--new-password-file", m.new, words="Made the admin 'boss'.")
        does("user", "add", "app", "--new-password-file", m.new, words="Made the user 'app'.")
        assert [(u["kind"], u["roles"]) for u in m.users().values()] == [("admin", []), ("manager", ["orders"]), ("admin", []), ("ordinary", [])]
        assert m.logs_in("app", MINE) and m.logs_in("keeper", MINE)
        does("user", "give", "app", "orders", words="'app' has the role 'orders' now.")
        assert m.users()["app"]["roles"] == ["orders"]
        does("user", "take", "app", "orders", words="'app' doesn't have the role 'orders' any more.")
        assert m.users()["app"]["roles"] == []
        does("user", "allow-handing-out", "keeper", "orders", words="'keeper' can hand out the role 'orders' now.")
        assert m.users()["keeper"]["hands_out"] == ["orders"]
        keeper = {"HEMOLITH_USER": "keeper", "HEMOLITH_PASSWORD": MINE}
        for name in ("one", "two"):
            ends(m.run("user", "add", name, "--role", "orders", "--new-password-file", m.newer, password=False, env=keeper), 0)
        # A manager sees its own users, and what it can hand out.
        code, out, said = m.run("role", "list", password=False, env=keeper)
        assert code == 0 and "This login isn't told what these roles allow." in said and "orders" in out, (out, said)
        code, out, said = m.run("user", "list", "--format", "csv", password=False, env=keeper)
        assert [r[0] for r in csv.reader(io.StringIO(out))] == ["name", "one", "two"] and said == ""
        does("user", "stop-handing-out", "keeper", "orders", words="'keeper' can't hand out the role 'orders' any more. These users had it from there, and lost it:\n  one\n  two")
        does("user", "remove", "keeper", words="Removed the user 'keeper', and everyone it made:\n  one\n  two")
        does("user", "remove", "app", words="Removed the user 'app'.")
        does("user", "remove", "boss", words="Removed the user 'boss'.")
        assert set(m.users()) == {"ann"}
        ends(m.run("role", "grant", "orders", "--allow", "read", "--in", "shop", "--all-tables"), 0)
        does("role", "revoke", "orders", "--allow", "read", "--in", "shop", "--table", "Order",
             words="Took that from the role 'orders'. But it still has these, which allow some of the same things:\n  read in every table of 'shop'")
        does("role", "revoke", "orders", "--allow", "read", "--in", "shop", "--all-tables", words="The role 'orders' doesn't allow that any more.")
        assert [p["allow"] for p in m.roles()["orders"]] == ["add"]
        does("role", "remove", "orders", words="Removed the role 'orders'.")
        does("database", "add", "farm", words="Made the database 'farm'.")
        assert m.databases() == ["shop", "vault", "farm"] and m.roles() == {}
        does("database", "remove", "farm", "--yes", words="Removed the database 'farm'.")
        assert m.databases() == ["shop", "vault"]
        # What the server refuses changes nothing, and the code says what it was.
        before = m.everything()
        for args, code in ((["user", "remove", "ann"], "last_admin"), (["user", "remove", "nobody"], "unknown_user"), (["user", "add", "ann"], "name_taken"), (["user", "add", "x", "--role", "y"], "unknown_role"), (["user", "give", "ann", "y"], "unknown_role"),
                            (["role", "grant", "y", "--allow", "read", "--in", "shop", "--all-tables"], "unknown_role"), (["database", "remove", "y", "--yes"], "unknown_database"),
                           (["database", "add", "shop"], "name_taken"), (["user", "add", ""], "name_empty"), (["user", "add", "x" * 129], "name_too_long"), (["user", "add", "x", "--new-password-file", m.write("short", "plum\n")], "password_too_short")):
            got = ends(m.run(*args), 1, "Refused. Nothing changed.", f"Code: {code}")
            assert got[1] == "" and "plum" not in got[2]
        assert m.everything() == before


@check
def a_made_password_comes_out_once(b):
    with Own(b) as m:
        for args, words in ((["user", "add", "app"], "Made the user 'app'."), (["user", "password", "app"], "Replaced the password of 'app'.")):
            code, out, said = m.run(*args)
            assert code == 0 and re.fullmatch("[A-Za-z0-9]{32}\n", out), "it isn't on a line of its own"
            assert said == f"hemolith-cli: {words} The password is on standard output, and it's never shown again.\n"
            assert m.logs_in("app", out.strip()), "it isn't the one that works"
        # A script takes it like this.
        done = in_bash(m, f"made=$(HEMOLITH_PASSWORD='{m.password}' hemolith-cli user password app --server 127.0.0.1:{m.server.port} --user ann 2>/dev/null) && echo ${{#made}}")
        assert done == (0, "32\n", ""), done
        # In a terminal it's on a line of its own too.
        t = Terminal(m, "user", "password", "app", "--password-file", m.file)
        code, shown = t.end()
        assert code == 0 and m.logs_in("app", MADE.findall(shown)[0]), shown
        # One that could act on a terminal, or isn't a whole one, is never shown.
        for bad in ("half", "x" * 30 + "\x1b[2J", "x" * 30 + "\n", "x" * 30 + "\u202e", ""):
            server = hostile.Server(hostile.reply(json.dumps({"password": bad, "complete": True}).encode()))
            got = ends(m.run("user", "add", "app", port=server.port), 4, "may or may not have happened", "hemolith-cli user password ")
            assert got[1] == "" and "xxxx" not in got[2] and "half" not in got[2], got


@check
def a_password_that_cannot_be_written_out_is_not_lost_without_a_word(b):
    with Own(b) as m:
        out, closed = os.pipe()
        os.close(out)
        with open("/dev/full", "wb") as full:
            for i, lost in enumerate((full, closed)):
                name = f"app {i}"
                got = ends(m.run("user", "add", name, stdout=lost), 5, f"Made the user '{name}'. But its password couldn't be written out: ")
                assert name in m.users()
                command = re.search(r"\nNobody has that password\. To get another, run: (hemolith-cli user password .*)\n$", got[2])
                assert command and not MADE.search(got[2]), got[2]
                code, made, _ = in_bash(m, command[1])
                assert code == 0 and m.logs_in(name, made.strip()), "the command it gave doesn't help"
                got = ends(m.run("user", "password", name, stdout=lost), 5, f"Replaced the password of '{name}'. But its password couldn't be written out: ")
                assert not m.logs_in(name, made.strip()) and not MADE.search(got[2])
        # If it would go nowhere, that's known before anything is sent.
        before = m.everything()
        for closes in (">&-", "<&- >&-", ">&- 2>&-", "<&- >&- 2>&-", ">/dev/null"):
            for args in ("user add nowhere", "user password 'app 0'"):
                heard = hostile.Server(passing(m.server, lambda n: None))
                login = f'--user ann --password-file "{m.file}" --server 127.0.0.1:{heard.port}'
                done = in_bash(m, f"hemolith-cli {args} {login} {closes}")
                assert done[:2] == (2, "") and ("Nothing was sent." in done[2] or "2>" in closes) and not heard.seen, (closes, done)
                # One of your own doesn't have to come out.
                ends(in_bash(m, f'hemolith-cli {args} --new-password-file "{m.new}" {login} {closes}'), 0)
            m.root.manage("remove_user", user="nowhere")
        assert m.everything() == before and m.logs_in("app 0", MINE)
        # Who else went is only said here, so losing that counts too. The rest can be seen in the lists.
        for args, code in ((["user", "remove", "app 0"], 5), (["role", "add", "r"], 0), (["user", "password", "app 1"], 0)):
            for lost in (closed,):
                p = subprocess.run([m.tool, *args[:2], "--password-file", m.file, *args[2:]], env=m.env(), stdout=subprocess.PIPE, stderr=lost, timeout=20)
                assert p.returncode == code, f"{args} ended with {p.returncode}"
        os.close(closed)


@check
def a_chosen_password_never_shows(b):
    with Own(b) as m:
        # Typed twice, and hidden.
        def types(*args, first=MINE, second=MINE, name="app"):
            t = Terminal(m, "user", *args, "--choose-password", "--password-file", m.file)
            for words, text in ((f"New password for '{name}': ", first), ("The same again: ", second)):
                t.wait_for(words)
                wait_until(t.hides_typing)
                t.type(text + "\n")
            return t.end()

        code, shown = types("add", "app", second=MINE + "x")
        assert code == 2 and "The two weren't the same, so nothing was sent." in shown and "app" not in m.users(), shown
        code, shown = types("add", "app")
        assert code == 0 and "Made the user 'app'." in shown and m.logs_in("app", MINE), shown
        code, shown = types("password", "app", first=OTHER, second=OTHER)
        assert code == 0 and m.logs_in("app", OTHER) and not m.logs_in("app", MINE), shown
        # The login's own password is asked for first, and that's said.
        t = Terminal(m, "user", "add", "asked", "--choose-password")
        for words, text in (("Password for ann: ", m.password), ("New password for 'asked': ", MINE), ("The same again: ", MINE)):
            t.wait_for(words)
            wait_until(t.hides_typing)
            t.type(text + "\n")
        assert t.end()[0] == 0 and m.logs_in("asked", MINE)
        # From a file, with the same care as for your own.
        got = ends(m.run("user", "add", "open", "--new-password-file", m.write("open", MINE + "\n", 0o644)), 0, "other people on this machine can read the file in --new-password-file", "chmod 600")
        ends(m.run("user", "add", "tight", "--new-password-file", m.new), 0)
        assert m.logs_in("open", MINE) and m.logs_in("tight", MINE)
        before = m.everything()
        for path, words in ((m.write("empty", "\n"), "is empty"), (str(m.folder / "nowhere"), "can't be read"), ("/dev/zero", "too long"), (m.write("bytes", "x" * 30 + "\n"), None)):
            if words:
                ends(m.run("user", "add", "no", "--new-password-file", path), 2, "--new-password-file", words)
        ends(m.run("user", "add", "no", "--new-password-file", m.new, "--choose-password"), 2, "not both")
        ends(m.run("user", "add", "no", "--choose-password"), 2, "from a terminal")
        assert m.everything() == before
        # A server or a proxy that sends the request back in its answer.
        for how, status, text in hostile.ECHOES:
            m.secrets.add(hostile.NEW_PASSWORD)
            server = hostile.Server(hostile.echoes(status, text))
            code, out, said = m.run("user", "add", "app", "--new-password-file", m.write("echoed", hostile.NEW_PASSWORD + "\n"), port=server.port)
            assert code in (1, 4) and out == "" and not re.search("(?i)trombone|marmalade|zeppelin|enilad", said), f"{how}: {said}"


@check
def your_own_password_has_to_be_chosen(b):
    with Own(b) as m:
        server = hostile.Server(hostile.reply(hostile.EMPTY))
        ends(m.run("user", "password", "ann", port=server.port), 2, "Choose your own new password", "--choose-password or --new-password-file", "the answer got lost")
        assert not server.seen, "something was sent"
        assert ends(m.run("user", "password", "ann", "--new-password-file", m.new), 0)[2] == "hemolith-cli: Replaced the password of 'ann'. Use the new one from now on.\n"
        assert m.logs_in("ann", MINE)


@check
def a_lost_change_of_your_own_password_can_be_settled(b):
    """Each reply that's lost, the steps that it gives are run word for word, and one of the two passwords always works."""
    for reached in (True, False):
        with Own(b, f"own {reached}") as m:
            relay = hostile.Server(passing(m.server, lambda n: reached if n == 0 else None))
            said = ends(m.run("user", "password", "ann", "--new-password-file", m.new, "--password-file", m.file, port=relay.port, password=False), 4, "Keep both passwords until you know which one works.")[2]
            first = re.search(r"\n1\. Try the new one\. If this works, you're done: (hemolith-cli .*)\n", said)[1]
            second = re.search(r"\n2\. If that says bad_login, make the change again with the old one: (hemolith-cli .*)\n3\. If that says bad_login too, or nobody knows how it ended, wait a second and go back to 1\.\n$", said)[1]
            code, _, told = in_bash(m, first)
            assert (code == 0) == reached and (reached or "Code: bad_login" in told), told
            if not reached:
                ends(in_bash(m, second), 0)
                ends(in_bash(m, first), 0)
            assert m.logs_in("ann", MINE)
    with Own(b) as m:
        # Typed, so the steps have to ask for it, whatever the settings say.
        t = Terminal(m, "user", "password", "ann", "--choose-password", port=hostile.Server(passing(m.server, lambda n: True)).port, env={"HEMOLITH_PASSWORD": m.password})
        for words in ("New password for 'ann': ", "The same again: "):
            t.wait_for(words)
            t.type(MINE + "\n")
        code, shown = t.end()
        first = re.search(r"you're done: (env -u HEMOLITH_PASSWORD hemolith-cli .*)\n", shown)
        assert code == 4 and first and "hemolith-cli user password --choose-password --server" in shown, shown
        shell = SimpleNamespace(tool="bash", env=lambda port, **more: {**m.env(m.server.port), "HEMOLITH_PASSWORD": m.password}, home=m.home, search=m.search)
        t = Terminal(shell, "-c", re.sub(r"--server \S+", f"--server 127.0.0.1:{m.server.port}", first[1]).replace("hemolith-cli", m.tool))
        t.wait_for("Password for ann: ")
        t.type(MINE + "\n")
        assert t.end()[0] == 0


def deliver(server, sent):
    """Sends a server a request that got lost on the way before, as if it had only been slow."""
    login = re.search(rb"Authorization: ([^\r]+)", sent[3])[1].decode()
    to = checks.http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
    to.request("POST", "/manage", sent[4], {"Authorization": login, "Content-Type": "application/json"})
    got = to.getresponse()
    body = got.read()
    to.close()
    return got.status, body


@check
def the_first_change_can_still_come_last(b):
    """A request that was given up can arrive after the next one. What the tool says to do still has to end well."""
    with Own(b, "last") as m:
        m.root.manage("create_user", user="app", password=OTHER)
        relay = hostile.Server(passing(m.server, lambda n: False if n == 0 else None))
        said = ends(m.run("user", "password", "app", "--password-file", m.file, port=relay.port, password=False), 4)[2]
        assert "The first request can still arrive after that, and then the password you were shown stops working." in said and "if it ever stops working, run the command again" in said, said
        again = lambda: ends(m.run("user", "password", "app", "--password-file", m.file, port=relay.port, password=False), 0)[1].strip()
        made = again()
        assert m.logs_in("app", made)
        assert deliver(m.server, relay.seen[0])[0] == 200 and not m.logs_in("app", made)
        assert m.logs_in("app", again())
    with Own(b, "last own") as m:
        relay = hostile.Server(passing(m.server, lambda n: False if n == 0 else None))
        said = ends(m.run("user", "password", "ann", "--new-password-file", m.new, "--password-file", m.file, port=relay.port, password=False), 4)[2]
        first, second = steps_in(said)
        assert "Code: bad_login" in ends(in_bash(m, first), 1)[2]
        assert deliver(m.server, relay.seen[0])[0] == 200
        assert "Code: bad_login" in ends(in_bash(m, second), 1)[2] and "\n3. If that says bad_login too, " in said
        ends(in_bash(m, first), 0)


def steps_in(said):
    """The two commands in the steps for your own password."""
    return re.search(r"\n1\. [^\n]*: ((?:env -u HEMOLITH_PASSWORD )?hemolith-cli .*)\n2\. [^\n]*: (hemolith-cli .*)\n3\. ", said).groups()


@check
def what_it_shows_works_for_names_with_a_dash(b):
    """Every command that it shows is run just as it is."""
    for name in ("-Sam", "-panda", "--yes", "--"):
        with Own(b, f"dash {name}") as m:
            m.root.manage("create_user", user=name, kind="admin", password=OTHER)
            m.root.manage("create_user", user=f"{name} app", password=OTHER)
            as_them = lambda *args, port, code: ends(m.run(*args, port=port, password=False, env={"HEMOLITH_USER": name}), code)
            lost = lambda: hostile.Server(passing(m.server, lambda n: False if n == 0 else None)).port
            said = as_them("user", "password", "--new-password-file", m.new, "--password-file", m.newer, "--", name, port=lost(), code=4)[2]
            first, second = steps_in(said)
            assert "Code: bad_login" in ends(in_bash(m, first), 1)[2]
            ends(in_bash(m, second), 0)
            ends(in_bash(m, first), 0)
            for args in (["user", "add", "--new-password-file", m.newer, "--", f"{name} new"], ["user", "remove", "--", f"{name} app"], ["role", "add", "--", name], ["database", "add", "--", name]):
                said = as_them(*args[:2], "--password-file", m.new, *args[2:], port=lost(), code=4)[2]
                commands = re.findall(r"run: (hemolith-cli .*)\n", said)
                assert commands, said
                ends(in_bash(m, commands[0]), 0)
                if args[1] == "add" and args[0] == "user":
                    # It never got there, so there's nobody of that name. The command was understood all the same.
                    assert "Code: unknown_user" in ends(in_bash(m, commands[1]), 1)[2]
    # Nobody can add their own name, and a made password would lock them out. So it doesn't suggest one.
    with Own(b, "own name") as m:
        relay = hostile.Server(passing(m.server, lambda n: False if n == 0 else None))
        said = ends(m.run("user", "add", "ann", "--password-file", m.file, port=relay.port, password=False), 4)[2]
        assert "run: hemolith-cli user list" in said and "hemolith-cli user password" not in said, said


@check
def nothing_goes_out_if_nobody_can_watch_for_ctrl_c(b):
    """With each number of files that it may have open, a change or a write either isn't sent, or Ctrl-C explains it."""
    found = set()
    for files in range(4, 13):
        limited = ["bash", "-c", f'ulimit -n {files}; exec "$@"', "bash", b.tool]
        for args in (["role", "add", "x"], ["user", "add", "x"], ["run", "add 1"]):
            server = hostile.Server(hostile.silent)
            p = subprocess.Popen([*limited, *args, "--password-file", b.other], env=b.env(server.port), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            wait_until(lambda: server.seen or p.poll() is not None)
            p.send_signal(signal.SIGINT)
            out, said = (x.decode() for x in p.communicate(timeout=20))
            if server.seen:
                assert (p.returncode, out) == (4, "") and "Stopped. This " in said, (files, args, p.returncode, out, said)
            else:
                codes = (3,) if "can't keep watch" in said else (2, 3)
                assert p.returncode in codes and out == "" and said.startswith("hemolith-cli: "), (files, args, p.returncode, out, said)
            found.add((args[0], "sent" if server.seen else "not watched" if "Nothing was sent. The tool can't keep watch for Ctrl-C here (" in said else "failed"))
            if "can't keep watch" in said and args[0] == "run":
                # A read needs nobody to watch over it. With the fewest files, there isn't one left for a connection.
                read = subprocess.run([*limited, "run", "select rows 1", "--password-file", b.file], env=b.env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
                assert read.returncode == 0 or read.returncode == 3 and b"Can't connect" in read.stderr and b"Too many open files" in read.stderr, (files, read)
                found.add(("read", "worked" if read.returncode == 0 else "failed"))
    assert {(what, how) for what in ("role", "user", "run") for how in ("sent", "not watched")} | {("read", "worked")} <= found, found


def passing(server, loses):
    """Passes changes on to a real server. `loses` says for each request in turn whether to lose its reply after the
    server has it (true), to lose the request itself (false), or to pass both on (nothing)."""
    turn, lock = [0], threading.Lock()

    def step(p):
        with lock:
            n = turn[0]
            turn[0] += 1
        fate = loses(n)
        if fate is False:
            return False
        login = re.search(rb"Authorization: ([^\r]+)", p.seen[-1][3])[1].decode()
        to = checks.http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
        to.request("POST", "/manage", p.body, {"Authorization": login, "Content-Type": "application/json"})
        got = to.getresponse()
        body = got.read()
        to.close()
        if fate:
            return False
        p.reply(body, got.status)
        return True

    return step


# What's changed, and what the server has to have first.
START = [("create_role", {"role": "orders"}), ("create_role", {"role": "spare"}), ("grant", {"role": "orders", "permissions": [READ]}), ("create_user", {"user": "keeper", "kind": "manager", "roles": ["orders"]}),
         ("create_user", {"user": "app", "roles": ["orders"]}), ("allow_handing_out", {"user": "keeper", "role": "orders"}), ("create_database", {"database": "farm"})]
CHANGES = [
    (["user", "add", "new"], "user list"), (["user", "add", "own", "--new-password-file", "NEW"], "user list"), (["user", "remove", "app"], "user list"), (["user", "password", "app"], None),
    (["user", "password", "app", "--new-password-file", "NEW"], None), (["user", "give", "app", "spare"], "user list"), (["user", "take", "app", "orders"], "user list"),
    (["user", "allow-handing-out", "keeper", "spare"], "user list"), (["user", "stop-handing-out", "keeper", "orders"], "user list"), (["role", "add", "new"], "role list"), (["role", "remove", "spare"], "role list"),
    (["role", "grant", "orders", "--allow", "export", "--all-databases"], "role list"), (["role", "revoke", "orders", "--allow", "read", "--in", "shop", "--table", "Order"], "role list"),
    (["database", "add", "new"], "database list"), (["database", "remove", "farm", "--yes"], "database list"),
]


@check
def a_lost_change_is_sent_once_and_can_be_settled(b):
    def one(job):
        i, (args, look), reached = job
        with Own(b, f"lost {i} {reached}") as m:
            for action, fields in START:
                m.root.manage(action, **fields)
            before = m.everything()
            relay = hostile.Server(passing(m.server, lambda n: reached if n == 0 else None))
            args = [m.new if a == "NEW" else a for a in args]
            got = ends(m.run(*args, port=relay.port, password=False, env={"HEMOLITH_PASSWORD": m.password}), 4, "This change may or may not have happened.", "Code: lost_connection")
            assert got[1] == "" and "Nothing changed" not in got[2] and "write-id" not in got[2], got
            assert len(relay.seen) == 1, f"{args} was sent {len(relay.seen)} times"
            after = m.everything()
            assert (after != before) == (reached and args[1] != "password"), f"{args} changed the wrong thing"
            commands = [c.replace("hemolith-cli", f"HEMOLITH_PASSWORD='{m.password}' hemolith-cli", 1) for c in re.findall(r"run: (hemolith-cli .*)\n", got[2])]
            if look:
                assert f"To find out, run: hemolith-cli {look} --server" in got[2] and "Only run the same command again if nobody else changes the same names." in got[2], got[2]
                code, shown, said = in_bash(m, commands[0] + " --format json")
                assert code == 0 and json.loads(shown) == {**m.root.manage(look.split()[0] == "user" and "list_users" or look.split()[0] == "role" and "list_roles" or "list_databases"), "complete": True}, (shown, said)
            else:
                assert "If nobody else changes this user, run the same command again" in got[2] and ("log in with it before you hand it out" in got[2]) == (len(args) == 3), got[2]
            if args[:2] == ["user", "add"]:
                # Its password is lost, so this is the way to one that works.
                again = m.run(*args, port=relay.port, password=False, env={"HEMOLITH_PASSWORD": m.password})
                assert again[0] == (1 if reached else 0) and ("Code: name_taken" in again[2]) == reached and "If that says name_taken, the user may be yours" in got[2], again
                code, made, _ = in_bash(m, commands[1])
                assert code == 0 and m.logs_in(args[2], made.strip())
            else:
                # Nobody else is changing anything, so the same command again gets there either way.
                again = m.run(*args, port=relay.port, password=False, env={"HEMOLITH_PASSWORD": m.password})
                gone = reached and args[1] in ("add", "remove")
                assert again[0] == (1 if gone else 0), f"{args} again ended with {again}"
                if args[1] == "password":
                    assert m.logs_in("app", again[1].strip() or MINE)

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(one, [(i, c, reached) for i, c in enumerate(CHANGES) for reached in (True, False)]))


@check
def nothing_is_wider_than_what_was_typed(b):
    m = SimpleNamespace(run=b.run)
    rows = lambda allow, database="shop", table="Order": {"allow": allow, "database": database, **({"table": table} if table else {"all_tables": True})}
    a, i, t = lambda *w: [x for one in w for x in ("--allow", one)], ["--in", "shop"], ["--table", "Order"]
    good = [
        (a("read") + i + t, [rows("read")]), (a("read", "add") + i + t, [rows("read"), rows("add")]), (a("change", "delete") + i + ["--all-tables"], [rows("change", table=None), rows("delete", table=None)]),
        (a("read", "read") + i + t, [rows("read")]), (a("read") + i + t + ["--table", "Customer"], [rows("read"), rows("read", table="Customer")]), (a("structure") + i, [{"allow": "structure", "database": "shop"}]),
        (a("export") + i, [{"allow": "export", "database": "shop"}]), (a("export") + ["--all-databases"], [{"allow": "export", "all_databases": True}]),
        (a("structure", "export") + i, [{"allow": "structure", "database": "shop"}, {"allow": "export", "database": "shop"}]), (a("read") + ["--in", ""] + ["--table", ""], [rows("read", "", "") | {"table": ""}]),
        (a("read") + ["--in", "all"] + ["--table", "*"], [rows("read", "all", "*")]),
    ]
    good[-2] = (good[-2][0], [{"allow": "read", "database": "", "table": ""}])
    bad = [
        [], i + t, a("read"), a("read") + i, a("read") + t, a("read") + ["--all-tables"], a("read") + i + t + ["--all-tables"], a("read") + ["--all-databases"], a("read") + i + ["--all-tables", "--all-databases"], a("export"),
        a("structure"), a("structure") + ["--all-databases"], a("export") + i + ["--all-databases"], a("export", "structure") + ["--all-databases"], a("export", "read") + ["--all-databases"], a("structure") + i + t, a("structure") + i + ["--all-tables"],
        a("export") + i + t, a("read", "structure") + i + t, a("read", "export") + i + ["--all-tables"], a("export") + ["--all-databases", "--all-tables"], a("everything") + i, a("Read,Add") + i + t, a("read", "all") + i + t, a("") + i + t,
    ]
    # Each table would get each of them, and that's more than some people mean by it.
    tables = [["--in", "shop", *a("add"), "--table", "Order", *a("read"), "--table", "Secret"], a("read", "add") + i + t + ["--table", "Secret"], ["--table", "Secret"] + a("read") + t + a("delete") + i, a("read", "read") + i + t + t,
              a("read", "add", "change") + i + t + ["--table", "a", "--table", "b"], a("read", "add") + t + ["--table", "Secret"]]
    bad += tables
    for action in ("grant", "revoke"):
        reply = hostile.EMPTY if action == "grant" else b'{"still_allowed_by":[],"complete":true}'
        server = hostile.Server(hostile.reply(reply))
        for args, wanted in good:
            server.seen.clear()
            ends(m.run("role", action, "orders", *args, port=server.port), 0)
            assert bodies(server) == [{"action": action, "role": "orders", "permissions": wanted}], f"{args} was sent as {bodies(server)}"
        server.seen.clear()
        for args in bad:
            got = ends(m.run("role", action, "orders", *args, port=server.port), 2)
            assert got[2].count("\n") == 1 and "--" in got[2], got[2]
            assert args not in tables or "Give the tables one command at a time. Nothing was sent." in got[2], got[2]
        assert not server.seen, f"it sent {bodies(server)}"


@check
def a_database_goes_only_if_someone_means_it(b):
    with Own(b) as m:
        m.root.manage("create_database", database="farm")
        ends(m.run("database", "remove", "farm"), 2, "can't be undone", "--yes", "Nothing was sent")
        ends(m.run("database", "remove", "farm", stdin=b"farm\n"), 2, "--yes")
        for typed in ("shop\n", "\n", "farm \n", "yes\n", "\x04"):
            t = Terminal(m, "database", "remove", "farm", "--password-file", m.file)
            assert t.wait_for("Type its name to go on: ").endswith("This removes the database 'farm' and everything in it, and it can't be undone.\n")
            t.type(typed)
            code, shown = t.end()
            assert code == 2 and "That isn't its name, so nothing was sent." in shown, (typed, code, shown)
        t = Terminal(m, "database", "remove", "farm", "--password-file", m.file)
        t.wait_for("Type its name to go on: ")
        t.type("\x03")
        assert t.end()[0] == -signal.SIGINT and "farm" in m.databases()
        t = Terminal(m, "database", "remove", "farm", "--password-file", m.file)
        t.wait_for("Type its name to go on: ")
        t.type("farm\n")
        code, shown = t.end()
        assert code == 0 and "Removed the database 'farm'." in shown and "farm" not in m.databases(), shown
        m.root.manage("create_database", database="farm")
        code, shown = Terminal(m, "database", "remove", "farm", "--yes", "--password-file", m.file).end()
        assert code == 0 and "Type its name" not in shown and "farm" not in m.databases()


@check
def lists_are_what_the_server_says(b):
    names = [n for n in NASTY if n and "\0" not in n and len(n.encode()) <= 128] + ["-x", "--yes", "x" * 128]
    permissions = [READ, {"allow": "read", "database": "shop", "all_tables": True}, {"allow": "structure", "database": "shop"}, {"allow": "export", "database": "vault"}, {"allow": "export", "all_databases": True}]
    with Own(b) as m:
        for name in names:
            ends(m.run("role", "add", "--", name), 0)
            ends(m.run("user", "add", "--role", name, "--new-password-file", m.new, "--", name) if not name.startswith("-") else m.run("user", "add", f"--role={name}", "--new-password-file", m.new, "--", name), 0)
            ends(m.run("database", "add", "--", name), 0)
        m.root.manage("grant", role=names[0], permissions=permissions)
        m.root.manage("create_user", user="keeper", kind="manager", password=MINE)
        m.root.manage("allow_handing_out", user="keeper", role=names[1])
        m.server.log_in("keeper", MINE).manage("create_user", user="kept", password=MINE)
        users, roles, databases = (m.root.manage(f"list_{w}")[w] for w in ("users", "roles", "databases"))
        assert [d for d in databases if d not in ("shop", "vault")] == names == [r["name"] for r in roles], "a name changed on the way"
        some = lambda list: "" if list is None else json.dumps(list, ensure_ascii=False, separators=(",", ":"))
        reach = lambda p: "one table" if "table" in p else "all tables" if "all_tables" in p else "all databases" if "all_databases" in p else "one database"
        wanted = {
            "user": [["name", "kind", "roles", "hands_out", "made_by"]] + [[u["name"], u["kind"], u["roles"], u.get("hands_out"), u.get("made_by", "")] for u in users],
            "role": [["role", "allows", "reach", "database", "table"]]
                    + [row for r in roles for row in ([[r["name"], p["allow"], reach(p), p.get("database", ""), p.get("table", "")] for p in r["permissions"]] or [[r["name"], "", "", "", ""]])],
            "database": [["name"]] + [[d] for d in databases],
        }
        for what, rows in wanted.items():
            code, out, said = m.run(what, "list", "--format", "json")
            assert (code, said) == (0, "") and out.count("\n") == 1 and not UNSAFE.search(out)
            assert json.loads(out) == {**m.root.manage(f"list_{what}s"), "complete": True}
            code, out, said = m.run(what, "list", "--format", "csv")
            got = list(csv.reader(io.StringIO(out, newline="")))
            if what == "user":
                got = [got[0]] + [[*r[:2], json.loads(r[2]), json.loads(r[3]) if r[3] else None, r[4]] for r in got[1:]]
            assert (code, said) == (0, "") and got == rows, f"the {what}s came out as {got}"
            code, out, said = m.run(what, "list")
            assert (code, said) == (0, "") and not UNSAFE.search(out) and out.endswith(f"\n({len(rows) - 1} rows)\n") and out.count("\n") == len(rows) + 2, out
            # Each cell is as wide as the widest, so what's in the first one is at the start of its line.
            lines = out.split("\n")
            for line, row in zip([lines[0], *lines[2:]], rows):
                start = " " + as_shown(row[0])
                assert line.startswith(start) and re.match(r" *( \| |$)", line[len(start):]), f"{row[0]!r} came out as {line!r}"
            for form in ("csv", "json", "table"):
                code, shown = Terminal(m, what, "list", "--format", form, "--password-file", m.file).end()
                assert code == 0 and not UNSAFE.search(shown), f"{form} let through {UNSAFE.findall(shown)}"
        # Names in a message, and one that looks like a line of ours.
        fake = "x\nhemolith-cli: Made the user"
        got = ends(m.run("role", "add", fake), 0, "x\\nhemolith-cli")
        assert got[2].count("\n") == 1
        ends(m.run("user", "remove", "a\x1b[2Jb"), 1, "a\\u001b[2Jb")
        # Nothing at all is still a list.
        assert m.run("role", "list", "--format", "csv", password=False, env={"HEMOLITH_USER": "keeper", "HEMOLITH_PASSWORD": MINE})[1] == "role,allows,reach,database,table\r\n" + next(csv_line(n) for n in names[1:2])
        with open("/dev/full", "wb") as full:
            ends(m.run("user", "list", stdout=full), 3, "The list couldn't be written out")


def as_shown(name):
    """A name as a table shows it."""
    return re.sub(UNSAFE.pattern[:-1] + "\n]", lambda c: {"\n": "\\n", "\r": "\\r", "\t": "\\t"}.get(c[0], f"\\u{ord(c[0]):04x}"), name)


def csv_line(name):
    out = io.StringIO()
    csv.writer(out).writerow([name, "", "", "", ""])
    return out.getvalue()


class Slow(Relay):
    """One that takes a moment to look at what it was sent, so that some changes are stopped by then."""

    def carry(self, one, other, name):
        if name == "asked":
            time.sleep(0.03)
        super().carry(one, other, name)


@check
def a_stopped_change_is_never_a_failure(b):
    """Stops 160 changes at random moments. Each happened once at most, and what the tool said about it is so."""
    chance, seen = random.Random(16), []

    def stop_one(job):
        k, stage, after, signalled, makes = job
        relay = Slow(m.server.port, drops=k // 16 % 2 == 0)
        name = f"n{k}"
        p = subprocess.Popen([m.tool, "user" if makes else "role", "add", name, "--password-file", m.file], env=m.env(relay.port), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if stage != "started":
            assert relay.reached[stage].wait(20), f"it never got as far as {stage}"
        time.sleep(after)
        relay.stopped = True
        p.send_signal(signalled)
        got_to = sum(at.is_set() for at in relay.reached.values())
        out, said = (x.decode() for x in p.communicate(timeout=20))
        relay.listener.close()
        # What's on the network may still arrive.
        time.sleep(0.3)
        what = "users" if makes else "roles"
        there = name in {found["name"] for found in m.server.client().manage(f"list_{what}")[what]}
        code = p.returncode
        assert not MADE.search(said) and (out == "" or makes and re.fullmatch("[A-Za-z0-9]{32}\n", out)), (out, said)
        if code == -signalled:
            assert (out, said) == ("", "") and not there, "it was sent, and ended without a word"
        elif code == 4:
            # If its connection drops at that very moment, it says that instead, and it's just as true.
            look = f"\nTo find out, run: hemolith-cli {'user' if makes else 'role'} list --server"
            assert "This change may or may not have happened." in said and re.search("\nCode: (stopped|lost_connection)\n", said) and look in said, said
            assert out == "" and not SURE.search(said), f"nobody knows, and it sounds sure: {said}"
        elif code == 5:
            assert there and "The change happened" in said and (not makes or "run: hemolith-cli user password" in said), said
        else:
            assert code == 0 and there and (not makes or m.logs_in(name, out.strip())), (code, out, said)
        return code, got_to, there

    with Own(b, connections=100) as m, ThreadPoolExecutor(8) as pool:
        jobs = [(k, ("started", "connected", "asked", "answered")[k % 4], chance.uniform(0, 0.2 if k % 4 == 3 and k // 8 % 2 else 0.03), chance.choice((signal.SIGINT, signal.SIGTERM)), k // 4 % 2 == 0) for k in range(160)]
        seen = list(pool.map(stop_one, jobs))
    # It has to have been stopped at every point, and to have happened and not happened.
    counts = Counter(seen)
    unknown = [counts[4, 1, True], counts[4, 1, False], counts[4, 2, True], counts[4, 2, False], counts[4, 3, True], sum(n for (code, _, _), n in counts.items() if code == 0)]
    assert min(unknown) >= 5, f"it ended like this: {sorted(counts.items())}"


@check
def a_stopped_change_ends_at_once(b):
    for signalled in (signal.SIGINT, signal.SIGTERM):
        server = hostile.Server(hostile.silent)
        p = subprocess.Popen([b.tool, "user", "add", "it's", "--password-file", b.other], env=b.env(server.port), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wait_until(lambda: server.seen)
        began = time.monotonic()
        p.send_signal(signalled)
        out, said = p.communicate(timeout=20)
        login = f"--server 127.0.0.1:{server.port} --user ann --password-file {b.other}"
        assert time.monotonic() - began < 10 and (p.returncode, out) == (4, b"")
        assert said.decode() == ("hemolith-cli: Stopped. This change may or may not have happened.\nCode: stopped\n"
                                 f"To find out, run: hemolith-cli user list {login}\nOnly run the same command again if nobody else changes the same names.\n"
                                 f"If that says name_taken, the user may be yours from this time. To get a password that works, run: hemolith-cli user password {login} 'it'\\''s'\n"), said
        # A list is only a read, so it ends as any program does.
        server = hostile.Server(hostile.silent)
        p = subprocess.Popen([b.tool, "user", "list", "--password-file", b.other], env=b.env(server.port), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wait_until(lambda: server.seen)
        p.send_signal(signalled)
        assert (*p.communicate(timeout=20), p.returncode) == (b"", b"", -signalled)


@check
def a_stop_while_the_password_is_written_says_so(b):
    """Nobody reads the pipe, and it's full, so the tool is stopped with the password still in its hands."""
    server = hostile.Server(hostile.reply(json.dumps({"password": hostile.MADE, "complete": True}).encode()))
    near, far = os.pipe()
    os.set_blocking(far, False)
    try:
        while True:
            os.write(far, b"x" * 65536)
    except BlockingIOError:
        pass
    os.set_blocking(far, True)
    p = subprocess.Popen([b.tool, "user", "add", "app", "--password-file", b.other], env=b.env(server.port), stdout=far, stderr=subprocess.PIPE)
    os.close(far)
    wait_until(lambda: server.seen)
    time.sleep(1)
    p.send_signal(signal.SIGINT)
    said = p.communicate(timeout=20)[1].decode()
    os.close(near)
    assert p.returncode == 5 and "Stopped. The change happened, but its password may not have come out." in said and "run: hemolith-cli user password" in said and not MADE.search(said), (p.returncode, said)


@check
def answers_that_make_no_sense_leave_it_open(b):
    """Nobody knows what became of the change then, and it's only sent once."""
    for what, step in (("a proxy's page", hostile.reply(b"<html>x</html>", 502)), ("a refusal with no name", hostile.raw(hostile.nameless(409, hostile.error(False, False, "name_taken")))),
                       ("a full server", hostile.raw(hostile.nameless(503, hostile.FULL))), ("a 500", hostile.reply(hostile.error(False, True, "not_saved"), 500)), ("the wrong answer", hostile.reply(b'{"users":[],"complete":true}'))):
        server = hostile.Server(step, hostile.reply(hostile.EMPTY))
        got = ends(b.run("role", "add", "x", port=server.port), 4, "may or may not have happened", "role list")
        assert len(server.seen) == 1 and "Nothing changed" not in got[2], f"with {what}, it was sent {len(server.seen)} times: {got[2]}"
    # A busy server surely did nothing.
    server = hostile.Server(hostile.reply(hostile.error(False, False, "management_busy"), 503), hostile.reply(hostile.EMPTY))
    ends(b.run("role", "add", "x", port=server.port), 0)
    assert len(server.seen) == 2
    ends(b.run("role", "add", "x", port=1), 3, "No answer. Nothing changed.", "Code: no_connection")


@check
def a_new_password_is_never_an_option(b):
    secret = checks.SECRET
    for before in (["user", "add", "x"], ["user", "password", "x"]):
        for args in ([f"--new-password={secret}"], ["--new-password", secret], [f"--choose-password={secret}"], [f"--password={secret}"], [f"--newpass={secret}"], [f"--NEW-PASSWORD={secret}"], [f"-p{secret}"], [f"--new-pw={secret}"]):
            got = ends(b.run(*before, *args, password=False), 2, "A password can't be an option", "--new-password-file", "--choose-password")
            assert "plover" not in got[1] + got[2]
        # These could hold one by mistake.
        for args in ([secret], [f"--new-password-file={secret}"], [f"--kind={secret}"], [f"--{secret}"], ["--role"], [f"--server=ann:{secret}@h:1"]):
            got = ends(b.run(*before, *args, password=False), 2)
            assert "plover" not in got[1] + got[2], f"{args} was repeated: {got[2]}"
    got = ends(b.run("user", "add", "x", secret), 2, "If you typed a real password, change it")


@check
def wrong_commands_are_explained(b):
    server = hostile.Server(hostile.reply(hostile.EMPTY))
    run = lambda *a, **k: b.run(*a, port=server.port, password=False, **k)
    for what, words in (("user", "list, add, remove, password, give, take, allow-handing-out or stop-handing-out"), ("role", "list, add, remove, grant or revoke"), ("database", "list, add or remove")):
        ends(run(what), 2, f"After {what} comes {words}.", f"hemolith-cli {what} --help")
        ends(run(what, "walk"), 2, f"After {what} comes {words}.")
        assert run(what, "--help")[0] == 0
        for word in re.split(", | or ", words):
            code, out, _ = run(what, word, "--help")
            assert code == 0 and "--server" in out and "--database" not in out, f"{what} {word}: {out}"
            if word != "list":
                ends(run(what, word), 2, "A name is missing", f"hemolith-cli {what} {word} --help")
                ends(run(what, word, "a", "b", "c"), 2, "more here than this command takes")
    ends(run("user", "add", "x", "--kind", "king"), 2, "--kind has to be one of: ordinary, manager, admin")
    ends(run("user", "add", "x", "--rol", "y"), 2, "no option called --rol", "Did you mean --role", "hemolith-cli user add --help")
    ends(run("user", "list", "--format", "xml"), 2, "--format has to be one of: table, json, csv")
    ends(run("user", "list"), 2, "There's no password")
    ends(run("user", "list", env={"HEMOLITH_USER": None}), 2, "HEMOLITH_USER")
    ends(run("role", "add", "x", "--database", "shop"), 2, "no option called --database")
    assert not server.seen, "something was sent"
    # The shell takes requests, and not these.
    ends(b.run("shell", stdin=b"user list;\n"), 1)


if __name__ == "__main__":
    sys.exit(checks.main(__doc__, CHECKS))
