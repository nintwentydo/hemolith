"""Workload 2: every write takes a ticket, and the tickets give the order. A small model replays them, and every answer has to match it.

Some things are awkward as lists: deletes that take other rows with them, deletes that are blocked, and a structure that changes. So each
write also raises a clock and puts its number and its unit in a ledger, all in one request. The last look at the ledger says who came
after whom. The model here does the same requests in that order, one at a time, with a small function for each kind.

  A parent's children go with it, its loose ones lose their parent, and its strict ones block the delete. Ties link two parents, and go
  with either. Names are unique, come from a small pool, and are used again after a delete. Two fields of a parent swap their names, and
  a third comes and goes, while everyone reads and writes them.

What's compared:

  1. The ledger runs 1 to n. No unit is there twice, each one that happened is there with the ticket it was told, and no other is.
  2. An answer that says which ticket was the last has to match the model after that ticket, exactly.
  3. A refusal, or a walk that found nothing, says no ticket. It has to match the model after some ticket that fits its time.
  4. All of these places in the order have to fit real time, together.
"""

import collections
import json
import threading

from history_order import HEALTHY, NEVER, NO_ORDER, NOT_IN_TIME, WRONG, pad_of

STRUCTURE = """
create table Clock (n int);
create table Ledger (n int, unit int, part int, pad text);
create table Parent (name int unique, red int, blue int);
create table Child (name int unique, size int, parent references Parent inverse children on delete cascade);
create table Loose (name int unique, size int, parent references Parent inverse loose optional on delete set null);
create table Strict (name int unique, size int, parent references Parent inverse stricts);
create table Tie (value int, cost int, origin references Parent inverse departures on delete cascade,
  destination references Parent inverse arrivals on delete cascade, from origin to destination);
insert into Clock set n = 0
"""
TICKET = "update Clock set n = n + 1 where true;\ninsert into Ledger set n = one(Clock).n, unit = $unit, part = $part, pad = $pad"
PARTS = 64  # The ledger's big rows are read a part at a time.
BIG = 4  # They're this many times bigger than those of the lists, because there are far fewer of them.
KIDS = {"Child": 8, "Loose": 5, "Strict": 3}  # Tables whose rows have a parent, and how many names each has.
PARENTS = 6
NEEDS = {"units that happened": 300, "units that overlapped an earlier one": 100, "repeats that got the first answer again": 20, "refused with unique_clash": 10, "refused with not_one": 10,
         "refused with delete_blocked": 3, "refused with unknown_field": 3, "rows that went with their parent": 10, "changes to the structure": 10,
         "answers that say no ticket": 20, "walks": 20, "tries with no whole answer": 10}


def one_parent(name):
    return f"one(Parent where name = {name})"


# How each kind of change is asked for. The values go in as parameters, apart from a default, which is part of the structure.
def parent_text(name, red, blue):
    return f"insert into Parent set name = {name}, red = {red}, blue = {blue}"


def kid_text(table, name, size, parent):
    return f"insert into {table} set name = {name}, size = {size}" + (f", parent = {one_parent(parent)}" if parent else "")


def tie_text(value, cost, a, b):
    return f"insert into Tie set value = {value}, cost = {cost}, origin = {one_parent(a)}, destination = {one_parent(b)}"


