"""Requests that overlap, and calls in the wrong order. Each script says what it expects at every step.

The program answers one line at a time, so two requests take turns: the second one starts, does its work and ends between two calls of
the first. A script gets a `Script`, which talks to whichever moment started last.
"""
from runner import DAY, START, Wrong, make_id, one_of_each
from stories import field, index, ref, table

SCRIPTS = {}


def script(run):
    SCRIPTS[run.__name__] = run
    return run


class Script:
    def __init__(self, program, folder, name):
        self.program, self.folder, self.name = program, folder, name
        self.clock = START
        self.ask("Clock", ms=self.clock)
        self.ask("Open", folder=folder, make=True, log_limit=None)

    def ask(self, what, refused=None, **said):
        """Asks for something that has to work, or to be refused with this code."""
        kind, found = self.program.ask(what, **said)
        code = found["why"]["code"] if kind == "Refused" else None
        if code != refused:
            raise Wrong(f"{what} {said} said {code or 'yes'} and not {refused or 'yes'}: {found}")
        return found

    def expect(self, got, want, what):
        if got != want:
            raise Wrong(f"{what}: {got}, and it should be {want}")

    def start(self):
        """Starts a moment, and keeps the structure it has."""
        self.structure = self.ask("Start")["structure"]
        self.tables = {t["name"]: t for t in self.structure["tables"]}

    def begin(self, structure=None, opened=None, refused=None):
        self.ask("Begin", structure=structure, opened=opened, refused=refused)

    def move_clock(self, ms):
        self.clock += ms
        self.ask("Clock", ms=self.clock)

    def key(self, name, print=1, at=0):
        return {"id": make_id(START + at, f"{self.name} {name}"), "print": print}

    def earlier(self, key, word, reply=None):
        found = self.ask("Earlier", key=key)
        self.expect((found["word"], found["reply"]), (word, reply), "earlier")

    def keep(self, key, reply, word, back=None):
        found = self.ask("KeepRefusal", key=key, reply=reply)
        self.expect((found["word"], found["reply"]), (word, back), "keep_refusal")

    def id(self, name):
        return make_id(START, f"{self.name} {name}")

    def insert(self, name, row, *values, refused=None):
        return self.ask("Insert", table=self.tables[name]["number"], id=self.id(row), values=list(values), refused=refused)

    def point(self, name, row):
        return f"{self.tables[name]['number']}/{self.id(row)}"

    def finish(self, key=None, reply="", refused=None):
        self.ask("Finish", key=key, reply=reply, refused=refused)

    def restructure(self, *changes):
        self.ask("Restructure", changes=list(changes))

    def request(self, *changes, insert=()):
        """A whole request, in a moment of its own."""
        self.start()
        self.begin()
        if changes:
            self.restructure(*changes)
        for name, row, *values in insert:
            self.insert(name, row, *values)
        self.finish()
        self.ask("End")

    def look(self, refused=None):
        """Everything there is, both ways round."""
        asked = {"rows": 1000, "bytes": 1_000_000, "numbers": 1000, "ranges": [], "links": [], "targets": [],
                 "tables": [{"table": t["number"], "get": list(range(8)), "find": [], "stretches": [{"from": None, "to": None, "backwards": b} for b in (False, True)]} for t in self.structure["tables"]]}
        for t in self.structure["tables"]:
            for x in t["uniques"] + t["indexes"]:
                asked["ranges"] += [{"index": x["number"], "backwards": b, "from": None, "to": None} for b in (False, True)]
            for f in t["fields"]:
                if f["index"]:
                    for to in self.structure["tables"]:
                        asked["links"].append({"index": f["index"], "table": to["number"], "numbers": list(range(1, 8))})
                        asked["targets"].append({"index": f["index"], "table": to["number"]})
        found = self.ask("Look", look=asked, refused=refused)
        return None if refused else found["seen"]

    def rows(self, name):
        """What's in one table, by the names the script gave its rows."""
        at = [t["name"] for t in self.structure["tables"]].index(name)
        names = {self.id(n): n for n in self.names}
        return {names.get(r["id"], r["id"]): r["v"] for r in self.look()["tables"][at]["rows"]}

    names = [f"r{i}" for i in range(10)]


