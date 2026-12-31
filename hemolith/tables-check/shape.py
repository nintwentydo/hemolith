"""The structure of a database as the driver keeps it.

Changes are written the way `wire.blood` reads them, so one description goes to Hemolith, to SQLite and to the Python reference.
Numbers for tables, slots and indexes come from Hemolith's schema package, which has checks of its own.
"""
import copy
from dataclasses import dataclass, field


@dataclass
class Field:
    name: str
    kind: str
    places: int = 0
    list: list = field(default_factory=list)    # an enum's choices, or the tables a reference can point to
    optional: bool = False
    default: str | None = None
    on_delete: str | None = None
    slot: int = -1
    index: int | None = None

    @property
    def points(self):
        return self.kind == "references"

    @staticmethod
    def read(said):
        kind = said["kind"]
        return Field(said["name"], kind["name"], kind.get("places", 0), list(kind.get("list", [])), said["optional"],
                     said.get("default"), said.get("on_delete"))


@dataclass
class Table:
    name: str
    fields: list
    uniques: list = field(default_factory=list)     # lists of field names
    indexes: list = field(default_factory=list)     # lists of (field name, descending)
    ends: dict | None = None                        # first, second, both_ways
    number: int = 0
    unique_numbers: list = field(default_factory=list)
    index_numbers: list = field(default_factory=list)

    def field(self, name):
        return next((f for f in self.fields if f.name == name), None)

    def either_way(self, names):
        """Whether two rows can be the same pair the other way round, as far as this rule goes."""
        e = self.ends
        return bool(e and e["both_ways"] and e["first"] in names and e["second"] in names)

    def other_end(self, name):
        if self.ends and name in (self.ends["first"], self.ends["second"]):
            return self.ends["second"] if name == self.ends["first"] else self.ends["first"]
        return None


class Shape:
    def __init__(self, tables=()):
        self.tables = list(tables)

    def table(self, name):
        return next((t for t in self.tables if t.name == name), None)

    def numbered(self, number):
        return next((t for t in self.tables if t.number == number), None)

    def references(self):
        return [(t, f) for t in self.tables for f in t.fields if f.points]

    def pointing_at(self, table):
        return [(t, f) for t, f in self.references() if table.name in f.list]

    def changed(self, changes):
        """The shape after a list of changes. It doesn't know the new numbers until `learn`."""
        new = Shape(copy.deepcopy(self.tables))
        for change in changes:
            (what, said), = change.items()
            new.change(what, copy.deepcopy(said))
        return new

    def change(self, what, said):
        t = self.table(said.get("table"))
        match what:
            case "CreateTable":
                self.tables.append(Table(said["name"], [Field.read(f) for f in said["fields"]], said["uniques"], [],
                                         said.get("ends")))
            case "DropTable":
                self.tables.remove(t)
            case "RenameTable":
                for _, f in self.references():
                    f.list = [said["to"] if n == t.name else n for n in f.list]
                t.name = said["to"]
            case "AddField":
                t.fields.append(Field.read(said["field"]))
            case "DropField":
                t.fields.remove(t.field(said["field"]))
            case "RenameField":
                old, new = said["field"], said["to"]
                t.field(old).name = new
                t.uniques = [[new if n == old else n for n in u] for u in t.uniques]
                t.indexes = [[[new if n == old else n, d] for n, d in x] for x in t.indexes]
                for end in ("first", "second"):
                    if t.ends and t.ends[end] == old:
                        t.ends[end] = new
            case "SetType":
                f, kind = t.field(said["field"]), said["kind"]
                f.kind, f.places, f.list = kind["name"], kind.get("places", 0), list(kind.get("list", []))
            case "SetOptional":
                t.field(said["field"]).optional = said["optional"]
            case "SetOnDelete":
                t.field(said["field"]).on_delete = said["rule"]
            case "AddUnique":
                t.uniques.append(said["fields"])
            case "DropUnique":
                t.uniques.remove(said["fields"])
            case "SetEnds":
                t.ends = said["ends"]
            case "CreateIndex":
                t.indexes.append([[f["name"], f["descending"]] for f in said["fields"]])
            case "DropIndex":
                t.indexes.remove([[f["name"], f["descending"]] for f in said["fields"]])
            case "DropChoice":
                t.field(said["field"]).list.remove(said["choice"])
            case _:
                raise ValueError(what)

    def learn(self, said):
        """Takes the numbers from Hemolith, and says what's different about the rest."""
        ours = [(t.name, [f.name for f in t.fields], t.uniques, t.indexes) for t in self.tables]
        theirs = []
        for t in said["tables"]:
            slots = {f["slot"]: f["name"] for f in t["fields"]}
            theirs.append((t["name"], [f["name"] for f in t["fields"]], [[slots[s] for s in u["slots"]] for u in t["uniques"]],
                           [[[slots[s], d] for s, d in zip(x["slots"], x["descending"])] for x in t["indexes"]]))
        if ours != theirs:
            return f"the structure is {theirs}, and it should be {ours}"
        for t, s in zip(self.tables, said["tables"]):
            t.number = s["number"]
            t.unique_numbers = [u["number"] for u in s["uniques"]]
            t.index_numbers = [x["number"] for x in s["indexes"]]
            for f, g in zip(t.fields, s["fields"]):
                f.slot, f.index = g["slot"], g["index"]
        return None

    def guess(self):
        """Makes up numbers for whatever is new, to work out what a change that was refused would have done."""
        spare = iter(range(1_000_000, 2_000_000))
        for t in self.tables:
            t.number = t.number or next(spare)
            t.unique_numbers = [next(spare) for _ in t.uniques]
            t.index_numbers = [next(spare) for _ in t.indexes]
            for f in t.fields:
                f.slot = f.slot if f.slot >= 0 else next(spare)
        return self

    def numbers(self):
        """Every number, to notice one that changes when it shouldn't."""
        return [(t.number, t.unique_numbers, t.index_numbers, [(f.slot, f.index) for f in t.fields]) for t in self.tables]
