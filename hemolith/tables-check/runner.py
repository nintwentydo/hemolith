"""Runs one history against Hemolith and against the truth, and stops at the first difference.

A history is a list of events in plain JSON. Rows and write IDs go by labels, because Hemolith makes some of the IDs. An event that
can't happen is skipped, so any part of a history is a history too. That's what lets `shrink.py` cut one down.

    ["begin", {"key": "k1", "print": 1}]          key and print are only there for a write with an ID
    ["insert", {"row": "r1", "table": "A", "own": true, "values": {"name": "x", "other": {"row": "r2", "table": "B"}}}]
    ["update", {"row": "r1", "values": {…}}]      fields that aren't there stay as they are
    ["delete", {"rows": ["r1"], "most": 0}]       most is counted from what the delete really reaches
    ["restructure", {"changes": […]}]
    ["look"], ["finish", {"size": 100}], ["undo"], ["leave"]      size is how long to make the reply
    ["reopen"], ["tidy"], ["clock", {"ms": 5}]    ms is how far to move it
    ["kill"]    stops the program without closing anything, even in the middle of a request, so that opening has to use the log

A begin, delete, restructure or finish can also have `"cut": [3, "flag"]` or `"cut": [3, "time"]`. That tells it to give up at its third
look, if it gets that far. Then nothing may be left of the request. The driver looks, sends everything again up to that step, and this
time the step isn't cut short. So whatever comes next in the history goes on as if nothing had happened.
"""
import hashlib
import random
import uuid
from collections import Counter

from reshape import broken_rules, key_length, reshape
from shape import Shape
from truth import LONGEST_KEY, Truth, to_sql

DAY = 86_400_000
START = 1_800_000_000_000


# Events that only happen in the middle of a request.
INSIDE = {"insert", "update", "delete", "restructure", "look", "finish", "undo", "leave"}


CUT = "cut short"
# The clock can go back to more than a day before a write that was saved, and then that write comes again.
WENT_BACK = ("a saved write came again on a clock that went back past it", "a write whose reply had gone came again on a clock that went back past it")
BELOW = "a write that was never seen came from far ahead, with an ID below one whose reply had gone"
GONE = "a write whose reply has certainly gone came again on a clock that went back"


class Wrong(Exception):
    """Hemolith said one thing, and the truth is another."""


def make_id(ms, words):
    """A UUIDv7 with this time. The rest comes from `words`, so a run can be repeated."""
    rest = int.from_bytes(hashlib.sha256(words.encode()).digest()[:10], "big")
    return str(uuid.UUID(int=ms << 80 | 7 << 76 | (rest >> 68 & 0xfff) << 64 | 2 << 62 | rest & (1 << 62) - 1))


def id_ms(id):
    return uuid.UUID(id).int >> 80


