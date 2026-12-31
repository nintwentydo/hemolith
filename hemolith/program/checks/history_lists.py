"""Workload 1: lists that only grow, and what a history of them has to look like.

A list is rows with a place in it. Each link is one row that goes in two lists: what left `origin`, and what came to `destination`. So a
read says exactly which writes it had seen, and one write that's seen in one list and missing from another can't hide.

Lists come in groups of four, and links stay inside a group, or pack. That keeps a walk small enough to work out again here. In a group, two lists
take the next place from a counter that's raised in the same request, and two count the links that are there. A few groups are busy at a
time. Once a group is full, nobody writes to it any more.

What's compared, for each answer and between them:

  1. Inside one answer: places run 1 to n, the counters match, every value was sent with that list and cost, a write's own links come
     last, and the table, both ends, the walk and the totals agree.
  2. Of any two reads of a list, one is a beginning of the other.
  3. Nobody saw anything of a write that didn't happen.
  4. Whoever added an entry comes before whoever added the next one and before everyone who saw it, and after everyone who didn't. Whoever
     got a name comes before everyone it was refused to.
  5. Those rules don't go round in a circle, first without real time and then with it.
"""

import collections
import copy
import json
import threading

from history_order import AFTER, MISSED, NO_ORDER, NOT_IN_TIME, SAW, WRONG, Order, LOST, broken_shape, open_answer, pad_of

STRUCTURE = """
create table List (k int unique, gone int, came int);
create table Link (value int, origin references List inverse departures, destination references List inverse arrivals,
  gone_at int, came_at int, cost int, pack int, pad text, from origin to destination);
create index on Link (pack);
create table Name (name int unique, value int)
"""
MEMBERS = (0, 1, 2, 3)  # The last digit of a list's number. The first two raise a counter, and the others count.
COUNTING = (2, 3, 4, 5)
FULL = 80  # links in a group, so about 40 entries for each list, half of them at each end
BUSY = 2  # groups that are written to at once
READY = 4  # empty groups that wait for their turn

ENDS = "list(value, gone_at, cost from departures order by gone_at, value) as d, list(value, came_at, cost from arrivals order by came_at, value) as a"
# A group's links, by an index and by looking at every link there is.
BY_INDEX, BY_TABLE = "Link where pack = $pack", "Link where origin.k >= $lo and origin.k < $hi"
LISTS = ("list(k, gone, came, list(value, gone_at, cost from departures order by gone_at, value), list(value, came_at, cost from arrivals order by came_at, value)"
         " from List where k >= $lo and k < $hi order by k) as lists")


# What a run of 20 seconds or more has to have at least, or it shows nothing.
NEEDS = {"units that happened": 300, "units that overlapped an earlier one": 100, "repeats that got the first answer again": 20, "refused with write_id_reused": 5,
         "claims refused": 10, "links added": 200, "walks": 20, "tries with no whole answer": 10, "last looks at everything": 1}


def raises(k):
    return k % 10 < 2


def append(i, a, b):
    """The statements that put link `i` of a request from list a to list b."""
    before, places = [], []
    for k, side, name, end in ((a, "gone", f"$a{i}", "origin"), (b, "came", f"$b{i}", "destination")):
        if raises(k):
            before.append(f"update List set {side} = {side} + 1 where k = {name}")
            places.append(f"one(List where k = {name}).{side}")
        else:
            places.append(f"count(Link where pack = $p{i} and {end}.k = {name}) + 1")
    return [*before, f"insert into Link set value = $v{i}, origin = one(List where k = $a{i}), destination = one(List where k = $b{i}), "
                     f"gone_at = {places[0]}, came_at = {places[1]}, cost = $c{i}, pack = $p{i}, pad = $t{i}"]