CHANGES = {
    "parent": parent_text,
    "kid": kid_text,
    "tie": tie_text,
    "delete parent": lambda name: f"delete from Parent where name = {name}",
    "delete one parent": lambda name: f"delete one from Parent where name = {name}",
    "delete kid": lambda table, name: f"delete from {table} where name = {name}",
    "move": lambda table, name, parent: f"update one {table} set parent = {one_parent(parent)} where name = {name}",
    "let go": lambda name: f"update Loose set parent = null where name = {name}",
    "dearer": lambda name, by: f"update Tie set cost = cost + {by} where origin.name = {name}",
    "untie": lambda name: f"delete from Tie where origin.name = {name}",
    "paint": lambda field, name, by: f"update Parent set {field} = {field} + {by} where name = {name}",
    "set extra": lambda name, to: f"update Parent set extra = {to} where name = {name}",
    "swap": lambda: "alter table Parent rename column red to spare;\nalter table Parent rename column blue to red;\nalter table Parent rename column spare to blue",
    "add extra": lambda default: f"alter table Parent add column extra int default {default}",
    "drop extra": lambda: "alter table Parent drop column extra with data",
}
RESTRUCTURES = {"swap", "add extra", "drop extra"}
TIES = "list(value, cost, origin.name, destination.name from Tie order by value) as ties"
ENDS = ("list(name, list(name from children order by name), list(name from loose order by name), list(name from stricts order by name), "
        "list(value from departures order by value), list(value from arrivals order by value) from Parent order by name) as ends, "
        "count(Child) as children, sum(size from Child) as sizes, count(Loose where parent is null) as free, sum(cost from Tie) as cost, max(value from Tie) as newest")


def write_query(wants, unit):
    statements, given = [], {}
    if wants.get("do"):
        statements.append(TICKET)
        given.update(unit=unit, part=unit % PARTS, pad=pad_of(unit, BIG))
    for i, (what, *words) in enumerate(wants.get("do", ())):
        texts = []
        for j, word in enumerate(words):
            if isinstance(word, int) and what != "add extra":
                given[f"p{i}_{j}"] = word
                word = f"$p{i}_{j}"
            texts.append(word)
        statements.append(CHANGES[what](*texts))
    read = wants["read"]
    if read[0] == "n":
        statements.append("select n from Clock")
    elif read[0] == "tables":
        kids = ", ".join(f"list(name, size, parent.name from {table} order by name) as {table.lower()}s" for table in KIDS)
        statements.append(f"select n, list(name, red, blue{', extra' * read[1]} from Parent order by name) as parents, {kids}, {TIES} from Clock")
    elif read[0] == "ends":
        statements.append(f"select n, {ENDS} from Clock")
    elif read[0] == "ledger":
        statements.append("select n, list(n, unit from Ledger order by n) as ledger from Clock")
    elif read[0] == "pads":
        statements.append("select n, list(n, unit, pad from Ledger where part = $part order by n) as ledger from Clock")
        given["part"] = read[1]
    else:
        _, steps, start = read
        what, where = ("hops", "reachable(Tie)") if steps == "reachable" else ("list(value from edges) as v, sum(cost from edges) as c", f"paths(Tie, {steps})")
        statements.append(f"select one(Clock where n >= 0).n as n, end.name as z, {what}, sum(cost from Tie) as total, {TIES} from {where} where start.name = $start")
        given["start"] = start
    return ";\n".join(statements), given


# The model. A state is never changed once it's made: whatever changes gets a new copy of its table, and the rest is shared.
State = collections.namedtuple("State", "parents Child Loose Strict ties default gone")
# parents: name -> {field: value}. Kids: name -> (size, parent). ties: value -> (cost, origin, destination). `default` is what `extra`
# starts as, or none if there's no such field. `gone` counts the rows that a delete took along.
EMPTY = State({}, {}, {}, {}, {}, None, 0)


