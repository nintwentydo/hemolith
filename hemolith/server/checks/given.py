"""A server that's already running, for checks that only need its address.

Each check finds it as if it were new: one admin or more, no roles, and the databases of the stand-in. **That means
that everything in it is removed, over and over.** So it has to be a new one, with one admin and nothing else. In
the end it's that again, with the same password.
"""

import http.client
import subprocess
import time

from client import DATABASES, TABLES, Client, Refused


class Given:
    """Use `fresh` for each check, in a `with`, and `put_back` in the end."""

    is_stand_in = False
    stopped = False
    write, drop_old, make_old = "insert into Order set a = 1", "drop table Old", "create table Old (a int)"

    def __init__(self, address, name, password, restart=None):
        host, _, port = address.rpartition(":")
        self.address = (host or "127.0.0.1", int(port))
        self.first, self.restart = (name, password), restart
        # Logins that could be an admin's now. A check that changes its admins has to keep this right.
        self.admins = [self.first]
        root = self.an_admin()
        found = root.manage("list_users")["users"], root.manage("list_roles")["roles"], root.manage("list_databases")["databases"]
        if len(found[0]) != 1 or found[1] or found[2]:
            raise SystemExit("There's something in this server, and the checks would remove all of it. Give them a new one, with one admin and nothing else.")

    def log_in(self, name, password, timeout=60):
        return Client(self.address[1], name, password, timeout, self.address[0])

    def client(self, name=None):
        name = name or self.names[0]
        return self.log_in(name, self.passwords[name])

    def an_admin(self):
        for login in self.admins:
            c = self.log_in(*login)
            try:
                c.manage("list_databases")
                return c
            except Refused:
                c.close()
        raise SystemExit("None of the admins can log in any more, so nothing else can be checked. Start again with a new server.")

    def empty(self, admins):
        """Removes everything, and leaves these admins."""
        root = self.an_admin()
        mine = next(login for login in self.admins if login[0] == root.name)
        # A name that stays between the two, in case one of the new ones is there already.
        keeper = ("keeper of the checks", "the password of the keeper of the checks")
        if mine != keeper:
            root.manage("create_user", user=keeper[0], kind="admin", password=keeper[1])
        self.admins = [keeper, *self.admins]
        root = self.log_in(*keeper)
        # A manager takes the users it made with it.
        gone = {keeper[0]}
        for user in root.manage("list_users")["users"]:
            if user["name"] not in gone:
                gone.update(root.manage("remove_user", user=user["name"])["removed"])
        for role in root.manage("list_roles")["roles"]:
            root.manage("remove_role", role=role["name"])
        for database in root.manage("list_databases")["databases"]:
            root.manage("remove_database", database=database)
        for name, password in admins:
            root.manage("create_user", user=name, kind="admin", password=password)
        self.admins = [*admins, keeper]
        self.log_in(*admins[0]).manage("remove_user", user=keeper[0])
        self.admins = list(admins)

    def fresh(self, names):
        self.names = list(names)
        self.passwords = {name: f"the password of {name} for one check" for name in names}
        self.empty(list(self.passwords.items()))
        root = self.client()
        for number, database in DATABASES.items():
            root.manage("create_database", database=database)
            root.ask("; ".join(f"create table {table} (a int)" for table in TABLES[number].values()), database=database)
        return self

    def put_back(self):
        self.empty([self.first])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def crash(self):
        """Has it killed and started again, if there's a way to. `manage.py` says so if there isn't."""
        if self.restart:
            subprocess.run(self.restart, shell=True, check=True, timeout=60)
            until = time.monotonic() + 60
            while not self.alive():
                if time.monotonic() > until:
                    raise SystemExit("The server didn't come back.")
                time.sleep(0.05)

    def alive(self):
        c = http.client.HTTPConnection(*self.address, timeout=10)
        try:
            c.request("GET", "/health")
            return c.getresponse().status == 200
        except OSError:
            return False
        finally:
            c.close()

    def log(self):
        """Nobody knows where it is."""
        return None