class Runner:
    def __init__(self, program, folder, layer, seed, second=None):
        self.program, self.folder, self.layer, self.seed, self.second = program, folder, layer, seed, second
        self.truth = Truth(Shape())
        self.counts = Counter()
        self.events = []
        self.spots = {}             # label: (table number, row number)
        self.labels = {}            # the other way round
        self.ids = {}               # label: ID, from the first time anything mentions it
        self.keys = {}              # label: a write's ID
        self.replies = {}           # a write's ID: its fingerprint, what it was told, how often it had been opened, and when its day began
        self.old = set()            # IDs from `replies` that were too old at a time when the layer could clear them away
        self.floor = ""             # tables on the disk have certainly cleared every reply up to this ID
        self.made = {}              # table number: IDs that Hemolith made, undone ones too
        self.last_made = self.last_kept = ""
        self.clock = self.latest = START
        self.structure = 0
        self.numbers = []
        self.reopened_with = {}     # table number: the highest row was gone when it was opened again
        self.request = None         # what this request has done, while there is one
        self.said = None
        self.tell("Clock", ms=self.clock)
        self.tell("Open", folder=folder, make=True, log_limit=None)

    # Talking

    def ask(self, what, **said):
        self.said = what, said
        return self.program.ask(what, **said)

    def tell(self, what, **said):
        """Asks for something that has to work."""
        kind, found = self.ask(what, **said)
        if kind == "Refused":
            raise Wrong(f"{what} was refused with {found['why']}")
        return found

    def refuse(self, why, right):
        """Checks a refusal against the ones that would be right."""
        for want in right:
            if all(self.agrees(key, value, why) for key, value in want.items()):
                self.counts["refused: " + why["code"]] += 1
                self.counts["refused: one of several things that didn't fit"] += want.get("among", 1) > 1
                return
        raise Wrong(f"{self.said[0]} was refused with {short(why)}, and it should have been {short(right) if right else 'fine'}")

    @staticmethod
    def agrees(key, value, why):
        match key:
            case "can_wait" | "among":
                return True
            case "moved_from":
                # A field that changes type gets a new slot, which nobody knows yet after a refusal.
                return why["slot"] is not None and why["slot"] not in value
            case "new_index":
                return why["index"] is not None and why["index"] not in value
            case "blockers":
                return sorted(why["blockers"], key=lambda b: (b["table"], b["slot"])) == value
        return why[key] == value

    # Events

    def do(self, event):
        """Does one event. False if it can't happen here."""
        name, said = event[0], event[1] if len(event) > 1 else {}
        if name == "kill" and not self.layer["files"]:
            return False
        if (name in INSIDE) != (self.request is not None) and name != "kill":
            return False
        self.events.append(event)
        before = self.request["events"] if self.request else []
        went = getattr(self, "on_" + name)(**said)
        if went is False:
            self.events.pop()
            return False
        event = [name, {k: v for k, v in said.items() if k != "cut"}]
        if went == CUT:
            self.send_again([*before, event])
        if self.request:
            self.request["events"] = [*before, event]
        return True

    def send_again(self, events):
        """Does a request again that was cut short, up to the step where that happened."""
        for i, (name, said) in enumerate(events):
            went = getattr(self, "on_" + name)(**said)
            if went is False or not self.request and i < len(events) - 1:
                raise Wrong(f"a request was cut short, and this went another way when it was sent again: {name} {short(said)}")

    # Requests that are told to give up

    def ask_until(self, cut, what, **said):
        """Asks for something, and has it give up at a look, if there's one to give up at. The last thing this gives is whether it did."""
        if not cut:
            return *self.ask(what, **said), False
        look, how = cut
        self.tell("Cut", look=look, by_time=how == "time")
        kind, found = self.ask(what, **said)
        made = self.program.ask("Looks")[1]["made"]
        code = found["why"]["code"] if kind == "Refused" else None
        if code not in ("stopped", "out_of_time"):
            if made >= look:
                raise Wrong(f"{what} was told to give up at look {look}, by the {how}. It looked {made} times and said {code or 'yes'}")
            self.counts["told to give up, but only after the last look"] += made == look - 1 and what == "Finish" and code is None
            return kind, found, False
        if code != {"flag": "stopped", "time": "out_of_time"}[how] or made != (look if how == "time" else look - 1):
            raise Wrong(f"{what} was told to give up at look {look}, by the {how}. It said {code} after {made}")
        self.counts[f"cut short: {what.lower()}, by the {how}"] += 1
        return kind, found, True

    def give_up(self, cut):
        """Ends a request that was cut short. A third of the time the database is opened again, or stopped dead, before anything else."""
        self.counts["cut short: a write with an ID"] += self.request["key"] is not None
        self.counts["cut short: after a structure change"] += self.request["restructured"]
        # They get new IDs next time, because Hemolith's own are never used twice.
        ours = [label for label in self.request.get("new", ()) if self.ids[label] in self.made.get(self.spots[label][0], ())]
        self.end(undo=True, truth=True, is_cut=True)
        for label in ours:
            del self.ids[label]
        if self.layer["files"] and cut[0] % 3 == 0:
            self.on_kill() if cut[1] == "flag" else self.on_reopen()
        return CUT

    def on_begin(self, key=None, print=0, at=0, id=None, cut=None):
        self.start()
        kind, found, is_cut = self.ask_until(cut, "Begin", structure=None, opened=None)
        if is_cut:
            # It has no turn any more, so there's nothing to undo, and the next one doesn't have to wait.
            self.check_stuck("not_begun")
            if cut[0] % 2 == 0:
                self.tell("End")
                self.look_around(False)
                self.start()
            self.tell("Begin", structure=None, opened=None)
        elif kind == "Refused":
            raise Wrong(f"Begin was refused with {found['why']}")
        self.request = {"key": None, "steps": [], "events": [], "changes": Counter(), "restructured": False, "order": ""}
        if key is not None:
            id = self.keys.setdefault(key, id or make_id(self.clock + at, f"{self.seed} {key}"))
            self.request["key"] = {"id": id, "print": print}
            if self.ask_earlier(id, print) != "new":
                self.end(undo=True)
                return
        self.truth.begin()
        self.request["live"] = True
        if self.second:
            self.second.begin(self)

    def start(self):
        self.check_structure(self.tell("Start")["structure"])
        if self.layer["expiry"] == "saved":
            self.note_old()

    def save_reply(self, key, reply):
        if self.layer["expiry"] == "made":
            self.note_old()
        since = self.clock if self.layer["expiry"] == "saved" else id_ms(key["id"])
        self.replies[key["id"]] = key["print"], reply, self.counts["opened again"], since

    def note_old(self):
        """Tables in memory clear old replies when they read the clock, which is at each start. Those on the disk do it when they save
        another. What the clock says at any other time doesn't matter, and neither does what it said before a reply was saved."""
        self.old |= {id for id, (*_, since) in self.replies.items() if since < self.clock - DAY}

    def ask_earlier(self, id, print):
        kind, found = self.ask("Earlier", key={"id": id, "print": print})
        right = self.right_earlier(id, print)
        got = found["why"]["code"] if kind == "Refused" else found["word"]
        if got not in right:
            raise Wrong(f"a write with ID {id} was told {got}, and it should have been {' or '.join(sorted(right))}")
        if got == "same" and found["reply"] != self.replies[id][1]:
            raise Wrong(f"the write {id} was told {short(found['reply'])} and first heard {short(self.replies[id][1])}")
        self.counts["write ID: " + got] += 1
        if id in self.replies and self.is_far_ahead(id):
            self.counts[WENT_BACK[got == "expired"]] += 1
        if right == {"expired"}:
            self.counts[BELOW] += id not in self.replies and self.is_far_ahead(id)
            self.counts[GONE] += id in self.replies and self.clock < self.latest
        if self.layer["expiry"] == "made" and got == "expired" and (id in self.replies or id_ms(id) >= self.clock - DAY):
            # The time in this ID is no reason to say so. So a reply has gone, either its own or one with a higher ID. They go in order, so
            # the lowest one that it could be has gone, whichever it was.
            self.floor = max(self.floor, min(old for old in self.old if old >= id))
        self.counts["a write was told again after opening again"] += got == "same" and self.replies[id][2] < self.counts["opened again"]
        return got

    def right_earlier(self, id, print):
        """What a layer can say about a write. Tables in memory clear every old reply at once, so there's only one right answer. Those on
        the disk clear a few at a time, so an old one can still be there until a write hears that it isn't.

        Only a write that would be new can have an ID from too far ahead. The clock can have gone back since one was saved, and an app
        that hears that its ID is no good sends the write again with another. So one that has a reply, or could have had one that's
        gone, never hears that."""
        if uuid.UUID(id).version != 7:
            return {"bad_write_id"}
        expiry, is_saved = self.layer["expiry"], id in self.replies
        # Without a reply, nobody can tell whether a write ran if one with a higher ID has gone.
        is_old = id in self.old or not is_saved and any(id <= old for old in self.old)
        # On the disk, replies go in order. So no write at or below the floor can still have its reply. That goes for one that isn't known to be
        # old too: only a layer that lost its floor could have taken it as new, and it may have run before.
        is_gone = is_old if expiry == "saved" else id <= self.floor
        if is_gone or expiry == "made" and not is_saved and id_ms(id) < self.clock - DAY:
            return {"expired"}
        right = {"new"}
        if is_saved:
            right = {"same" if self.replies[id][0] == print else "different"}
        if is_old:
            right.add("expired")
        if expiry and self.is_far_ahead(id) and "new" in right:
            right = right - {"new"} | {"bad_write_id"}
        return right

    def is_far_ahead(self, id):
        return id_ms(id) > self.clock + DAY

    def on_insert(self, row, table, values, own=False, at=0, id_of=None):
        t = self.truth.shape.table(table)
        if t is None or row in self.spots or id_of is not None and id_of not in self.ids:
            return False
        full = self.full(t, values)
        if full is None:
            return False
        id = None
        if id_of is not None:
            id = self.ids[id_of]
        elif own or row in self.ids:
            id = self.ids.get(row) or make_id(self.clock + at, f"{self.seed} {row}")
        kind, found = self.ask("Insert", table=t.number, id=id, values=self.wire(t, full))
        right = self.too_long(t, id, full)
        if id is not None and (self.truth.is_used(t, id) or self.layer["tags"] and id in self.made.get(t.number, ())):
            right.append({"code": "id_taken", "table": t.number, "ids": [id]})
            if id in self.truth.used.get(t.number, ()) and all(id != other for _, other, _ in self.truth.rows(t)):
                self.counts["an ID used again after its row was deleted"] += 1
                self.counts["an ID used again after its row was deleted and the database opened again"] += id in self.gone_before.get(t.number, ())
        if self.step(kind, found, right, ("insert", t, id, full)):
            return
        if id is None:
            id = found["id"]
            self.check_made(t, id)
        elif found["id"] != id:
            raise Wrong(f"a row was inserted with the ID {id} and got {found['id']}")
        self.check_number(t, found["number"])
        self.request["steps"][-1] = "insert", t, id, full
        self.ids[row] = id
        self.spots[row] = t.number, found["number"]
        self.labels[self.spots[row]] = row
        self.request.setdefault("new", []).append(row)
        self.request["changes"][self.spots[row]] += 1
        self.truth.insert(t, found["number"], id, full)
        self.note_targets(t, full)

    def check_number(self, t, number):
        """Row numbers only go up, and one that a finished request used never comes back."""
        last = self.truth.last_number(t)
        if not last < number < 2**62:
            raise Wrong(f"a new row of {t.name} got the number {number}, after {last}")
        if last and self.truth.row(t, last) is None:
            self.counts["a new row after the highest one was deleted"] += 1
            if self.reopened_with.get(t.number) == last:
                self.counts["a new row after the highest one was deleted, once opened again"] += 1

    def check_made(self, t, id):
        """Hemolith's own IDs are UUIDv7, never repeat, and only go up."""
        if uuid.UUID(id).version != 7 or uuid.UUID(id).variant != uuid.RFC_4122:
            raise Wrong(f"Hemolith made the ID {id}, which isn't a UUIDv7")
        cut = 23 if self.layer["tags"] else 36
        if id[:cut] <= self.last_made[:cut]:
            raise Wrong(f"Hemolith made the ID {id} after {self.last_made}, and it isn't later")
        if self.layer["tags"] and id_ms(id) > self.latest + 60_000:
            raise Wrong(f"Hemolith made the ID {id}, which is from the future")
        if id in self.made.setdefault(t.number, set()):
            raise Wrong(f"Hemolith made the ID {id} twice")
        self.last_made = self.request["last_made"] = id
        self.counts["an ID that Hemolith made, on a clock that went back"] += id_ms(id) > self.clock
        self.made[t.number].add(id)

    def on_update(self, row, values):
        spot = self.spots.get(row)
        t = spot and self.truth.shape.numbered(spot[0])
        now = t and self.truth.row(t, spot[1])
        full = now and self.full(t, values, now[2])
        if not full:
            return False
        kind, found = self.ask("Update", table=t.number, number=spot[1], values=self.wire(t, full))
        if self.step(kind, found, self.too_long(t, now[1], full), ("update", t, now[1], full)):
            return
        self.request["changes"][spot] += 1
        self.truth.update(t, spot[1], full)
        self.note_targets(t, full)

    def on_delete(self, rows, most=0, cut=None):
        spots = [self.spots[r] for r in rows if r in self.spots]
        t = self.truth.shape.numbered(spots[0][0]) if spots else None
        if t is None or any(n != t.number for n, _ in spots):
            return False
        numbers = [n for _, n in spots]
        gone, cleared = self.truth.reach(t, numbers)
        size = len(gone) + len(cleared)
        if size + most < 0:
            return False
        kind, found, is_cut = self.ask_until(cut, "Delete", table=t.number, numbers=numbers, most=size + most)
        if is_cut:
            return self.give_up(cut)
        right = [{"code": "too_many_rows"}] if most < 0 else []
        if most == 0 and size:
            self.counts["most reached exactly"] += 1
        going = [(n, self.truth.row(self.truth.shape.numbered(n), r)[1]) for n, r in gone] if self.second else []
        if self.step(kind, found, right, ("delete", t, numbers, going)):
            self.counts["most passed by one"] += most == -1
            return
        got = [(r["table"], r["number"]) for r in found["cleared"]]
        if sorted(got) != cleared:
            raise Wrong(f"the delete said it cleared {short(sorted(got))}, and it should have cleared {short(cleared)}")
        if found["removed"] != len(gone):
            raise Wrong(f"the delete said it removed {found['removed']} rows, and it should have removed {len(gone)}")
        self.note_delete(t, numbers, gone, cleared)
        self.truth.delete(t, numbers, gone, cleared)
        wanted = self.truth.pointed_from()
        if sorted(found["pointed_from"]) != sorted(wanted):
            raise Wrong(f"the delete said that tables {sorted(found['pointed_from'])} still point at what it removed, and it's {sorted(wanted)}")
        self.counts["a delete that something still points at"] += bool(wanted)
        self.request["points_at_gone"] = self.request.get("points_at_gone") or bool(wanted)
        for spot in cleared:
            self.request["changes"][spot] += 1

    def on_restructure(self, changes, cut=None):
        try:
            shape, rows, right = reshape(self.truth, changes)
            right = right or broken_rules(shape.changed([]).guess(), rows, self.truth.shape, self.layer["key_limit"])
        except (AttributeError, KeyError, ValueError):
            return False            # it names something that isn't there
        was_there = sum(len(r) for r in rows.values())
        waiting = self.waiting()
        kind, found, is_cut = self.ask_until(cut, "Restructure", changes=changes)
        if is_cut:
            return self.give_up(cut)
        if kind == "Refused" and found["why"]["code"] == "bad_line":
            if self.events[-1][0] == "restructure" and self.layer.get("shrinking"):
                self.end(undo=True, truth=True)
                return
            raise Wrong(f"the driver made a change that can't work: {found['why']['detail']}")
        if self.step(kind, found, right, ("restructure", changes)):
            return
        wrong = shape.learn(found["structure"])
        if wrong:
            raise Wrong(wrong)
        self.truth.restructure(shape, {t.number: rows[t.name] for t in shape.tables})
        self.request["restructured"] = True
        self.request["order"] += "s"
        for problem in waiting:
            self.counts[f"structure changed with {problem} waiting"] += 1
            self.counts[f"structure changed so that {problem} went away"] += problem not in self.waiting()
        for change in changes:
            (what, said), = change.items()
            self.counts["structure: " + what] += 1
            t = shape.table(said.get("table"))
            if what == "AddField" and t and self.truth.count(t):
                self.counts["a field added after rows were saved"] += 1
        self.counts["structure changed under rows"] += was_there > 0

    def waiting(self):
        """What would be refused if the request finished now."""
        found = {"unique_clash": self.truth.clashes(), "delete_blocked": self.truth.blockers(), "missing_row": self.truth.missing()}
        return [name for name, some in found.items() if some]

    def note_mix(self, end):
        """Counts requests that changed rows and the structure too, by the order they did it in."""
        order = self.request["order"]
        if "r" not in order or "s" not in order:
            return
        self.counts["mixed: requests"] += 1
        self.counts["mixed: ended with " + end] += 1
        self.counts["mixed: rows, then structure"] += "rs" in order
        self.counts["mixed: structure, then rows"] += "sr" in order
        self.counts["mixed: rows on both sides of a structure change"] += "r" in order[order.index("r"):].partition("s")[2]
        self.counts["mixed: two structure changes or more"] += order.count("s") > 1

    def step(self, kind, found, right, what):
        """Compares how a step went with how it should have. True if it was rightly refused, and then the request is over."""
        self.request["steps"].append(what)
        if kind != "Refused":
            right = [r for r in right if not r.get("can_wait")]
            if right:
                raise Wrong(f"{self.said[0]} worked, and it should have been refused with {short(right)}: {short(self.said[1])}")
            if what[0] != "restructure":
                self.request["order"] += "r"
            return False
        self.refuse(found["why"], right)
        self.end(undo=True, truth=True, refused=found["why"])
        return True

    def on_look(self):
        self.look("in the middle of a request")
        self.counts["looks in the middle of a request"] += 1

    def on_finish(self, size=0, cut=None):
        right = self.truth.verdict()
        key = self.request["key"]
        reply = f"reply {len(self.events)}".ljust(size, ".")
        kind, found, is_cut = self.ask_until(cut, "Finish", key=key, reply=reply)
        if is_cut:
            self.counts["cut short: a finish that was going to refuse"] += bool(right)
            return self.give_up(cut)
        if kind == "Refused":
            self.refuse(found["why"], right or [])
            self.note_mix(found["why"]["code"])
            self.note_refusal(found["why"])
            self.end(undo=True, truth=True, refused=found["why"])
            return
        if right:
            raise Wrong(f"the request finished, and it should have been refused with {short(right)}")
        self.note_finish()
        self.counts["a deleted row that was pointed at, and let go by the end"] += self.request.get("points_at_gone", False)
        self.note_mix("everything saved")
        if key:
            self.save_reply(key, reply)
        self.ask_second(None)
        restructured = self.request["restructured"]
        self.truth.commit()
        self.request = None
        self.tell("End")
        self.counts["requests that finished"] += 1
        self.look_around(restructured)

    def on_undo(self):
        self.end(undo=True, truth=True)

    def on_leave(self):
        """The layer ends with a request still open."""
        self.end(undo=False, truth=True)
        self.counts["requests left open"] += 1

    def end(self, undo, truth=False, refused=None, is_cut=False):
        """Ends a request that changes nothing, in the order a server does it. One that was cut short leaves no refusal on record."""
        key = self.request["key"]
        if refused or is_cut:
            self.check_stuck("must_undo")
        if undo:
            self.tell("Undo")
            if refused and key:
                self.keep_refusal(key, refused)
            else:
                self.tell("Settle")
        if truth:
            self.ask_second(refused, undone=refused is None)
            self.forget()
        self.request = None
        if undo and truth and self.layer["reads_after_undo"]:
            self.look("after an undo")
        self.tell("End")
        self.look_around(False)

    def forget(self):
        for label in self.request.get("new", ()):
            del self.labels[self.spots.pop(label)]
        self.truth.undo()

    def ask_second(self, refused, undone=False):
        if self.second and (wrong := self.second.finish(self, refused, undone)):
            raise Wrong(wrong)

    def check_stuck(self, right):
        """Nothing but an undo can come next, or a begin if there's nothing to undo."""
        t = next(iter(self.truth.shape.tables), None)
        if t:
            for what, said in (("Delete", {"table": t.number, "numbers": [], "most": 1}), ("Finish", {"key": None, "reply": ""})):
                kind, found = self.ask(what, **said)
                if kind != "Refused" or found["why"]["code"] != right:
                    raise Wrong(f"after a refusal, {what} said {kind} {short(found)}, and it should have said {right}")
        if t and right == "must_undo" and not self.layer["reads_after_failure"]:
            for look in one_of_each([(t.number, [*t.unique_numbers, *t.index_numbers], [f.index for f in t.fields if f.points]) for t in self.truth.shape.tables]):
                kind, found = self.ask("Look", look=look)
                if kind != "Refused" or found["why"]["code"] != right:
                    raise Wrong(f"after a refusal, a read said {kind} {short(found)}, and it should have said {right}: {short(look)}")
            self.counts["nothing could be read between a failure and the undo"] += 1

    def keep_refusal(self, key, refused):
        reply = f"refused with {refused['code']} at {len(self.events)}"
        kind, found = self.ask("KeepRefusal", key=key, reply=reply)
        if kind == "Refused":
            raise Wrong(f"keeping a refusal failed with {found['why']}")
        if found["word"] != "new":
            raise Wrong(f"keeping a refusal said {found['word']}, and nobody else had used the ID")
        self.save_reply(key, reply)
        self.last_kept = self.last_made     # A refusal can name any ID that was made so far.
        self.counts["refusals kept"] += 1

    def on_reopen(self):
        self.tell("Close")
        self.open_again()

    def open_again(self):
        for t in self.truth.shape.tables:
            last = self.truth.highest.get(t.number)
            self.reopened_with[t.number] = last if last and self.truth.row(t, last) is None else None
        self.gone_before = {t.number: set(self.truth.used.get(t.number, ())) - {id for _, id, _ in self.truth.rows(t)}
                            for t in self.truth.shape.tables}
        self.tell("Open", folder=self.folder, make=False, log_limit=None)
        self.counts["opened again"] += 1
        # A request that was undone and kept no refusal left nothing with its IDs in it, so they don't count any more.
        self.last_made = self.last_kept
        self.look_around(False)

    gone_before = {}

    def on_kill(self):
        if self.request:
            if self.truth.request:
                self.forget()
            self.request = None
            self.counts["stopped dead in the middle of a request"] += 1
        self.program.restart()
        self.tell("Clock", ms=self.clock)
        self.open_again()
        self.counts["stopped dead"] += 1

    def on_tidy(self):
        self.tell("Tidy")
        self.check_files()
        self.counts["tidied"] += 1
        self.look_around(False)

    def on_clock(self, ms):
        self.clock = max(self.clock + ms, 0)
        self.latest = max(self.latest, self.clock)
        self.counts["the clock went back"] += ms < 0
        self.tell("Clock", ms=self.clock)

    # Values

    def full(self, t, values, now=None):
        """A value for every field, with labels turned into IDs. None if that can't be done."""
        full = dict(now) if now else {f.name: None for f in t.fields}
        for name, value in values.items():
            f = t.field(name)
            if f is None:
                return None
            if isinstance(value, dict):
                target = self.truth.shape.table(value["table"])
                if not f.points or target is None or target.name not in f.list:
                    return None
                if value["row"] not in self.ids:
                    self.ids[value["row"]] = make_id(self.clock, f"{self.seed} {value['row']}")
                spot = self.spots.get(value["row"])
                if spot and spot[0] != target.number:
                    return None
                value = f"{target.number}/{self.ids[value['row']]}"
            elif value is not None:
                if f.points:
                    return None
                try:
                    to_sql(f, value)
                except ValueError:
                    return None
            full[name] = value
        if any(full[f.name] is None and not f.optional for f in t.fields):
            return None
        return full

    @staticmethod
    def wire(t, full):
        return [full[f.name] for f in t.fields]

    def too_long(self, t, id, full):
        """Refusals for keys that don't fit."""
        if not self.layer["key_limit"]:
            return []
        found = []
        for names, index in [*zip(t.uniques, t.unique_numbers), *zip([[n for n, _ in x] for x in t.indexes], t.index_numbers)]:
            size = key_length(t, names, full)
            self.counts["a key of the longest length"] += size == LONGEST_KEY
            self.counts["a key one byte too long"] += size == LONGEST_KEY + 1
            if size > LONGEST_KEY:
                found.append({"code": "key_too_long", "table": t.number, "index": index} | ({"ids": [id]} if id else {}))
        return found

    # Reading everything back

    def check_structure(self, found):
        numbers = self.truth.shape.numbers()
        if wrong := self.truth.shape.learn(found):
            raise Wrong(wrong)
        if self.truth.shape.numbers() != numbers:
            raise Wrong(f"the numbers in the structure were {numbers} and now they're {self.truth.shape.numbers()}")
        if self.structure and (found["number"] > self.structure) != self.changed or found["number"] < max(self.structure, 1):
            raise Wrong(f"the structure's number went from {self.structure} to {found['number']}, and changed is {self.changed}")
        self.structure, self.changed = found["number"], False

    changed = False

    def look_around(self, restructured):
        """Reads the whole database back at a moment of its own, and runs the full check."""
        self.changed = self.changed or restructured
        if self.layer.get("blind"):
            return
        self.start()
        self.look("afterwards")
        problems = self.tell("Check")["all"]
        if problems:
            raise Wrong(f"the full check found {short(problems)}")
        self.tell("End")

    def check_files(self):
        """The check of the files themselves. It tidies first, so it only runs now and then."""
        if self.layer["files"] and (problems := self.tell("Check")["all"]):
            raise Wrong(f"the check of the files found {short(problems)}")

    def look(self, when):
        rng, truth, shape = random.Random(f"{self.seed} {len(self.events)}"), self.truth, self.truth.shape
        asked = {"rows": rng.choice([1, 2, 3, 7, 1000]), "bytes": rng.choice([1, 60, 1000, 1_000_000]),
                 "numbers": rng.choice([1, 2, 3, 7, 1000]), "tables": [], "ranges": [], "links": [], "targets": []}
        want = {"tables": [], "ranges": [], "links": [], "targets": []}
        names = {"ranges": [], "links": [], "targets": [], "tables": [t.name for t in shape.tables]}
        everything = {t.number: truth.rows(t) for t in shape.tables}
        for t in shape.tables:
            self.ask_table(rng, t, everything[t.number], asked, want)
            self.ask_ranges(rng, t, everything[t.number], asked, want, names)
            for f in t.fields:
                for target in (shape.table(n) for n in f.list if f.points):
                    self.ask_links(rng, t, f, target, everything[target.number], asked, want, names)
        found = self.tell("Look", look=asked)["seen"]
        if found["faults"]:
            raise Wrong(f"{when}: {short(found['faults'])}")
        for what in ("tables", "ranges", "links", "targets"):
            for i, (got, right) in enumerate(zip(found[what], want[what], strict=True)):
                if got != right:
                    raise Wrong(f"{when}, {what} of {names[what][i]}: {first_difference(got, right)}")
        self.counts["looks"] += 1

    def ask_table(self, rng, t, rows, asked, want):
        wired = {n: {"n": n, "id": id, "v": self.wire(t, values)} for n, id, values in rows}
        by_id = {row["id"]: row for row in wired.values()}
        top = max([n for n, _, _ in rows], default=0)
        few = rng.sample(sorted(wired), min(len(wired), 40))
        numbers = few + [0, top + 1, 2**62, 2**64 - 1] + rng.sample(range(1, top + 2), min(top + 1, 5))
        used = self.truth.used.get(t.number, set()) | (self.truth.request or {"used": {}})["used"].get(t.number, set())
        ids = [wired[n]["id"] for n in few] + rng.sample(sorted(used), min(len(used), 10)) + [make_id(5, "nobody"), str(uuid.UUID(int=0))]
        rng.shuffle(numbers)
        rng.shuffle(ids)
        stretches = [{"from": None, "to": None, "backwards": False}, {"from": None, "to": None, "backwards": True}]
        stretches += [{"from": rng.choice(ids), "to": rng.choice([None, *ids]), "backwards": rng.random() < 0.5} for _ in range(3)]
        in_order = [[{"n": by_id[i]["n"], "id": i} for i in sorted(by_id, reverse=s["backwards"])
                     if (s["from"] is None or i >= s["from"]) and (s["to"] is None or i < s["to"])] for s in stretches]
        asked["tables"].append({"table": t.number, "get": numbers, "find": ids, "stretches": stretches})
        want["tables"].append(TableWant([wired[n] for n in sorted(wired)], [wired.get(n) for n in numbers], [by_id.get(i) for i in ids],
                                        [by_id[i]["n"] if i in by_id else None for i in ids], in_order, top or None, self.layer["knows_highest"]))

    def ask_ranges(self, rng, t, rows, asked, want, names):
        values = {n: v for n, _, v in rows}
        kinds = [(u, [False] * len(u), i, True) for u, i in zip(t.uniques, t.unique_numbers)]
        kinds += [([n for n, _ in x], [d for _, d in x], i, False) for x, i in zip(t.indexes, t.index_numbers)]
        for fields, directions, index, unique in kinds:
            order = self.truth.index_order(t, fields, directions, unique)
            keys = [self.typed_key(t, fields, values[n], unique) for n in order]
            for trial in range(4):
                low = high = None
                if trial > 1 and order:
                    low, high = (self.pick_edge(rng, t, fields, values, unique) for _ in range(2))
                backwards = trial % 2 == 1
                asked["ranges"].append({"index": index, "backwards": backwards, "from": low, "to": high})
                part = [n for n, key in zip(order, keys) if self.is_past(t, fields, directions, key, low, True)
                        and not self.is_past(t, fields, directions, key, high, False)]
                want["ranges"].append(part[::-1] if backwards else part)
                names["ranges"].append(f"{t.name} by {list(zip(fields, directions))} from {short(low)} to {short(high)}"
                                       f"{', backwards' if backwards else ''}")

    def pick_edge(self, rng, t, fields, values, unique):
        """A place in an index, near a row that's there. Its key can be longer than any that would fit."""
        if rng.random() < 0.15:
            return None
        row = values[rng.choice(sorted(values))]
        said = [row[n] for n in fields[:rng.randint(1, len(fields))]]
        if unique:
            said = Truth.whole_key(t, fields, row)[:len(said)] if None not in [row[n] for n in fields] else said
        if t.field(fields[len(said) - 1]).kind == "text" and rng.random() < 0.3:
            said[-1] = rng.choice(["", "a", "b\0", (said[-1] or "x") + "a" * rng.choice([1, 2000])])
        return {"values": said, "after": rng.random() < 0.5}

    def typed_key(self, t, fields, values, unique):
        """A row's place in an index, as values that Python can compare one field at a time."""
        key = Truth.whole_key(t, fields, values) if unique else [values[n] for n in fields]
        return [self.typed(t.field(n), v) for n, v in zip(fields, key)]

    def typed(self, f, value):
        if value is None:
            return None
        if f.points:
            number, _, id = value.partition("/")
            return int(number), uuid.UUID(id).bytes
        found = to_sql(f, value)
        return found.encode() if isinstance(found, str) else found

    def is_past(self, t, fields, directions, key, edge, start):
        """Whether a row comes at or after an edge."""
        if edge is None:
            return start
        for name, down, a, said in zip(fields, directions, key, edge["values"]):
            b = self.typed(t.field(name), said)
            if a != b:
                if a is None or b is None:
                    return a is None
                return (a < b) if down else (a > b)
        return not edge["after"]

    def ask_links(self, rng, t, f, target, rows, asked, want, names):
        live = [n for n, _, _ in rows]
        some = rng.sample(live, min(len(live), 60))
        top = max(live, default=0)
        gone = [n for n in rng.sample(range(1, top + 1), min(top, 5)) if n not in set(live)]
        numbers = some + gone + [0, top + 1]
        found = self.truth.links(t, f, target, some)
        asked["links"].append({"index": f.index, "table": target.number, "numbers": numbers})
        want["links"].append([[{"n": n, "other": o} for n, o in found.get(number, [])] for number in numbers])
        names["links"].append(f"{t.name}.{f.name} into {target.name} {numbers[:20]}")
        asked["targets"].append({"index": f.index, "table": target.number})
        want["targets"].append(self.truth.targets(t, f, target))
        names["targets"].append(f"{t.name}.{f.name} in {target.name}")
        self.counts["a row with thousands of links"] += any(len(x) >= 2000 for x in found.values())

    # Noticing the hard cases

    def note_targets(self, t, full):
        self.counts["a row that takes several pages"] += sum(len(v) for v in full.values() if v) > 40_000
        gone = {f"{n}/{id}" for (n, _), id in self.truth.request["gone"].items()}
        if any(f.points and full[f.name] in gone for f in t.fields):
            self.request["pointed_at_gone"] = True

    def note_delete(self, t, numbers, gone, cleared):
        self.counts["a delete that cleared something"] += bool(cleared)
        self.counts["a row asked for twice in one delete"] += len(set(numbers)) < len(numbers)
        if len(gone) > 400 or len(gone) < 2:
            return
        shape = self.truth.shape
        rows = {(n, r): self.truth.row(shape.numbered(n), r) for n, r in gone}
        by_ref = {f"{n}/{row[1]}": (n, r) for (n, r), row in rows.items()}
        parents = {}
        for (n, r), (_, _, values) in rows.items():
            table = shape.numbered(n)
            into = [f for f in table.fields if f.points and values[f.name] in by_ref]
            parents[n, r] = [by_ref[values[f.name]] for f in into if f.on_delete == "cascade"]
            if parents[n, r] and any(f.on_delete == "set null" for f in into):
                self.counts["set null on a row that also cascades"] += 1
        self.counts["a row that goes for two reasons"] += any(len(p) > 1 for p in parents.values())
        depth, level = {(t.number, n): 0 for n in numbers}, 0
        while True:
            more = [s for s in rows if s not in depth and any(depth.get(p) == level for p in parents[s])]
            if not more:
                break
            level += 1
            depth |= dict.fromkeys(more, level)
        self.counts["a chain of three cascades or more"] += level >= 3
        if any(depth.get(s, 0) <= depth.get(p, 0) and s != p for s in rows for p in parents[s]):
            self.counts["a loop of cascades"] += 1
        self.request["cascaded"] = {s for s in rows if depth.get(s, 0) > 0} | self.request.get("cascaded", set())

    def note_refusal(self, why):
        if why["code"] == "unique_clash":
            t = self.truth.shape.numbered(why["table"])
            names = t.uniques[t.unique_numbers.index(why["index"])]
            keys = [[v[n] for n in names] for _, id, v in self.truth.rows(t) if id in why["ids"]]
            self.counts["a pair that clashes with itself the other way round"] += keys[0] != keys[1]
        if why["code"] != "delete_blocked":
            return
        self.counts["a target deleted, then pointed at"] += self.request.get("pointed_at_gone", False)
        shape, gone = self.truth.shape, self.truth.request["gone"]
        cascaded = {f"{s[0]}/{gone[s]}" for s in self.request.get("cascaded", ()) if s in gone}
        for b in why["blockers"]:
            t = shape.numbered(b["table"])
            f = next(f for f in t.fields if f.slot == b["slot"])
            if (f.on_delete or "restrict") == "restrict" and any(v[f.name] in cascaded for _, _, v in self.truth.rows(t)):
                self.counts["a cascade that meets a restrict"] += 1
                break

    def note_finish(self):
        self.last_kept = self.request.get("last_made", self.last_kept)
        r, truth = self.request, self.truth
        self.counts["a row changed three times in one request"] += any(n >= 3 for n in r["changes"].values())
        for label in r.get("new", ()):
            number, row = self.spots[label]
            if self.ids[label] in self.gone_before.get(number, ()):
                raise Wrong("an ID was used again, and the truth let it through")
        here = truth.here()
        if len(here) > 200:
            return
        for t, number in here:
            _, id, values = truth.row(t, number)
            self.note_links(t, number, id, values)
            self.note_rules(t, number, values)
            if (t.number, number) in truth.request["touched"] and truth.request["touched"][t.number, number] is None:
                first = [s for s in r["steps"] if s[0] in ("insert", "update")]
                me = f"{t.number}/{id}"
                at = next((i for i, s in enumerate(first) if s[0] == "insert" and s[1].number == t.number and s[2] == id), None)
                if at and any(me in s[3].values() for s in first[:at]):
                    self.counts["a target inserted after the row that points at it"] += 1

    def note_links(self, t, number, id, values):
        truth, me = self.truth, f"{t.number}/{id}"
        for f in t.fields:
            if not f.points or values[f.name] is None:
                continue
            self.counts["a reference that can go to several tables"] += len(f.list) > 1
            if values[f.name] == me:
                self.counts["a row that points at itself"] += 1
                continue
            to, _, other = values[f.name].partition("/")
            target = truth.shape.numbered(int(to))
            row, = truth.db.execute(f"select number from t{target.number} where id = ?", (uuid.UUID(other).bytes,)).fetchone()
            back = truth.row(target, row)[2]
            self.counts["two rows that point at each other"] += any(g.points and back[g.name] == me for g in target.fields)
        if t.ends:
            a, b = values[t.ends["first"]], values[t.ends["second"]]
            self.counts["a link from a row to itself"] += a == b
            if a == b:
                return
            x, y = (f"f{t.field(t.ends[e]).slot}_{v.partition('/')[0]}" for e, v in (("first", a), ("second", b)))
            pair = [uuid.UUID(v.partition("/")[2]).bytes for v in (a, b)]
            count = f"select count(*) from t{t.number} where {x} = ? and {y} = ? and number <> ?"
            self.counts["two links between the same pair"] += truth.db.execute(count, (*pair, number)).fetchone()[0] > 0
            if t.ends["both_ways"]:
                self.counts["both orders of a pair that goes both ways"] += truth.db.execute(count, (*pair[::-1], number)).fetchone()[0] > 0

    def note_rules(self, t, number, values):
        truth = self.truth
        before = truth.request["touched"][t.number, number]
        for names in t.uniques:
            key = truth.whole_key(t, names, values)
            if None in key:
                same = sum(truth.whole_key(t, names, v) == key for _, _, v in truth.rows(t)) if truth.count(t) < 100 else 0
                self.counts["the same values with one missing in a unique rule"] += same > 1
            elif before and not truth.old and truth.whole_key(t, names, before[1]) != key:
                old = truth.whole_key(t, names, before[1])
                for u, other in truth.here():
                    was = truth.request["touched"][u.number, other]
                    if u is t and other != number and was and truth.whole_key(t, names, was[1]) == key \
                            and truth.whole_key(t, names, truth.row(t, other)[2]) == old and None not in old:
                        self.counts["unique values swapped between two rows"] += 1