class No(Exception):
    """The model refuses this, with this code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def without(table, *names):
    return {k: v for k, v in table.items() if k not in names}


def add_parent(s, name, red, blue):
    if name in s.parents:
        raise No("unique_clash")
    extra = {} if s.default is None else {"extra": s.default}
    return s._replace(parents={**s.parents, name: {"red": red, "blue": blue, **extra}}), 1


def add_kid(s, table, name, size, parent):
    kids = getattr(s, table)
    if parent is not None and parent not in s.parents:
        raise No("not_one")
    if name in kids:
        raise No("unique_clash")
    return s._replace(**{table: {**kids, name: (size, parent)}}), 1


def add_tie(s, value, cost, a, b):
    if a not in s.parents or b not in s.parents:
        raise No("not_one")
    return s._replace(ties={**s.ties, value: (cost, a, b)}), 1


def delete_parent(s, name):
    if name not in s.parents:
        return s, 0
    if any(parent == name for _, parent in s.Strict.values()):
        raise No("delete_blocked")
    child = {k: v for k, v in s.Child.items() if v[1] != name}
    ties = {k: v for k, v in s.ties.items() if name not in v[1:]}
    loose = {k: (size, None if parent == name else parent) for k, (size, parent) in s.Loose.items()}
    gone = s.gone + len(s.Child) - len(child) + len(s.ties) - len(ties)
    return s._replace(parents=without(s.parents, name), Child=child, ties=ties, Loose=loose, gone=gone), 1


def delete_one_parent(s, name):
    if name not in s.parents:
        raise No("not_one")
    return delete_parent(s, name)


def delete_kid(s, table, name):
    kids = getattr(s, table)
    return s._replace(**{table: without(kids, name)}), int(name in kids)


def move(s, table, name, parent):
    kids = getattr(s, table)
    if name not in kids or parent not in s.parents:
        raise No("not_one")
    return s._replace(**{table: {**kids, name: (kids[name][0], parent)}}), 1


def let_go(s, name):
    if name not in s.Loose:
        return s, 0
    return s._replace(Loose={**s.Loose, name: (s.Loose[name][0], None)}), 1


def make_dearer(s, name, by):
    hit = {k: (cost + by, a, b) for k, (cost, a, b) in s.ties.items() if a == name}
    return s._replace(ties={**s.ties, **hit}), len(hit)


def untie(s, name):
    hit = [k for k, (_, a, _) in s.ties.items() if a == name]
    return s._replace(ties=without(s.ties, *hit)), len(hit)


def paint(s, field, name, by):
    if name not in s.parents:
        return s, 0
    row = s.parents[name]
    return s._replace(parents={**s.parents, name: {**row, field: row[field] + by}}), 1


def set_extra(s, name, to):
    if s.default is None:
        raise No("unknown_field")
    return (s._replace(parents={**s.parents, name: {**s.parents[name], "extra": to}}), 1) if name in s.parents else (s, 0)


def swap(s):
    return s._replace(parents={name: {**row, "red": row["blue"], "blue": row["red"]} for name, row in s.parents.items()}), 0


def add_extra(s, default):
    if s.default is not None:
        raise No("field_taken")
    return s._replace(parents={name: {**row, "extra": default} for name, row in s.parents.items()}, default=default), 0


def drop_extra(s):
    if s.default is None:
        raise No("unknown_field")
    return s._replace(parents={name: without(row, "extra") for name, row in s.parents.items()}, default=None), 0


DO = {"parent": add_parent, "kid": add_kid, "tie": add_tie, "delete parent": delete_parent, "delete one parent": delete_one_parent, "delete kid": delete_kid, "move": move, "let go": let_go,
      "dearer": make_dearer, "untie": untie, "paint": paint, "set extra": set_extra, "swap": swap, "add extra": add_extra, "drop extra": drop_extra}


def after(state, wants):
    """The state once this has been done, and how many rows it changed itself. Raises No if it would be refused.

    Names are looked at first, before anything runs. A clash or a blocked delete is only looked at once the last statement has run, so
    reading through a row that's gone comes before those. conformance/readings.md has both, as `row-gone` and `blocked-at-end`."""
    changed, late = 2 if wants.get("do") else 0, None  # the clock and the ledger
    check_names(state, wants)
    for what, *words in wants.get("do", ()):
        try:
            state, n = DO[what](state, *words)
            changed += n
        except No as no:
            if no.code not in ("unique_clash", "delete_blocked"):
                raise
            late = late or no
    if late:
        raise No("missing_row") if late.code == "delete_blocked" and wants["read"][0] == "tables" else late
    return state, changed


def check_names(state, wants):
    """Whether every field that a request names is there when its turn comes."""
    is_there = state.default is not None
    for what, *_ in wants.get("do", ()):
        if what == "add extra" and is_there:
            raise No("field_taken")
        if what in ("drop extra", "set extra") and not is_there:
            raise No("unknown_field")
        is_there = {"add extra": True, "drop extra": False}.get(what, is_there)
    if wants["read"] == ["tables", True] and not is_there:
        raise No("unknown_field")


