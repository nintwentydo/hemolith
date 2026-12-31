"""Random tables, and long random histories over them. Values come from small sets, so that rows clash and meet often."""
import random

from runner import DAY, key_length
from truth import LONGEST_KEY

TABLES = ["Red", "Blue", "Green", "Amber", "Violet", "Teal"]
VALUES = {
    "text": ["", "a", "b", "ab", "a\0", "a\0b", "é", "𝄞", "B", None],
    "boolean": ["true", "false", None],
    "bytes": ["", "00", "00ff", "ff", "0001", None],
    "json": ['{"a":1}', "[1,2]", '"x"', None],
    "int": ["-2", "-1", "0", "1", "2", str(2**63 - 1), str(-2**63), None],
    "float": ["0", "4609434218613702656", "13832806255468478464", "9094988221245539742", None],
    "date": ["-1", "0", "1", "20000", None],
    "time": ["0", "1", "86399999999", None],
    "timestamp": ["0", "-1", "1700000000000000", None],
}
DECIMALS = {0: ["0", "1", "-1", "100"], 1: ["0.0", "0.5", "-12.5"], 2: ["0.00", "1.50", "-1.50", "100.00", "99.99", "0.05", "2.00"]}
CHOICES = ["open", "paid", "sent", "lost"]

# How much a mixed request leans towards each structure change. The rest count 1.
LEANING = {"SetOnDelete": 7, "DropField": 5, "DropUnique": 6, "AddUnique": 4, "SetEnds": 4, "DropTable": 6, "CreateTable": 3, "SetType": 2}