def one_of_each(tables):
    """Looks that read as little as they can: a table, an index, and a reference from both ends, each one by itself.

    `tables` has the number of each table, the numbers of its indexes, and those of its references."""
    first, looks = tables[0][0], []
    indexes, references = ([n for t in tables for n in t[at]][:1] for at in (1, 2))
    looks.append({"tables": [{"table": first, "get": [], "find": [], "stretches": []}]})
    looks += [{"ranges": [{"index": n, "backwards": False, "from": None, "to": None}]} for n in indexes]
    looks += [look for n in references for look in ({"links": [{"index": n, "table": first, "numbers": [1]}]}, {"targets": [{"index": n, "table": first}]})]
    return [{"rows": 1, "bytes": 1, "numbers": 1, "tables": [], "ranges": [], "links": [], "targets": []} | look for look in looks]


class TableWant:
    """What a table should give back. A layer that doesn't promise the highest row number can leave it out, but it can't be wrong."""

    def __init__(self, rows, get, find, numbers, stretches, highest, always):
        self.want, self.highest = {"rows": rows, "get": get, "find": find, "numbers": numbers, "stretches": stretches}, highest
        self.fine = (highest,) if always else (None, highest)

    def __eq__(self, got):
        return got["highest"] in self.fine and all(got[k] == v for k, v in self.want.items())


def first_difference(got, right):
    if isinstance(right, TableWant):
        for what, want in right.want.items():
            if got[what] != want:
                return f"{what}: {first_difference(got[what], want)}"
        return f"highest is {got['highest']}, and it should be {right.highest}"
    for i, (a, b) in enumerate(zip(got, right)):
        if a != b:
            return f"item {i} of {len(got)} is {short(a)}, and it should be {short(b)}"
    return f"there are {len(got)}, and there should be {len(right)}: {short(got)} and {short(right)}"


def short(thing):
    text = str(thing)
    return text if len(text) <= 700 else f"{text[:700]}… ({len(text)} characters)"