def look(state, n, read):
    """The rows that this read gives after ticket n. Raises No if it would be refused. A walk's rows come in any order, so they're sorted
    here and in `compare`."""
    check_names(state, {"read": read})
    if read[0] == "n":
        return [[n]]
    ties = [[value, *tie] for value, tie in sorted(state.ties.items())]
    if read[0] == "tables":
        fields = ("red", "blue", "extra")[: 2 + read[1]]
        return [[n, [[name, *(row[f] for f in fields)] for name, row in sorted(state.parents.items())],
                 *([[name, *kid] for name, kid in sorted(getattr(state, table).items())] for table in KIDS), ties]]
    if read[0] == "ends":
        ends = [[name, *(sorted(k for k, (_, parent) in getattr(state, table).items() if parent == name) for table in KIDS),
                 [t[0] for t in ties if t[2] == name], [t[0] for t in ties if t[3] == name]] for name in sorted(state.parents)]
        return [[n, ends, len(state.Child), sum(size for size, _ in state.Child.values()), sum(parent is None for _, parent in state.Loose.values()), sum(t[1] for t in ties),
                 max(state.ties, default=None)]]
    _, steps, start = read
    beside = [sum(t[1] for t in ties), ties]
    if steps == "reachable":
        hops, line = {}, collections.deque([(start, 0)])
        while line:
            at, far = line.popleft()
            for _, _, a, b in ties:
                if a == at and b not in hops:
                    hops[b] = far + 1
                    line.append((b, far + 1))
        rows = [[n, z, far, *beside] for z, far in hops.items()]
    elif steps == 1:
        rows = [[n, b, [value], cost, *beside] for value, cost, a, b in ties if a == start]
    else:
        rows = [[n, y[3], [x[0], y[0]], x[1] + y[1], *beside] for x in ties for y in ties if x[2] == start and y[2] == x[3] and x is not y]
    return sorted(rows)


class Ledger:
    """What the clients of this workload choose from, together."""

    structure = STRUCTURE

    def __init__(self):
        self.lock, self.value = threading.Lock(), 0

    def set_up(self):
        return [{"do": [["parent", name, name, 10 * name]], "read": ["n"]} for name in range(1, PARENTS)]

    def is_there(self, wants):
        pass

    def tie(self, rng):
        with self.lock:
            self.value += 1
            return ["tie", self.value, rng.randint(1, 99), rng.randint(1, PARENTS), rng.randint(1, PARENTS)]

    def change(self, rng):
        p, table = rng.randint(1, PARENTS), rng.choice(("Child", "Child", "Child", "Loose", "Loose", "Strict"))
        kid = rng.randint(1, KIDS[table])
        return rng.choices((
            lambda: ["parent", p, rng.randint(1, 99), rng.randint(1, 99)], lambda: ["kid", table, kid, rng.randint(1, 99), None if table == "Loose" and rng.random() < 0.2 else p],
            lambda: self.tie(rng), lambda: [rng.choice(("delete parent", "delete one parent")), p], lambda: ["delete kid", rng.choice(("Strict", table)), kid],
            lambda: ["move", table, kid, p], lambda: ["let go", rng.randint(1, KIDS["Loose"])], lambda: ["dearer", p, rng.randint(1, 9)], lambda: ["untie", p],
            lambda: ["paint", rng.choice(("red", "blue")), p, rng.randint(1, 9)], lambda: ["set extra", p, rng.randint(1, 99)], lambda: ["swap"],
            lambda: ["add extra", rng.randint(1, 99)], lambda: ["drop extra"]), (16, 20, 16, 10, 8, 8, 3, 6, 2, 6, 3, 3, 2, 2))[0]()

    def read(self, rng, is_write):
        kind = rng.random()
        if not is_write and kind < 0.05:
            return ["pads", rng.randrange(PARTS)]
        if is_write and kind < 0.4:
            return ["n"]
        if kind < 0.6:
            return ["tables", rng.random() < 0.15]
        return ["ends"] if kind < 0.8 else ["walk", rng.choice((1, 2, "reachable")), rng.randint(1, PARENTS)]

    def choose(self, rng):
        if rng.random() < 0.4:
            return {"read": self.read(rng, False)}
        do = [self.change(rng)]
        # A second change that can't be refused, so it's always clear what a refusal was for.
        if rng.random() < 0.25 and do[0][0] not in RESTRUCTURES:
            do.append(rng.choice((["dearer", rng.randint(1, PARENTS), 1], ["paint", "red", rng.randint(1, PARENTS), 1])))
        return {"do": do, "read": self.read(rng, True)}

    def other_contents(self, wants, rng):
        return {"do": [self.tie(rng) if rng.random() < 0.5 else self.change(rng)], "read": wants["read"]}

    def last_reads(self):
        """The ledger is last, so it has everything that any other read saw."""
        walks = [["walk", steps, name] for steps in (1, 2, "reachable") for name in range(1, PARENTS + 1)]
        return [{"read": read} for read in (["tables", False], ["ends"], *walks, *(["pads", part] for part in range(PARTS)), ["ledger"])]

    @staticmethod
    def is_write(wants):
        return bool(wants.get("do"))