def simple(s):
    s.request(table("A", field("n", "int"), ref("r", "A"), unique=[("n",)]), index("A", "-n", "r"))


# Two copies of one write

@script
def the_other_copy_worked(s):
    """A is refused and undone. B is the same write, and works. A must be told what B was told."""
    simple(s)
    key = s.key("w")
    s.request(insert=[("A", "r1", "1", None)])
    s.start()
    s.begin()
    s.earlier(key, "new")
    s.insert("A", "r2", "1", None)
    s.finish(key, "yes, A", refused="unique_clash")
    s.ask("Undo")
    s.start()
    s.begin()
    s.earlier(key, "new")
    s.insert("A", "r2", "2", None)
    s.finish(key, "yes, B")
    s.ask("End")
    s.keep(key, "no, A", "same", "yes, B")
    s.ask("End")
    for _ in range(2):
        s.start()
        s.begin()
        s.earlier(key, "same", "yes, B")
        s.ask("Undo")
        s.ask("Settle")
        s.expect(s.rows("A"), {"r1": ["1", None], "r2": ["2", None]}, "rows")
        s.ask("End")
        s.ask("Close")
        s.ask("Open", folder=s.folder, make=False, log_limit=None)


@script
def the_other_copy_was_another_write(s):
    simple(s)
    mine, theirs = s.key("w", 1), s.key("w", 2)
    s.start()
    s.begin()
    s.earlier(mine, "new")
    s.insert("A", "r2", "1", s.point("A", "r9"))
    s.finish(mine, "yes", refused="missing_row")
    s.ask("Undo")
    s.start()
    s.begin()
    s.finish(theirs, "theirs")
    s.ask("End")
    s.keep(mine, "no", "different")
    s.keep(theirs, "no", "same", "theirs")
    s.begin()
    s.earlier(mine, "different")
    s.earlier(theirs, "same", "theirs")
    s.ask("Undo")
    s.ask("Settle")
    s.ask("End")


@script
def two_copies_were_refused(s):
    """The first refusal to be kept is the one that both of them give."""
    simple(s)
    key = s.key("w")
    s.start()
    s.begin()
    s.insert("A", "r1", "1", s.point("A", "r9"))
    s.finish(key, "yes", refused="missing_row")
    s.ask("Undo")
    s.start()
    s.begin()
    s.ask("Undo")
    s.keep(key, "no, B", "new")
    s.ask("End")
    s.keep(key, "no, A", "same", "no, B")
    s.ask("End")


@script
def a_refusal_that_took_a_day(s):
    """By the time it's kept, its record could already have gone, so nobody could trust that there wasn't one."""
    simple(s)
    key, bad = s.key("w"), {"id": "6f1f7a52-3b1c-4d6e-9a37-0c2d5b8e4f11", "print": 1}
    s.start()
    s.begin()
    s.earlier(key, "new")
    s.ask("Undo")
    s.move_clock(DAY + 1)
    s.keep(key, "no", "expired")
    s.ask("KeepRefusal", key=bad, reply="no", refused="bad_write_id")
    s.ask("KeepRefusal", key=s.key("ahead", at=3 * DAY), reply="no", refused="bad_write_id")
    s.move_clock(-DAY - 1)
    s.begin()
    s.earlier(key, "new")
    s.ask("Undo")
    s.ask("Settle")
    s.ask("End")


@script
def a_second_reply_on_a_clock_that_went_back(s):
    """The clock is more than a day before the write's ID now. It still has one reply, or had one."""
    simple(s)
    key, other = s.key("w"), s.key("w", 2)
    s.start()
    s.keep(key, "no", "new")
    for word, why, theirs in (("same", "write_id_used", "different"), ("expired", "write_expired", "expired")):
        if word == "expired":
            s.move_clock(2 * DAY)
            s.keep(s.key("later", at=2 * DAY), "no", "new")
            s.move_clock(-2 * DAY)
        s.move_clock(-DAY - 1)
        s.keep(key, "again", word, "no" if word == "same" else None)
        s.keep(other, "again", theirs)
        s.begin()
        s.earlier(key, word, "no" if word == "same" else None)
        s.finish(key, "again", refused=why)
        s.ask("Undo")
        s.begin()
        s.finish(other, "again", refused=why)
        s.ask("Undo")
        s.move_clock(DAY + 1)
    s.move_clock(-DAY - 1)
    s.ask("KeepRefusal", key=s.key("ahead", at=1), reply="no", refused="bad_write_id")
    s.ask("Settle")
    s.ask("End")