class Histories:
    def __init__(self, rng, runner, mixed=False):
        """`mixed` is for histories where most requests change rows and the structure too. Their tables stay small, because a table has
        to be empty for some of those changes."""
        self.rng, self.runner, self.mixed, self.most_rows = rng, runner, mixed, 8 if mixed else 30
        self.next = 0
        self.promised = []      # rows that something points at before they're there: (label, table)
        self.write = 0
        self.cuts = random.Random(f"cuts {runner.seed}")    # on its own, so that it doesn't change the rest of a history

    @property
    def shape(self):
        return self.runner.truth.shape

    def label(self, letter="r"):
        self.next += 1
        return f"{letter}{self.next}"

    def chance(self, odds):
        return self.rng.random() < odds

    def do(self, event):
        """Does one event. Now and then it's told to give up partway, if it's one that can be."""
        name, *said = event
        if name in ("begin", "delete", "restructure", "finish") and self.runner.layer["gives_up"] and self.cuts.random() < 0.08:
            look = self.cuts.choice([1, 2] if name == "begin" else [1, 1, 2, 2, 3, 3, 4, 5, 6, 8, 11, 15])
            event = [name, {**(said[0] if said else {}), "cut": [look, self.cuts.choice(["flag", "time"])]}]
        return self.runner.do(event)

    # Tables

    def first_shape(self):
        """The changes that make a new set of tables."""
        rng, names = self.rng, self.rng.sample(TABLES, self.rng.randint(2 if self.mixed else 1, 4))
        changes = [self.new_table(name, names) for name in names]
        for name, fields in [(c["CreateTable"]["name"], c["CreateTable"]["fields"]) for c in changes]:
            seen = []
            for _ in range(rng.choice([0, 1, 2])):
                index = self.new_index(fields)
                if index and index not in seen:
                    seen.append(index)
                    changes.append({"CreateIndex": {"table": name, "fields": index}})
        return changes

    def new_table(self, name, names):
        rng = self.rng
        fields = [self.new_field(f"n{i}") for i in range(rng.randint(1, 3))]
        ends = None
        if self.chance(0.55):
            to = [rng.choice(names)]
            other = to if self.chance(0.7) else [rng.choice(names)]
            ends = {"first": "a", "second": "b", "both_ways": to == other and self.chance(0.7)}
            fields += [self.reference(n, [], targets=t, end=True) for n, t in (("a", to), ("b", other))]
        fields += [self.reference(f"r{i}", names) for i in range(rng.choice([0, 1, 1, 2]))]
        rng.shuffle(fields)
        uniques = []
        for _ in range(rng.choice([0, 1, 1, 2])):
            rule = self.some_fields(fields, ends)
            if rule and sorted(rule) not in [sorted(u) for u in uniques]:
                uniques.append(rule)
        return {"CreateTable": {"name": name, "fields": fields, "uniques": uniques, "ends": ends}}

    def new_field(self, name, optional=None):
        rng = self.rng
        kind = rng.choice(["text", "text", "text", "int", "int", "boolean", "bytes", "json", "enum", "decimal", "float", "date", "time",
                           "timestamp"])
        said = {"name": kind}
        if kind == "decimal":
            said["places"] = rng.choice([0, 1, 2])
        if kind == "enum":
            said["list"] = rng.sample(CHOICES, rng.randint(1, 3))
        return {"name": name, "kind": said, "optional": self.chance(0.6) if optional is None else optional}

    def reference(self, name, names, targets=None, end=False):
        rng = self.rng
        targets = targets or rng.sample(names, min(len(names), rng.choice([1, 1, 2, 3])))
        optional = not end and self.chance(0.75)
        rule = rng.choice(["restrict", "cascade", "cascade", "set null"] if optional else ["restrict", "cascade"])
        return {"name": name, "kind": {"name": "references", "list": targets}, "optional": optional, "on_delete": rule}

    def some_fields(self, fields, ends):
        """Fields for a unique rule. One on a link that goes both ways needs both ends or neither."""
        usable = [f["name"] for f in fields if f["kind"]["name"] != "json"]
        rule = self.rng.sample(usable, min(len(usable), self.rng.choice([1, 1, 2, 3])))
        if ends and ends["both_ways"] and len({"a", "b"} & set(rule)) == 1:
            rule = [n for n in rule if n not in ("a", "b")] + ["a", "b"]
            self.rng.shuffle(rule)
        return rule

    def new_index(self, fields):
        usable = [f["name"] for f in fields if f["kind"]["name"] != "json"]
        some = self.rng.sample(usable, min(len(usable), self.rng.choice([1, 2, 2, 3])))
        return [{"name": n, "descending": self.chance(0.4)} for n in some]

    # Values

    def value(self, t, f, own):
        rng = self.rng
        if f.points:
            return self.target(t, f, own)
        if f.kind == "enum":
            found = rng.choice(f.list + [None])
        elif f.kind == "decimal":
            found = rng.choice(DECIMALS[f.places] + [None])
        else:
            found = rng.choice(VALUES[f.kind])
        if found is None and not f.optional:
            return self.value(t, f, own)
        return found

    def target(self, t, f, own):
        """Somewhere for a reference to point: mostly a row that's there, and now and then one that isn't yet, or isn't any more."""
        rng, target = self.rng, self.shape.table(self.rng.choice(f.list))
        if f.optional and self.chance(0.2):
            return None
        if target is t and own and self.chance(0.12):
            return {"row": own, "table": t.name}
        there = self.labels_in(target)
        if there and self.chance(0.88):
            return {"row": rng.choice(there), "table": target.name}
        waiting = [label for label, name in self.promised if name == target.name]
        if waiting and self.chance(0.6):
            return {"row": rng.choice(waiting), "table": target.name}
        gone = [label for label, spot in self.runner.spots.items() if spot[0] == target.number and label not in there]
        if gone and self.chance(0.15):
            return {"row": rng.choice(gone), "table": target.name}
        if f.optional and self.chance(0.7):
            return None
        label = self.label()
        self.promised.append((label, target.name))
        return {"row": label, "table": target.name}

    def labels_in(self, t):
        numbers = self.runner.truth.db.execute(f"select number from t{t.number} order by number")
        return [self.runner.labels[t.number, n] for n, in numbers]

    def stretch(self, t, full):
        """Makes one text long enough to reach the longest key, or to pass it by a byte."""
        rules = t.uniques + [[n for n, _ in x] for x in t.indexes]
        texts = [(r, n) for r in rules for n in r if t.field(n).kind == "text"]
        if not texts:
            return
        rule, name = self.rng.choice(texts)
        plain = {f.name: "9/00000000-0000-7000-8000-000000000000" if isinstance(full.get(f.name), dict) else full.get(f.name)
                 for f in t.fields} | {name: ""}
        room = LONGEST_KEY - key_length(t, rule, plain)
        full[name] = "x" * (room + self.rng.choice([0, 0, 0, 1, -1]))

    def bulk(self, t, full):
        """Makes a row that takes a page or more."""
        ruled = {n for u in t.uniques for n in u} | {n for x in t.indexes for n, _ in x}
        texts = [f.name for f in t.fields if f.kind == "text" and f.name not in ruled]
        if texts:
            full[self.rng.choice(texts)] = "long " * self.rng.choice([700, 3200, 4000, 20_000])

    # Requests

    def request(self):
        rng, runner = self.rng, self.runner
        said = self.new_write()
        self.do(["begin", said])
        self.promised = []
        mixed = self.chance(0.75 if self.mixed else 0.03)
        for step in self.mix() if mixed else [self.one_step] * rng.choice([1, 1, 2, 3, 4, 6, 9]):
            if not runner.request:
                return
            step()
        while runner.request and self.promised:
            label, name = self.promised.pop()
            if label not in runner.spots and self.chance(0.7 if mixed else 0.93) and self.shape.table(name):
                self.insert(self.shape.table(name), label)
        if runner.request:
            self.do([rng.choices(["finish", "undo", "leave", "kill"], [90, 6, 3, 1])[0]])

    def new_write(self):
        """The ID of a write, if it has one. Now and then it's one from before."""
        rng, said = self.rng, {}
        if self.chance(0.4):
            self.write += 1
            said = {"key": f"w{self.write}", "print": 1}
        elif self.write and self.chance(0.15):
            said = {"key": f"w{rng.randint(1, self.write)}", "print": rng.choice([1, 1, 2])}
        if said and self.chance(0.06):
            said["at"] = rng.choice([-2 * DAY, -DAY - 1, -DAY, -DAY + 1, -1, 1, DAY, DAY + 1, 2 * DAY])
        return said

    def go_back_past_a_write(self):
        """The clock goes back to more than a day before some writes, and they come again. Now and then a write clears their replies first."""
        if not self.write:
            return
        ahead = self.rng.choice([0, 0, DAY + 1000, 2 * DAY])
        if ahead:
            self.do(["clock", {"ms": ahead}])
            for _ in range(2):
                self.write += 1
                self.do(["begin", {"key": f"w{self.write}", "print": 1}])
                if self.runner.request:
                    self.do(["finish"])
        self.do(["clock", {"ms": -ahead - self.rng.choice([DAY + 1000, 3 * DAY, 400 * DAY])}])
        for _ in range(3):
            self.do(["begin", {"key": f"w{self.rng.randint(1, self.write)}", "print": self.rng.choice([1, 1, 2])}])
            if self.runner.request:
                self.do(["undo"])

    def mix(self):
        """Steps that change rows and steps that change the structure, in any order, and mostly about the same few tables."""
        rng = self.rng
        order = rng.choice(["rs", "sr", "rsr", "rsr", "srs", "rss", "rsrs", "rsrsr", "rrsr", "srsr"])
        near = self.neighbours(rng.choice(self.shape.tables).name) if self.shape.tables else []
        for letter in order:
            for _ in range(1 if letter == "s" else rng.choice([1, 1, 2, 3])):
                here = [name for name in near if self.shape.table(name)] or [t.name for t in self.shape.tables]
                name = rng.choice(here) if here and self.chance(0.85) else None
                yield (lambda: self.restructure(name)) if letter == "s" or name is None else lambda: self.hard_step(self.shape.table(name))

    def neighbours(self, name):
        """A table, what points at it, and what it points to."""
        t = self.shape.table(name)
        return sorted({name, *(x.name for x, _ in self.shape.pointing_at(t)), *(n for f in t.fields if f.points for n in f.list)})

    def hard_step(self, t):
        """A change that leaves something for the end of the request to settle: a delete that may be blocked, a reference that waits, a
        clash, or a table with nothing left in it."""
        rng, runner, there = self.rng, self.runner, self.labels_in(t)
        match rng.choices(["delete", "empty", "waiting", "clash", "any"], [30, 14, 22, 16, 18])[0]:
            case "delete" if there:
                self.do(["delete", {"rows": rng.sample(there, min(len(there), rng.choice([1, 1, 2]))), "most": 1000}])
            case "empty" if there:
                self.do(["delete", {"rows": there, "most": 1000}])
            case "waiting" if any(f.points for f in t.fields):
                values = {f.name: self.value(t, f, None) for f in t.fields}
                f = rng.choice([f for f in t.fields if f.points])
                target, label = rng.choice(f.list), self.label()
                self.promised.append((label, target))
                values[f.name] = {"row": label, "table": target}
                self.do(["insert", {"row": self.label(), "table": t.name, "values": values, "own": self.chance(0.5)}])
            case "clash" if there and t.uniques:
                values = {n: self.as_label(t, n, there) for n in rng.choice(t.uniques)}
                values = {f.name: values.get(f.name) or self.value(t, f, None) for f in t.fields}
                self.do(["insert", {"row": self.label(), "table": t.name, "values": values, "own": self.chance(0.5)}])
            case _:
                self.one_step()

    def as_label(self, t, name, there):
        """What one of these rows has in a field, in the form that events take."""
        value = self.runner.truth.row(t, self.runner.spots[there[0]][1])[2][name]
        if not t.field(name).points or value is None:
            return value
        number, _, id = value.partition("/")
        target = self.shape.numbered(int(number))
        label = next((label for label, known in self.runner.ids.items() if known == id), None)
        return {"row": label, "table": target.name} if label else None

    def one_step(self):
        rng, tables = self.rng, self.shape.tables
        if not tables:
            return self.restructure()
        t = rng.choice(tables)
        there = self.labels_in(t)
        what = rng.choices(["insert", "update", "delete", "look", "restructure"], [42, 30, 14 if len(there) < self.most_rows else 60, 5, 2.5])[0]
        match what:
            case "insert":
                waiting = [label for label, name in self.promised if name == t.name and label not in self.runner.spots]
                self.insert(t, waiting[0] if waiting and self.chance(0.7) else self.label())
            case "update" if there:
                self.update(t, there)
            case "delete" if there:
                rows = rng.sample(there, min(len(there), rng.choice([1, 1, 1, 2, 4])))
                gone = [label for label, spot in self.runner.spots.items() if spot[0] == t.number and label not in there]
                if gone and self.chance(0.2):
                    rows.append(rng.choice(gone))
                if self.chance(0.1):
                    rows.append(rows[0])
                self.do(["delete", {"rows": rows, "most": rng.choice([0, 0, -1, 5, 1000, 1000, 1000, 1000])}])
            case "look":
                self.do(["look"])
            case "restructure":
                self.restructure()

    def insert(self, t, label):
        rng, runner = self.rng, self.runner
        said = {"row": label, "table": t.name, "values": {f.name: self.value(t, f, label) for f in t.fields}}
        if self.chance(0.06):
            self.stretch(t, said["values"])
        if self.chance(0.02):
            self.bulk(t, said["values"])
        said["own"] = label in runner.ids or self.chance(0.5)
        if any(isinstance(v, dict) and v["row"] == label for v in said["values"].values()):
            said["own"] = True
        if said["own"] and self.chance(0.1):
            said["at"] = rng.choice([-400, 400]) * 86_400_000
        used = [other for other, spot in runner.spots.items() if spot[0] == t.number]
        if used and label not in runner.ids and self.chance(0.04):
            said["id_of"] = rng.choice(used)
        self.do(["insert", said])

    def update(self, t, there):
        rng, label = self.rng, self.rng.choice(there)
        if len(there) > 1 and self.chance(0.2) and self.swap(t, there):
            return
        fields = rng.sample(t.fields, rng.randint(1, len(t.fields)))
        values = {f.name: self.value(t, f, label) for f in fields}
        for _ in range(3 if self.chance(0.1) else 1):
            if not self.do(["update", {"row": label, "values": values}]) or not self.runner.request:
                return
            f = rng.choice(t.fields)
            values = {f.name: self.value(t, f, label)}

    def swap(self, t, there):
        """Two rows change places under a unique rule. For a moment both have the same values."""
        if not t.uniques:
            return False
        rule, (one, two) = self.rng.choice(t.uniques), self.rng.sample(there, 2)
        rows = [self.runner.truth.row(t, self.runner.spots[label][1])[2] for label in (one, two)]
        for label, other in ((one, rows[1]), (two, rows[0])):
            values = {}
            for n in rule:
                if t.field(n).points and other[n]:
                    number, _, id = other[n].partition("/")
                    target = self.shape.numbered(int(number))
                    row = next((r for r in self.runner.truth.rows(target) if r[1] == id), None)
                    if row is None:
                        return True
                    values[n] = {"row": self.runner.labels[target.number, row[0]], "table": target.name}
                else:
                    values[n] = other[n]
            if self.runner.request:
                self.do(["update", {"row": label, "values": values}])
        return True

    # Structure

    def restructure(self, near=None):
        """`near` is the table that a mixed request is about. Then the changes lean towards the ones that rows can depend on."""
        changes, shape, typed = [], self.shape, set()
        for _ in range(self.rng.choice([1, 1, 2, 3])):
            if not shape.tables:
                made = [self.new_table(name, [name]) for name in TABLES[:2]]
            else:
                made = list(self.possible_changes(shape, typed, shape.table(near) if near else None))
            leaning = [LEANING.get(next(iter(change)), 1) if near else 1 for change in made]
            (what, said), = (change := self.rng.choices(made, leaning)[0]).items()
            if what in ("SetType", "DropChoice"):
                t = shape.table(said["table"])
                typed.add((t.number, t.field(said["field"]).slot))
            changes.append(change)
            shape = shape.changed([change])
        self.do(["restructure", {"changes": changes}])

    def possible_changes(self, shape, typed, near=None):
        """One change of each sort, wherever the schema's rules allow one. A field in `typed` has changed its type already, and
        that can only happen once in a list."""
        rng, t = self.rng, near or self.rng.choice(shape.tables)
        links = [f for f in t.fields if f.points]
        name, f = t.name, rng.choice(links if near and links and self.chance(0.7) else t.fields)
        ends = {t.ends["first"], t.ends["second"]} if t.ends else set()
        ruled = {n for u in t.uniques for n in u} | {n for x in t.indexes for n, _ in x}
        plain = [{"name": g.name, "kind": {"name": g.kind}} for g in t.fields]
        new = f"m{self.label('')}"
        yield {"AddField": {"table": name, "field": self.new_field(new, optional=True)}}
        added = self.new_field(new, optional=False)
        yield {"AddField": {"table": name, "field": added}}
        if added["kind"]["name"] in ("text", "int", "boolean", "date", "bytes"):
            some = [v for v in VALUES[added["kind"]["name"]] if v]
            yield {"AddField": {"table": name, "field": {**added, "default": rng.choice(some)}}}
        yield {"AddField": {"table": name, "field": self.reference(new, [x.name for x in shape.tables]) | {"optional": True}}}
        if f.name not in ends | ruled and len(t.fields) > 1:
            yield {"DropField": {"table": name, "field": f.name}}
        if f.name not in ends and f.on_delete != "set null":
            yield {"SetOptional": {"table": name, "field": f.name, "optional": not f.optional}}
        fixed = f.slot < 0 or (t.number, f.slot) in typed
        if f.points:
            rules = ["restrict", "cascade"] + ["set null"] * f.optional
            yield {"SetOnDelete": {"table": name, "field": f.name, "rule": rng.choice(rules)}}
            if f.name not in ends and not fixed:
                others = [x.name for x in shape.tables]
                yield {"SetType": {"table": name, "field": f.name, "kind": {"name": "references", "list": rng.sample(others, rng.randint(1, len(others)))}}}
        yield {"RenameField": {"table": name, "field": f.name, "to": new}}
        spare = [n for n in TABLES if not shape.table(n)]
        if spare:
            yield {"RenameTable": {"table": name, "to": rng.choice(spare)}}
            other = rng.choice(spare)
            yield self.new_table(other, [other, name])
        if len(shape.tables) > 1 and all(x is t for x, _ in shape.pointing_at(t)):
            yield {"DropTable": {"table": name}}
        rule = self.some_fields(plain, None)
        if rule and sorted(rule) not in [sorted(u) for u in t.uniques]:
            if not (t.ends and t.ends["both_ways"] and len(ends & set(rule)) == 1):
                yield {"AddUnique": {"table": name, "fields": rule}}
        if t.uniques:
            yield {"DropUnique": {"table": name, "fields": rng.choice(t.uniques)}}
        index = self.new_index(plain)
        if index and [[x["name"], x["descending"]] for x in index] not in t.indexes:
            yield {"CreateIndex": {"table": name, "fields": index}}
        if t.indexes:
            yield {"DropIndex": {"table": name, "fields": [{"name": n, "descending": d} for n, d in rng.choice(t.indexes)]}}
        if t.ends:
            yield {"SetEnds": {"table": name, "ends": None}}
            if shape.table(t.name).field(t.ends["first"]).list == t.field(t.ends["second"]).list:
                if all(len(ends & set(u)) != 1 for u in t.uniques):
                    yield {"SetEnds": {"table": name, "ends": {**t.ends, "both_ways": not t.ends["both_ways"]}}}
        else:
            usable = [g.name for g in t.fields if g.points and not g.optional and len(g.list) == 1]
            if len(usable) > 1:
                first, second = rng.sample(usable, 2)
                yield {"SetEnds": {"table": name, "ends": {"first": first, "second": second, "both_ways": False}}}
        if f.kind == "int" and not f.default and not fixed:
            yield {"SetType": {"table": name, "field": f.name, "kind": {"name": "decimal", "places": rng.choice([0, 2])}}}
        if f.kind == "decimal" and not fixed:
            yield {"SetType": {"table": name, "field": f.name, "kind": {"name": "int"}}}
        if f.kind == "enum" and len(f.list) > 1 and not fixed:
            yield {"DropChoice": {"table": name, "field": f.name, "choice": rng.choice(f.list)}}

    def run(self, requests):
        runner = self.runner
        self.do(["begin", {}])
        self.do(["restructure", {"changes": self.first_shape()}])
        if runner.request:
            self.do(["finish"])
        for _ in range(requests):
            what = self.rng.random()
            if what < 0.05:
                self.do([self.rng.choice(["reopen", "kill"])])
            elif what < 0.08:
                self.do(["tidy"])
            elif what < 0.12:
                self.do(["clock", {"ms": self.rng.choice([1, 50, 3_600_000, 90_000_000, -1, -3_600_000, -90_000_000, -31_536_000_000])}])
            elif what < 0.14:
                self.go_back_past_a_write()
            else:
                self.request()