CODES = {"parent": {"unique_clash"}, "kid": {"unique_clash", "not_one"}, "tie": {"not_one"}, "delete parent": {"delete_blocked"}, "delete one parent": {"delete_blocked", "not_one"}, "move": {"not_one"},
         "set extra": {"unknown_field"}, "drop extra": {"unknown_field"}, "add extra": {"field_taken"}}


def may_be_refused_with(wants):
    codes = {"unknown_field"} if wants["read"] == ["tables", True] else set()
    if wants.get("do"):
        codes.add("structure_changed")  # `in_time` checks that it did.
    if wants["read"][0] == "tables" and any("delete" in what and "parent" in what for what, *_ in wants.get("do", ())):
        codes.add("missing_row")
    return codes.union(*(CODES.get(what, ()) for what, *_ in wants.get("do", ())))


class Replay:
    def __init__(self, history, units, found):
        self.history, self.units, self.found = history, units, found
        self.tickets, self.states = {}, [EMPTY]  # a unit's number -> its ticket, and the state after each ticket
        self.order = [None]  # the unit of each ticket
        self.compared = 0

    def wrong(self, verdict, kind, words, *units):
        self.found.problem(verdict, kind, "\n         ".join([words, *(f"{self.history.about(u)}\n           {self.told(u)}" for u in units)]))

    def told(self, unit):
        return f"it got {unit.answer[-1500:]}" if unit.answer else f"it got {json.dumps(unit.error)}" if unit.error else "it got no answer"

    def read_ledger(self):
        """Sorts out who has which ticket. Gives back whether there's an order to replay."""
        looks = [u for u in self.units.values() if u.state == "happened" and u.wants["read"] == ["ledger"]]
        if not looks:
            self.found.problem(WRONG, "nobody looked at the ledger", "The last unit of a run does, and that one isn't here.")
            return False
        last = max(looks, key=lambda u: u.sent)
        ((n, entries),) = json.loads(last.answer)["rows"]
        is_good = True

        def bad(verdict, kind, words, *units):
            nonlocal is_good
            is_good = False
            self.wrong(verdict, kind, words, *units)

        numbers = [number for number, _ in entries]
        if numbers != list(range(1, n + 1)):
            odd = next((i for i, (x, y) in enumerate(zip(numbers, range(1, n + 1)), 1) if x != y), min(len(numbers), n) + 1)
            bad(NO_ORDER, "the ledger doesn't run from 1 to the clock", f"The clock says {n}, there are {len(numbers)} tickets, and the first odd one is number {odd}: {entries[max(0, odd - 4):odd + 3]}.")
        those = collections.defaultdict(list)
        for number, unit in entries:
            those[unit].append(number)
        for number, tickets in those.items():
            unit = self.units.get(number)
            if unit is None or not unit.wants.get("do"):
                bad(WRONG, "a value that nobody sent", f"The ledger has tickets {tickets} for unit {number}, and it's not one that writes.")
                continue
            if len(tickets) > 1:
                bad(WRONG, "a write happened twice", f"The ledger has tickets {tickets} for one unit.", unit)
            if unit.state == "refused":
                bad(WRONG, "a write that didn't happen was seen", f"The ledger has ticket {tickets[0]} for it.", unit)
            elif unit.state == "unknown":
                unit.state, unit.was_seen = "happened", True
            self.tickets[number] = tickets[0]
        told = {}
        for unit in self.units.values():
            if unit.state != "happened" or not unit.wants.get("do") or unit.answer is None:
                continue
            rows = json.loads(unit.answer)["rows"]
            mine = rows[0][0] if rows else None
            if mine in told:
                bad(NO_ORDER, "two writes got the same ticket", f"Both were told {mine}.", told[mine], unit)
            elif mine is not None:
                told[mine] = unit
            if unit.number not in self.tickets:
                bad(NOT_IN_TIME if mine is None or mine > n else NO_ORDER, "a saved write is gone", f"It was told ticket {mine}, and the ledger, up to {n}, doesn't have it.", unit)
            elif mine is not None and mine != self.tickets[unit.number]:
                bad(NO_ORDER, "a write was told another ticket than it has", f"It was told {mine}, and it has {self.tickets[unit.number]}.", unit)
        if is_good:
            self.order += [self.units[unit] for _, unit in entries]
        return is_good

    def replay(self):
        """Does every write again, in the order of the tickets."""
        for ticket, unit in enumerate(self.order[1:], 1):
            try:
                state, changed = after(self.states[-1], unit.wants)
                self.states.append(state)
                if unit.answer is not None:
                    self.compare(unit, ticket, changed)
            except No as no:
                self.wrong(NO_ORDER, "a write went ahead that had to be refused", f"After ticket {ticket - 1} it had to get {no.code}. Nothing after it was compared.\n         {self.near(ticket - 1)}", unit)
                return False
        return True

    def compare(self, unit, n, changed):
        """Whether an answer is what the model gives after ticket n."""
        self.compared += 1
        answer = json.loads(unit.answer)
        try:
            if unit.wants["read"][0] == "pads":
                wanted = [[n, [[i, u.number, pad_of(u.number, BIG)] for i, u in enumerate(self.order[1 : n + 1], 1) if u.number % PARTS == unit.wants["read"][1]]]]
            else:
                wanted = look(self.states[n], n, unit.wants["read"])
        except No as no:
            return self.wrong(NO_ORDER, "a read went ahead that had to be refused", f"After ticket {n} it had to get {no.code}.\n         {self.near(n)}", unit)
        got = sorted(answer["rows"]) if unit.wants["read"][0] == "walk" else answer["rows"]
        if got != wanted:
            self.wrong(NO_ORDER, "an answer doesn't match the state it's about", f"After ticket {n} it had to be {json.dumps(wanted)[:1500]}\n         {self.near(n)}", unit)
        elif answer["changed"] != changed:
            self.wrong(WRONG, "the number of changed rows is wrong", f"It changed {changed}.", unit)

    def near(self, n):
        """The last few writes, because one of them is what an answer that's wrong is about."""
        return "The last tickets before that: " + "; ".join(f"{i} unit {self.order[i].number} {json.dumps(self.order[i].wants['do'])}" for i in range(max(1, n - 5), n + 1))

    def fits(self, unit, n):
        """Whether what a unit was told fits the state after ticket n. It's a refusal, or an answer with no rows."""
        try:
            state, _ = after(self.states[n], unit.wants)
            rows = look(state, n + bool(unit.wants.get("do")), unit.wants["read"])
        except No as no:
            return unit.state == "refused" and unit.error["code"] == no.code
        return unit.state == "happened" and rows == []

    def in_time(self):
        """Goes through the run from its start to its end, and gives everything a place in the order that fits what ended before it began.

        A write's place is its ticket. A read after ticket n is at n + 0.5. What says no ticket gets the first place that fits it, so
        that there's as much room as there can be for what comes later."""
        last, events, fixed = len(self.states) - 1, [], {}
        for unit in self.units.values():
            if unit.state == "happened" and unit.wants.get("do"):
                if unit.number in self.tickets:
                    fixed[unit.number] = self.tickets[unit.number]
                else:
                    continue
            elif unit.state == "happened" and unit.answer is not None:
                rows = json.loads(unit.answer)["rows"]
                if rows:
                    n = rows[0][0]
                    if not 0 <= n <= last:
                        self.wrong(NOT_IN_TIME, "a write that was seen is gone", f"It saw ticket {n}, and the ledger ends at {last}.", unit)
                        continue
                    if unit.wants["read"] != ["ledger"]:
                        self.compare(unit, n, 0)
                    fixed[unit.number] = n + 0.5
            elif not (unit.state == "refused" and unit.error and unit.error["code"] not in HEALTHY | {"write_id_reused"}):
                continue
            events.append((unit.sent, 0, unit.number, unit))
            if unit.ended != NEVER:
                events.append((unit.ended, 1, unit.number, unit))
        furthest, who, newest, low = 0, None, 0, {}
        for _, is_end, number, unit in sorted(events, key=lambda e: e[:3]):
            place = fixed.get(number)
            if not is_end:
                low[number] = furthest, who
                newest = max(newest, place or 0) if unit.wants.get("do") else newest
                if place is not None and place < furthest:
                    self.wrong(NOT_IN_TIME, "a saved write is missing from what was read later" if place % 1 else "a write came before something that had ended",
                               f"The second was sent after the first was over, and its place is {place}, before {furthest}. Places with .5 are reads after that ticket.", who, unit)
                continue
            if unit.error and unit.error["code"] == "structure_changed":
                # The server gives up on a write once the structure has changed under it a few times in a row, and says so.
                during = [n for n in range(int(low[number][0]) + 1, int(newest) + 1) if any(what in RESTRUCTURES for what, *_ in self.order[n].wants["do"])]
                if len(during) < 2:
                    self.wrong(WRONG, "the structure didn't keep changing", f"It ran after ticket {int(low[number][0])} and no later than {newest}, and the structure changed at {during}.", unit)
                continue
            if place is None:
                self.found.counts["answers that say no ticket"] += 1
                place = self.find_place(unit, *low[number], int(newest))
                if place is None:
                    continue
            if place > furthest:
                furthest, who = place, unit

    def find_place(self, unit, furthest, who, newest):
        first = int(furthest)
        for n in range(first, min(newest, len(self.states) - 1) + 1):
            if self.fits(unit, n):
                return n + 0.5
        if len(self.found.problems) < 50 and any(self.fits(unit, n) for n in range(len(self.states))):
            fits = [n for n in range(len(self.states)) if self.fits(unit, n)]
            self.wrong(NOT_IN_TIME, "an answer fits only another time", f"It fits after tickets {fits[:10]}, and it ran after {first} and no later than {newest}.", *([who] if who else []), unit)
        else:
            self.wrong(NO_ORDER, "an answer fits no state at all", f"It ran after ticket {first} and no later than {newest}.\n         {self.near(min(newest, len(self.states) - 1))}", unit)
        return None


def check(history, units, found):
    replay = Replay(history, units, found)
    if replay.read_ledger() and replay.replay():
        replay.in_time()
    c = found.counts
    c["tickets"], c["answers that match the model"] = len(replay.order) - 1, replay.compared
    c["rows that went with their parent"] = replay.states[-1].gone
    c["changes to the structure"] = sum(any(what in RESTRUCTURES for what, *_ in u.wants["do"]) for u in replay.order[1:])
    c["walks"] = sum(u.state == "happened" and u.wants["read"][0] == "walk" for u in units.values())