# The structure moves on

@script
def the_structure_moved_on(s):
    simple(s)
    s.request(insert=[("A", "r1", "1", None)])
    s.start()
    old, number = s.look(), s.structure["number"]
    s.start()
    s.begin()
    s.restructure({"RenameTable": {"table": "A", "to": "Z"}}, table("B", field("x")))
    s.finish()
    s.ask("End")
    for _ in range(2):
        s.begin(refused="structure_changed")
    s.expect(s.look(), old, "an old moment, after its begin was refused")
    s.ask("Undo")
    s.ask("Settle")
    s.expect(s.look(), old, "an old moment, after an undo")
    s.ask("End")
    s.start()
    s.expect(sorted(s.tables), ["B", "Z"], "tables")
    s.begin(structure=number, refused="structure_changed")
    s.begin(structure=s.structure["number"] + 1, refused="structure_changed")
    s.begin()
    s.insert("B", "r5", "x")
    s.finish()
    s.ask("End")


@script
def the_same_number_from_another_time(s):
    """Two databases both have a structure 2. So does a database before and after it was opened again. They can't be mixed up."""
    simple(s)
    s.start()
    before = s.structure
    s.ask("End")
    s.ask("Close")
    s.ask("Open", folder=s.folder, make=False, log_limit=None)
    s.start()
    s.expect((s.structure["number"], s.structure["tables"]), (before["number"], before["tables"]), "the structure after opening again")
    s.begin(opened=before["opened"], refused="structure_changed")
    s.begin()
    s.ask("Undo")
    s.ask("End")
    s.ask("Close")
    s.ask("Open", folder=s.folder + "-2", make=True, log_limit=None)
    simple(s)
    s.start()
    s.expect(s.structure["number"], before["number"], "the other database's number")
    s.begin(opened=before["opened"], refused="structure_changed")
    s.begin()
    s.ask("Undo")
    s.ask("End")


@script
def a_structure_that_was_undone(s):
    """Someone can read a structure in the middle of the request that makes it. If that's undone, its number must never come back."""
    simple(s)
    s.start()
    seen = [s.structure["number"]]
    for name in ("B", "C"):
        s.begin()
        s.restructure(table(name, field("x")))
        seen.append(s.ask("Structure")["structure"]["number"])
        s.ask("Undo")
        s.ask("Settle")
    s.begin()
    s.restructure(table("D", field("x")))
    s.finish()
    s.ask("End")
    s.start()
    s.expect(sorted(s.tables), ["A", "D"], "tables")
    s.expect(s.structure["number"] > max(seen) and len(set(seen)) == 3, True, f"{s.structure['number']} is new after {seen}")
    for number in seen:
        s.begin(structure=number, refused="structure_changed")
    s.ask("End")


@script
def a_moment_from_before_the_structure_it_was_checked_against(s):
    """An old moment can begin with the newest number. Then it reads the newest rows, and after an undo it's back where it was."""
    simple(s)
    s.request(insert=[("A", "r1", "1", None), ("A", "r2", "2", None)])
    s.start()
    old, first = s.look(), s.structure
    s.start()
    s.begin()
    s.restructure(table("B", field("x")))
    s.finish()
    s.ask("End")
    s.start()
    newest = s.structure["number"]
    s.ask("End")
    s.structure = first
    s.begin(structure=newest)
    s.ask("Delete", table=first["tables"][0]["number"], numbers=[1], most=1)
    s.expect(s.rows("A"), {"r2": ["2", None]}, "rows in the middle")
    s.ask("Undo")
    s.ask("Settle")
    s.expect(s.look(), old, "after an undo")
    s.begin(structure=newest)
    s.ask("Delete", table=first["tables"][0]["number"], numbers=[2], most=1)
    s.finish()
    s.ask("End")
    s.start()
    s.expect(s.rows("A"), {"r1": ["1", None]}, "rows afterwards")
    s.expect(sorted(s.tables), ["A", "B"], "tables")
    s.ask("Check")
    s.ask("End")