def write_query(wants, _unit):
    """The request for what a client wants, as (query, parameters)."""
    if "make" in wants:
        return ";\n".join(f"insert into List set k = {wants['make'] * 10 + i}, gone = 0, came = 0" for i in wants["members"]) + ";\nselect k from List where k = $k", {"k": wants["make"] * 10 + wants["members"][0]}
    statements, given = [], {}
    if wants.get("claim"):
        given["name"], given["holder"] = wants["claim"]
        statements.append("insert into Name set name = $name, value = $holder")
    for i, (value, a, b, cost) in enumerate(wants.get("links", ())):
        statements += append(i, a, b)
        given.update({f"v{i}": value, f"a{i}": a, f"b{i}": b, f"c{i}": cost, f"p{i}": a // 10, f"t{i}": pad_of(value)})
    read = wants["read"]
    if "lists" in read:
        columns = f"k, gone, came, {ENDS}"
        if read["names"]:
            columns += ", list(name, value from Name where " + " or ".join(f"name = $n{i}" for i in range(len(read["names"]))) + " order by name) as names"
            given.update({f"n{i}": n for i, n in enumerate(read["names"])})
        statements.append(f"select {columns} from List where " + " or ".join(f"k = $k{i}" for i in range(len(read["lists"]))) + " order by k")
        given.update({f"k{i}": k for i, k in enumerate(read["lists"])})
    elif "group" in read:
        given.update(lo=read["group"] * 10, hi=read["group"] * 10 + 10, **({} if read["table"] else {"pack": read["group"]}))
        where = BY_TABLE if read["table"] else BY_INDEX
        beside = f"sum(cost from {where}) as total, list(value, origin.k, destination.k, gone_at, came_at, cost{', pad' * read.get('pads', False)} from {where} order by value) as links, {LISTS}"
        if read["walk"] is None:
            statements.append(f"select {beside} from List where k = $from")
        elif read["walk"] == "reachable":
            statements.append(f"select end.k as z, hops, {beside} from reachable(Link) where start.k = $from")
        else:
            statements.append(f"select list(value from edges) as v, sum(cost from edges) as c, end.k as z, {beside} from paths(Link, {read['walk']}) where start.k = $from")
        given["from"] = read["from"]
    elif "every_name" in read:
        statements.append("select name, value from Name order by name")
    else:
        statements.append("select count(*) as n, sum(cost) as total from Link")
    return ";\n".join(statements), given


class Lists:
    """What the clients of this workload choose from, together."""

    structure = STRUCTURE

    def __init__(self, members=MEMBERS, walks=True):
        self.lock, self.members, self.walks = threading.Lock(), members, walks
        self.value = self.name = self.claims = self.groups = 0
        self.links = collections.Counter()
        self.busy, self.ready, self.made = [], [], []

    def next_value(self):
        self.value += 1
        return self.value

    def set_up(self):
        """What has to be there before the clients begin. The groups are made by ordinary units, as they are later on."""
        with self.lock:
            return [self.make() for _ in range(BUSY + READY)]

    def make(self):
        self.groups += 1
        return {"make": self.groups, "members": list(self.members)}

    def is_there(self, wants):
        """Called once a unit surely happened."""
        if "make" in wants:
            with self.lock:
                self.made.append(wants["make"])
                (self.busy if len(self.busy) < BUSY else self.ready).append(wants["make"])

    def choose(self, rng):
        """What a client wants next. Everything about it is in here, so that a history can be checked with nothing else."""
        with self.lock:
            for i, group in enumerate(self.busy):
                if self.links[group] >= FULL and self.ready:
                    self.busy[i] = self.ready.pop(0)
                    return self.make()
            kind = rng.random()
            group = rng.choice(self.busy)
            # A client sometimes looks at a list that nobody writes to any more, because old entries can go missing too.
            old = rng.choice(self.made)
            if kind < 0.02 and self.walks:
                # The big rows are read from groups that nobody writes to any more, because those are the likeliest to have left the cache.
                return {"read": {"group": old, "walk": None, "from": old * 10 + self.members[0], "table": False, "pads": True}}
            if kind < 0.15 and self.walks:
                walk = rng.choice((1, "reachable", None) if self.links[group] > 24 else (1, 2, 2, "reachable", None))
                return {"read": {"group": group, "walk": walk, "from": group * 10 + rng.choice(self.members), "table": rng.random() < 0.1}}
            there = [g * 10 + i for g in self.busy for i in self.members]
            read = {"lists": sorted(rng.sample(there, rng.randint(1, 4))), "names": []}
            if rng.random() < 0.3:
                read["names"] = sorted({max(1, self.name - rng.randrange(3)), max(1, self.name)})
            if kind < 0.45:
                if rng.random() < 0.1:
                    read["lists"] = sorted({*read["lists"][:3], old * 10 + rng.choice(self.members)})
                return {"read": read}
            wants = {"links": [], "read": read}
            if kind < 0.6:
                if self.claims % 5 == 0:
                    self.name += 1
                self.claims += 1
                wants["claim"] = [self.name, self.next_value()]
            for _ in range(rng.choice((0, 1, 2) if "claim" in wants else (1, 1, 1, 2, 2, 3, 4))):
                group = rng.choice(self.busy)
                self.links[group] += 1
                wants["links"].append([self.next_value(), group * 10 + rng.choice(self.members), group * 10 + rng.choice(self.members), rng.randint(1, 99)])
            if rng.random() < 0.7 and wants["links"]:  # Usually it reads what it wrote to, and something else too.
                own = [k for _, a, b, _ in wants["links"] for k in (a, b)]
                read["lists"] = sorted(set(own[:3] + read["lists"][:1]))
            return wants

    def other_contents(self, wants, rng):
        """The same kind of write with other values, to send under a write ID that's been used."""
        with self.lock:
            other = {**wants, "links": [[self.next_value(), a, b, rng.randint(1, 99)] for _, a, b, _ in wants.get("links", ())]}
            if wants.get("claim"):
                other["claim"] = [wants["claim"][0], self.next_value()]
            for _, a, _, _ in other["links"]:
                self.links[a // 10] += 1
            return other

    def last_reads(self):
        """Everything that's there, for the end."""
        with self.lock:
            return [{"read": {"group": g, "walk": None, "from": g * 10 + self.members[0], "table": True, "pads": self.walks}} for g in sorted(self.made)] + [{"read": {"every_name": True}}, {"read": {"count": True}}]

    @staticmethod
    def is_write(wants):
        return bool("make" in wants or wants.get("links") or wants.get("claim"))


def worth(wants):
    """What this adds to what a run needs, once it has happened."""
    return {"links added": len(wants.get("links", ())), "walks": int(wants.get("read", {}).get("walk") is not None)}


def may_be_refused_with(wants):
    return {"unique_clash"} if wants.get("claim") else set()


def rows_changed(wants):
    """How many rows this changes: those it puts in, and the counters it raises."""
    return len(wants.get("members", ())) + bool(wants.get("claim")) + sum(1 + raises(a) + raises(b) for _, a, b, _ in wants.get("links", ()))


class Reads:
    """Everything that the units saw, sorted by what they looked at."""

    def __init__(self, history, units, found):
        self.history, self.units, self.found = history, units, found
        self.sent, self.claimed = {}, {}  # a value -> (its unit, from, to, cost), and a claim's value -> (its unit, name)
        self.of_list = collections.defaultdict(list)  # (list, side) -> [(unit, entries)]
        self.holders = collections.defaultdict(list)  # a name -> [(unit, the value it saw, or none)]
        self.made = {}  # a group -> the lists it was made with
        self.nothing = []  # the units that walked two steps and got nowhere
        self.added = collections.defaultdict(list)  # (list, side) -> the values that units meant to add
        self.last_total = None
        for unit in units.values():
            if "make" in unit.wants and unit.state == "happened":
                self.made[unit.wants["make"]] = [unit.wants["make"] * 10 + i for i in unit.wants["members"]]
            for value, a, b, cost in unit.wants.get("links", ()):
                self.sent[value] = (unit, a, b, cost)
                self.added[a, "gone"].append(value)
                self.added[b, "came"].append(value)
            if unit.wants.get("claim"):
                name, value = unit.wants["claim"]
                self.claimed[value] = (unit, name)

    def wrong(self, unit, kind, text, verdict=WRONG):
        self.found.problem(verdict, kind, f"{text}\n         {self.history.about(unit)}\n         It saw: {(unit.answer or '')[:1500]}")

    def take(self, unit):
        """Takes one whole answer apart, and checks what it says about itself."""
        rows, read = unit.rows, unit.wants.get("read")
        if unit.changed != rows_changed(unit.wants):
            self.wrong(unit, "the number of changed rows is wrong", f"It changed {rows_changed(unit.wants)}.")
        if read is None:
            if rows != [[unit.wants["make"] * 10 + unit.wants["members"][0]]]:
                self.wrong(unit, "a write didn't see what it did itself", "It made these lists.")
        elif "lists" in read:
            if [row[0] for row in rows] != read["lists"]:
                self.wrong(unit, "a list that was there isn't", f"It asked for lists {read['lists']} and got {[row[0] for row in rows]}.")
            for k, gone, came, d, a, *names in rows:
                self.take_list(unit, k, gone, came, d, a)
            if rows and read["names"]:
                there = dict(rows[0][5])
                if any(row[5] != rows[0][5] for row in rows) or len(there) != len(rows[0][5]):
                    self.wrong(unit, "one answer doesn't agree with itself", "Every row lists the same names, and they aren't the same.")
                if not there.keys() <= set(read["names"]):
                    self.wrong(unit, "a name that nobody asked for", f"It asked for {read['names']} and got {there}.")
                name, value = unit.wants.get("claim") or (None, None)
                if name in read["names"] and there.get(name) != value:
                    self.wrong(unit, "a write didn't see what it did itself", f"It put {value} in the name {name}, and it saw {there.get(name)}.")
                for name in read["names"]:
                    self.holders[name].append((unit, there.get(name)))
        elif "group" in read:
            self.take_group(unit, read, rows)
        elif "every_name" in read:
            if len({name for name, _ in rows}) != len(rows):
                self.wrong(unit, "a name is there twice", "Names are unique.")
            there = dict(rows)
            for name in {name for _, name in self.claimed.values()} | there.keys():
                self.holders[name].append((unit, there.get(name)))
        else:
            self.last_total = (unit, *rows[0])

    def take_list(self, unit, k, gone, came, d, a):
        if (gone, came) != ((len(d), len(a)) if raises(k) else (0, 0)):
            self.wrong(unit, "a counter doesn't match its list", f"List {k} says that {gone} left and {came} came, and it lists {len(d)} and {len(a)}.")
        self.of_list[k, "gone"].append((unit, d))
        self.of_list[k, "came"].append((unit, a))

    def take_group(self, unit, read, rows):
        if not rows:
            if read["walk"] is None:
                self.wrong(unit, "a list that was there isn't", f"List {read['from']} was made before this was sent.")
            elif read["walk"] == 2:  # It can end for want of either step. `check` looks at that once it knows which writes happened.
                self.nothing.append(unit)
            else:  # Nothing had left this list.
                self.of_list[read["from"], "gone"].append((unit, []))
            return
        total, links, lists = rows[0][-3:]
        if any(row[-3:] != rows[0][-3:] for row in rows):
            self.wrong(unit, "one answer doesn't agree with itself", "Every row says the same about the whole table, and they aren't the same.")
        ends = collections.defaultdict(list)
        if read.get("pads"):
            for value, *_, pad in links:
                if pad != pad_of(value):
                    self.wrong(unit, "a big row isn't as it was sent", f"{value} came with {len(pad or '')} bytes, {json.dumps(pad)[:100]}, and {len(pad_of(value))} were sent.")
        if any(x[0] >= y[0] for x, y in zip(links, links[1:])):
            self.wrong(unit, "rows aren't in the order that was asked for", f"It asked for links by their value, and got {[link[0] for link in links]}.")
        for value, a, b, gone_at, came_at, cost, *_ in links:
            ends[a, "gone"].append([value, gone_at, cost])
            ends[b, "came"].append([value, came_at, cost])
        for k, gone, came, d, a in lists:
            self.take_list(unit, k, gone, came, d, a)
            for side, there in (("gone", d), ("came", a)):
                table = sorted(ends.pop((k, side), []), key=lambda e: (e[1], e[0]))
                if table != there:
                    self.wrong(unit, "the table and its links don't agree in one answer", f"From the table, list {k} has {table} that {side}, and by its links it has {there}.")
        if [row[0] for row in lists] != self.made.get(read["group"]):
            self.wrong(unit, "a list that was there isn't", f"Group {read['group']} was made with lists {self.made.get(read['group'])}, and it got {[row[0] for row in lists]}.")
        if ends:
            self.wrong(unit, "the table and its links don't agree in one answer", f"The table has links of lists that aren't there: {sorted(ends)}.")
        if total != sum(link[5] for link in links):
            self.wrong(unit, "a total doesn't match its rows", f"The total is {total}, and the costs add up to {sum(link[5] for link in links)}.")
        if read["walk"] is not None:
            got = sorted(row[:-3] for row in rows)
            wanted = sorted(walk(links, read["from"], read["walk"]))
            if got != wanted:
                self.wrong(unit, "a walk doesn't match the links in the same answer", f"From list {read['from']}, it went {got}, and the links give {wanted}.")

    def look(self, key, entries):
        """What's wrong with one read of a list, as (kind, words), without comparing it with any other."""
        k, side = key
        wrong, seen = [], {}
        for i, (value, place, cost) in enumerate(entries):
            sent = self.sent.get(value)
            if sent is None:
                wrong.append(("a value that nobody sent", f"{value} is in list {k}."))
                continue
            unit, a, b, its_cost = sent
            if (a if side == "gone" else b) != k or cost != its_cost:
                wrong.append(("a value isn't as it was sent", f"{value} is in list {k} with cost {cost}, and it was sent from {a} to {b} with {its_cost}: {self.history.about(unit)}"))
            if unit.state == "refused":
                wrong.append(("a write that didn't happen was seen", f"{value} is in list {k}.\n         " + self.told(unit)))
            if value in seen:
                wrong.append(("a write happened twice", f"{value} is in list {k} twice, at places {seen[value]} and {place}: {self.history.about(unit)}"))
            seen[value] = place
            if place != i + 1:
                other = entries[i - 1] if i else None
                if other and other[1] == place and other[0] in self.sent and other[0] != value:
                    one = self.sent[other[0]][0]
                    wrong.append(("a lost update, where two writes took the same place", f"{other[0]} and {value} are both at place {place} of list {k}, so neither counted the other: "
                                  f"{self.history.about(one)}, and {self.history.about(unit)}"))
                else:
                    wrong.append(("a list has a gap", f"In list {k}, {value} is at place {place}, and it's number {i + 1} there."))
                break
        return wrong

    def told(self, unit):
        return self.history.about(unit) + (f". It was told: {json.dumps(unit.error)[:300]}" if unit.error else "")

    def agree(self):
        """Finds the longest good read of each list. Every other one has to be a beginning of it. Gives back the good ones."""
        good = {}
        for key, reads in self.of_list.items():
            last = {e[0] for e in max(reads, key=lambda r: r[0].sent)[1]}
            reads.sort(key=lambda r: -len(r[1]))
            longest, kept, last_wrong = None, [], None
            for unit, entries in reads:
                if longest is not None and longest[: len(entries)] == entries:
                    kept.append((unit, entries))
                    continue
                if entries == last_wrong:
                    continue  # The same again, from someone else.
                wrong = self.look(key, entries)
                for kind, words in wrong:
                    self.wrong(unit, kind, words, NO_ORDER if kind.startswith("a lost update") else WRONG)
                if wrong:
                    last_wrong = entries
                elif longest is None:
                    longest, longest_unit = entries, unit
                    kept.append((unit, entries))
                else:
                    i = next(i for i, (x, y) in enumerate(zip(longest, entries)) if x != y)
                    # Whichever of the two isn't in the last read of this list has gone, and the other one took its place.
                    gone = [self.sent[value][0] for value in (longest[i][0], entries[i][0]) if value not in last]
                    who = "a saved write" if any(writer.is_final for writer in gone) else "something that was seen"
                    kind = f"{who} is gone, and another took its place" if gone else "two reads of a list don't agree on what came first"
                    self.wrong(unit, kind,
                               f"At place {i + 1} of list {key[0]} ({key[1]}) it saw {entries[i]}, and {self.history.about(longest_unit)} saw {longest[i]}.", NO_ORDER)
            if longest is not None:
                good[key] = longest, kept
        return good

    def side_by_side(self, key, longest):
        """What one write put in a list is there together, in the order that it did it. If someone only saw the start of it, that's
        noticed as well, because the write then comes both before and after that read."""
        first = {}
        for i, (value, _, _) in enumerate(longest):
            first.setdefault(self.sent[value][0].number, i)
        for number, i in first.items():
            unit = self.units[number]
            if len(unit.wants["links"]) > 1:
                own = [value for value, a, b, _ in unit.wants["links"] if (a if key[1] == "gone" else b) == key[0]]
                there = [value for value, _, _ in longest if self.sent[value][0] is unit]
                if there != own[: len(there)] or there != [value for value, _, _ in longest[i : i + len(there)]]:
                    self.found.problem(WRONG, "one write's links aren't together in a list, in the order it added them",
                                       f"It added {own} to list {key[0]} ({key[1]}), which has {[e[0] for e in longest[i : i + len(there) + 2]]} there.\n         {self.history.about(unit)}")

    def two_steps(self, unit, last):
        """It found no way of two steps from a list. So there can't have been one: two links, one after the other, that had both surely been
        saved before it was sent. Such an answer shows nothing else, so only time can say that it's wrong. `last` has the last moment that
        each writer can have had."""
        def saved(value):
            writer = self.sent[value][0]
            return writer.state == "happened" and (writer.ended if writer.node is None else last[writer.node]) < unit.sent

        out = collections.defaultdict(list)
        for value, (_, a, b, _) in self.sent.items():
            if a // 10 == unit.wants["read"]["group"]:
                out[a].append((value, b))
        start = unit.wants["read"]["from"]
        ways = ((x, y) for x, b in out[start] if saved(x) for y, _ in out[b] if x != y and saved(y))
        if way := next(ways, None):
            self.wrong(unit, LOST, f"It walked two steps from list {start} and found no way, and {way[0]} and {way[1]} are one:\n         "
                       + "\n         ".join(self.history.about(self.sent[value][0]) for value in way), NOT_IN_TIME)

    def own_come_last(self, key, reads):
        for unit, entries in reads:
            links = unit.wants.get("links")
            if links:
                own = [value for value, a, b, _ in links if (a if key[1] == "gone" else b) == key[0]]
                if own and [e[0] for e in entries[-len(own):]] != own:
                    self.wrong(unit, "a write didn't see what it did itself", f"It added {own} to list {key[0]}, and they aren't the last ones there.")


def walk(links, start, steps):
    """What a walk from one list has to give, worked out from the links alone."""
    out = collections.defaultdict(list)
    for link in links:
        out[link[1]].append(link)
    if steps == "reachable":
        hops, line = {}, collections.deque([(start, 0)])
        while line:
            at, n = line.popleft()
            for link in out[at]:
                if link[2] not in hops:
                    hops[link[2]] = n + 1
                    line.append((link[2], n + 1))
        return [list(pair) for pair in hops.items()]
    if steps == 1:
        return [[[x[0]], x[5], x[2]] for x in out[start]]
    # A walk never uses a link twice, and it can pass the same list twice.
    return [[[x[0], y[0]], x[5] + y[5], y[2]] for x in out[start] for y in out[x[2]] if x is not y]


def check(history, units, found):
    reads = Reads(history, units, found)
    for unit in units.values():
        if unit.state == "happened" and open_answer(history, unit, found):
            try:
                reads.take(unit)
            except (ValueError, TypeError, IndexError, KeyError):
                broken_shape(history, unit, found)
    good = reads.agree()
    order = Order(history)
    # A value that anyone saw makes its unit one that happened, in every list it wrote to.
    for key, (longest, _) in good.items():
        reads.side_by_side(key, longest)
        for value, _, _ in longest:
            see(reads.sent[value][0])
    for name, saw in reads.holders.items():
        for unit, value in saw:
            if value is not None:
                claim = reads.claimed.get(value)
                if claim is None or claim[1] != name:
                    reads.wrong(unit, "a value that nobody sent", f"The name {name} has {value}.")
                elif claim[0].state == "refused":
                    reads.wrong(unit, "a write that didn't happen was seen", f"It has the name {name}: {reads.told(claim[0])}")
                else:
                    see(claim[0])
    # Whoever has a write ID or a name that someone was refused is one that happened too, and that can tell us about others.
    is_news = True
    while is_news:
        is_news = history.ids.settle(lambda unit: not unit.wants.get("claim"))
        for unit in list(holders_by_refusal(reads)):
            see(unit)
            is_news = True
    for key, (longest, those) in good.items():
        reads.own_come_last(key, those)
        list_edges(reads, order, key, longest, those)
    name_edges(reads, order)
    last = order.last_moments() if reads.nothing else None
    for unit in reads.nothing if last is not None else ():
        reads.two_steps(unit, last)
    if reads.last_total and not found.problems:  # Otherwise some lists have been left out already.
        unit, n, total = reads.last_total
        there = [value for (_, side), (longest, _) in good.items() if side == "gone" for value, _, _ in longest]
        if n != len(there) or total != sum(reads.sent[v][3] for v in there):
            reads.wrong(unit, "a total doesn't match its rows", f"At the end, the lists have {len(there)} links that cost {sum(reads.sent[v][3] for v in there)}.")
    order.judge(found)
    c = found.counts
    c["links added"] = sum(len(longest) for (_, side), (longest, _) in good.items() if side == "gone")
    c["reads of a list"] = sum(map(len, reads.of_list.values()))
    c["walks"] = sum(u.state == "happened" and u.wants.get("read", {}).get("walk") is not None for u in units.values())
    c["claims refused"] = sum(map(was_taken, units.values()))
    # Every name and every link, once nobody could write any more. Without that, two claims that nobody heard back from could both have
    # got the same name, and nobody would know which.
    over = max((u.ended for u in units.values() if u.state != "refused" and (u.wants.get("claim") or u.wants.get("links"))), default=0)
    last = [u.wants["read"] for u in units.values() if u.rows is not None and u.sent > over and "read" in u.wants]
    groups = {read["group"] for read in last if "group" in read and read["walk"] is None}
    c["last looks at everything"] = int(any("every_name" in read for read in last) and any("count" in read for read in last) and groups >= reads.made.keys())


def see(unit):
    unit.state, unit.was_seen = "happened", True


def holders_by_refusal(reads):
    """If a name was refused, someone had it. The same goes for a claim that ran, whatever came of it. When only one unknown unit can be that one, it happened."""
    claims = collections.defaultdict(list)
    for unit, name in reads.claimed.values():
        claims[name].append(unit)
    for those in claims.values():
        could = [unit for unit in those if unit.state != "refused"]
        if len(could) == 1 and could[0].state == "unknown" and any(was_taken(unit) or may_be_taken(unit) for unit in those):
            yield could[0]


def was_taken(unit):
    return unit.state == "refused" and bool(unit.error) and unit.error["code"] == "unique_clash"


def may_be_taken(unit):
    """It has its write ID, and nobody heard more. So it got its name, or that was taken."""
    return unit.state == "unknown" and unit.has_id


def someone_of(units, name):
    """Stands for whichever of these unknown units got a name."""
    someone = copy.copy(units[0])
    someone.number, someone.client, someone.node, someone.tries = " or ".join(str(u.number) for u in units), "unknown", None, [t for u in units for t in u.tries]
    someone.wants = {"claim": [name, "unknown"]}
    someone.set_windows([window for u in units for window in u.windows])
    return someone


def list_edges(reads, order, key, longest, those):
    where = f"{key[0]} ({key[1]})"
    writers = [reads.sent[value][0] for value, _, _ in longest]
    n = len(writers)
    for i in range(n - 1):
        if writers[i] is not writers[i + 1]:
            order.before(writers[i], writers[i + 1], AFTER, ("{a} put {} at place {} of list {}, and {b} put {} right after it", longest[i][0], i + 1, where, longest[i + 1][0]))
    there = {value for value, _, _ in longest}
    # These happened, and nobody who read this list ever saw them in it.
    missing = [value for value in reads.added[key] if value not in there and reads.sent[value][0].state == "happened"]
    for unit, entries in those:
        m = len(entries)
        if m and writers[m - 1] is not unit:
            order.before(writers[m - 1], unit, SAW, ("{b} saw {} at place {} of list {}, and {a} put it there", longest[m - 1][0], m, where))
        if m < n:
            order.before(unit, writers[m], MISSED, ("{a} saw {} entries in list {}, and {b} put {} after those", m, where, longest[m][0]))
        else:
            for value in missing:
                order.before(unit, reads.sent[value][0], MISSED, ("{a} saw {} entries in list {}, and {}, which {b} put there, isn't one of them", m, where, value))


def name_edges(reads, order):
    claims = collections.defaultdict(list)
    for value, (unit, name) in reads.claimed.items():
        claims[name].append((unit, value))
    for name, those in claims.items():
        winners = [unit for unit, _ in those if unit.state == "happened"]
        refused = [unit for unit, _ in those if was_taken(unit) or winners and may_be_taken(unit)]
        if len(winners) > 1:
            reads.found.problem(NO_ORDER, "two writes got the same name", f"The name {name} is unique:\n         " + "\n         ".join(reads.history.about(u) for u in winners))
            continue
        if not winners:
            unknown = [unit for unit, _ in those if unit.state == "unknown"]
            if refused and not unknown:
                reads.found.problem(NO_ORDER, "a name was refused, and nobody has it", f"The name {name}: {reads.told(refused[0])}")
            ran = list(filter(may_be_taken, unknown))
            if not (refused or ran) or not unknown:
                continue
            # One of these got it, or nobody would have been refused. Names never go away, so that one has a place in the order,
            # whichever it is.
            winners = [someone_of(unknown, name)]
            for unit in ran:
                winners[0].end_by(unit.ended)
        (winner,) = winners
        for unit in refused:
            order.before(winner, unit, SAW, ("{b} was refused the name {}, which {a} got", name))
        for unit, value in reads.holders[name]:
            if value is None:
                order.before(unit, winner, MISSED, ("{a} saw that nobody had the name {}, and {b} got it", name))
            else:
                order.before(winner, unit, SAW, ("{b} saw who has the name {}, and it's {a}", name))