@script
def a_table_that_was_dropped_under_a_reader(s):
    simple(s)
    s.request(insert=[("A", f"r{i}", str(i), None) for i in range(5)])
    s.start()
    old, first = s.look(), s.structure
    s.start()
    s.begin()
    s.restructure({"DropTable": {"table": "A"}})
    s.finish()
    s.ask("End")
    s.request(table("C", field("x")))
    s.structure = first
    s.expect(s.look(), old, "a moment from before the table went")
    s.begin(refused="structure_changed")
    s.ask("End")


# What a moment sees

@script
def a_moment_never_changes(s):
    simple(s)
    s.request(insert=[("A", f"r{i}", str(i), None) for i in range(5)])
    s.start()
    old, first = s.look(), s.structure
    for i in range(5, 60):
        s.request(insert=[("A", f"r{i}", str(i), s.point("A", f"r{i % 5}"))])
        s.start()
        s.begin()
        s.ask("Update", table=1, number=i % 5 + 1, values=[str(1000 + i), s.point("A", "r0")])
        if i % 7 == 0:
            s.ask("Delete", table=1, numbers=[i], most=5)
        s.finish()
        s.ask("End")
    s.structure = first
    s.expect(s.look(), old, "a moment after 110 other requests")
    s.ask("End")


@script
def an_open_request_shows_only_to_itself(s):
    simple(s)
    s.request(insert=[("A", "r1", "1", None)])
    s.start()
    old = s.look()
    s.begin()
    s.insert("A", "r2", "2", s.point("A", "r1"))
    s.ask("Update", table=1, number=1, values=["7", None])
    mine = s.rows("A")
    s.expect(mine, {"r1": ["7", None], "r2": ["2", s.point("A", "r1")]}, "its own changes")
    s.start()
    s.expect(s.look(), old, "somebody else's moment")
    s.ask("End")
    s.finish()
    s.ask("End")
    s.start()
    s.expect(s.rows("A"), mine, "afterwards")
    s.ask("End")


@script
def reads_after_a_finish(s):
    """The moment is older than what the request did, so a read has to be refused, and never answered from before."""
    simple(s)
    s.start()
    s.begin()
    s.insert("A", "r1", "1", None)
    s.finish()
    s.look(refused="request_over")
    s.ask("Undo")
    s.ask("Settle")
    s.look(refused="request_over")
    s.begin()
    s.expect(s.rows("A"), {"r1": ["1", None]}, "a second request, which reads through its own write")
    s.insert("A", "r2", "2", None)
    s.finish()
    s.look(refused="request_over")
    s.keep(s.key("w"), "no", "new")
    s.look(refused="request_over")
    s.ask("End")


@script
def reads_after_a_finish_and_an_undo(s):
    """The same, but the last thing to happen was a second request that was undone. The moment is still older than the first."""
    simple(s)
    s.start()
    s.begin()
    s.insert("A", "r1", "1", None)
    s.finish()
    s.begin()
    s.ask("Undo")
    s.ask("Settle")
    s.look(refused="request_over")
    s.ask("End")


# Giving up

def cut(s, look, how, what, **said):
    """One call that's told to give up at a look, and has to."""
    s.ask("Cut", look=look, by_time=how == "time")
    s.ask(what, refused={"flag": "stopped", "time": "out_of_time"}[how], **said)
    s.expect(s.program.ask("Looks")[1]["made"], look if how == "time" else look - 1, "how often it looked")


@script
def a_begin_that_gives_up_hands_its_turn_back(s):
    """A gives up just after it gets its turn, and nothing undoes it. B works while A's moment is still open, and then so does A."""
    simple(s)
    for n, how in enumerate(("flag", "time")):
        s.start()
        cut(s, 2, how, "Begin", structure=None, opened=None)
        s.request(insert=[("A", f"r{n}", str(n), None)])
        s.ask("Settle")
        s.begin()
        s.insert("A", f"r{n + 5}", str(n + 5), None)
        s.finish()
        s.ask("End")
    s.start()
    s.expect(set(s.rows("A")), {"r0", "r1", "r5", "r6"}, "rows")
    s.ask("End")


@script
def a_begin_that_waits_can_give_up(s):
    """A has the turn, and B gives up waiting for it. Nothing of A's is lost, and B's write works later with the same ID."""
    simple(s)
    s.start()
    s.begin()
    s.insert("A", "r1", "1", None)
    for look in (1, 2, 3):
        for how in ("flag", "time"):
            s.start()
            cut(s, look, how, "Begin", structure=None, opened=None)
            s.ask("End")
    s.finish()
    s.ask("End")
    s.start()
    s.begin()
    s.earlier(s.key("w"), "new")
    s.insert("A", "r2", "2", None)
    s.finish(s.key("w"), "yes")
    s.ask("End")
    s.start()
    s.expect(s.rows("A"), {"r1": ["1", None], "r2": ["2", None]}, "rows")
    s.ask("End")


# The wrong order

@script
def calls_in_the_wrong_order(s):
    simple(s)
    s.request(insert=[("A", "r9", "9", None)])
    s.start()
    key = s.key("w")
    calls = {"Insert": {"table": 1, "id": None, "values": ["1", None]}, "Update": {"table": 1, "number": 1, "values": ["1", None]},
             "Delete": {"table": 1, "numbers": [1], "most": 1}, "Restructure": {"changes": [table("B", field("x"))]},
             "Finish": {"key": key, "reply": ""}, "Earlier": {"key": key}}
    for what, said in calls.items():
        s.ask(what, refused="not_begun", **said)
    s.ask("Undo")
    s.ask("Undo")
    s.ask("Settle")
    s.begin()
    s.begin(refused="already_begun")
    s.insert("A", "r1", "1", None)
    s.ask("Settle", refused="must_undo")
    # That wasn't a change that failed, so the request can go on.
    s.insert("A", "r2", "2", None)
    s.insert("A", "r2", "3", None, refused="id_taken")
    for what, said in calls.items():
        s.ask(what, refused="must_undo", **said)
    s.begin(refused="already_begun")
    # What's there now could be half of a change. The services leave it open if that can be read, and stored tables say that it can't.
    a = s.tables["A"]
    for look in one_of_each([(a["number"], [x["number"] for x in a["uniques"] + a["indexes"]], [f["index"] for f in a["fields"] if f["index"]])]):
        s.ask("Look", look=look, refused="must_undo")
    s.ask("Undo")
    s.expect(s.rows("A"), {"r9": ["9", None]}, "after the undo")
    s.begin()
    s.insert("A", "r1", "1", None)
    s.finish()
    for what, said in calls.items():
        s.ask(what, refused="not_begun", **said)
    s.ask("End")
    s.start()
    s.expect(s.rows("A"), {"r9": ["9", None], "r1": ["1", None]}, "rows")
    s.ask("End")


@script
def a_reply_that_is_too_long(s):
    simple(s)
    key = s.key("w")
    s.start()
    s.begin()
    s.insert("A", "r1", "1", None)
    kind, found = s.program.ask("Finish", key=key, reply="x" * 1_048_577)
    if kind != "Refused":
        raise Wrong("a reply of a byte more than 1 MiB was kept")
    s.ask("Undo")
    s.ask("Settle")
    s.expect(s.rows("A"), {}, "nothing was saved")
    s.begin()
    s.earlier(key, "new")
    s.ask("Undo")
    kind, found = s.program.ask("KeepRefusal", key=key, reply="x" * 1_048_577)
    if kind != "Refused":
        raise Wrong("a refusal of a byte more than 1 MiB was kept")
    s.ask("End")


@script
def one_session_twice(s):
    """A request that was left open doesn't stop the next one."""
    simple(s)
    for i in range(4):
        s.start()
        s.begin()
        s.insert("A", f"r{i}", "1", None)
        s.ask("End")
    s.request(insert=[("A", "r1", "1", None)])
    s.start()
    s.expect(s.rows("A"), {"r1": ["1", None]}, "rows")
    s.ask("End")
