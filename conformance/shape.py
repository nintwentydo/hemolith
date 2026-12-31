"""What a request does to a structure, worked out a second time, and how to write a change as text.

changes.py compares this with the reference, so it shares nothing with the reference but the parser. It expects changes the
reference has accepted, and it doesn't look for mistakes in them.
"""
import copy
from dataclasses import dataclass, field, replace
from fractions import Fraction

from . import databases
from .generate import lit, quote, write as write_other, write_field
from .reference import structure_text as s
from .reference import text as t
from .to_sql import shape as without_places


@dataclass
class Table(databases.Table):
    """`databases.Table` and the rest of what a change can touch."""
    made: int = 0
    enums: dict = field(default_factory=dict)       # field to the enum type it uses
    back: dict = field(default_factory=dict)        # field to the name of the way back, and None to the name of the pair
    names: dict = field(default_factory=dict)       # rule name to its fields, or its check without positions, and how many the same come before
    indexes: list = field(default_factory=list)     # (name, fields, the ones that are desc)
    named_by: str | None = None


def bare(tree):
    """A tree without its positions, so the same words in two places are equal. A zero is the same with a minus."""
    def one(found):
        if not isinstance(found, tuple):
            return found
        if found[:2] == ("Literal", "number") and found[2][0] == "-" and set(found[2][1:].lower().split("e")[0]) <= {"0", "."}:
            return *found[:2], found[2][1:]
        return tuple(map(one, found))
    return one(without_places(tree))


# From a tree to text

def write(tree):
    match tree:
        case t.Create():
            made = write_other(replace(tree, fields=tuple(map(plain_type, tree.fields))))
            return made[:-1] + "".join(f", named by {name}" for name, _ in tree.named) + ")"
        case t.CreateIndex():
            return f"create {'text ' if tree.text else ''}index {tree.name + ' ' if tree.name else ''}on {tree.table} ({index_fields(tree)})"
        case s.CreateType():
            return f"create type {tree.type} as enum ({', '.join(quote(c) for c, _ in tree.choices)})"
        case s.Alter():
            return f"alter table {tree.table} {', '.join(map(write_edit, tree.edits))}"
        case s.AlterType():
            return f"alter type {tree.type} {write_edit(tree.edit)}"
        case s.DropTable():
            return f"drop table {tree.table}" + (" with data" if tree.sure else "")
        case s.DropType():
            return f"drop type {tree.type}"
        case s.DropIndex():
            return f"drop index {tree.name}" if tree.name else f"drop {'text ' if tree.text else ''}index on {tree.table} ({index_fields(tree)})"
    return write_other(tree)


def index_fields(tree):
    return ", ".join(f + (" desc" if f in tree.down else "") for f in tree.fields)


def plain_type(new):
    """A field of an enum type, in a way `generate.write_field` can write."""
    return replace(new, type=new.details[0][0], details=()) if new.type == "named" else new


def write_edit(e):
    column = f"alter column {e.name} " if e.name else ""
    named = f"constraint {e.name} " if e.name else ""
    match e.what:
        case "add column":
            return "add column " + write_field(plain_type(e.value))
        case "drop column":
            return f"drop column {e.name}" + (" with data" if e.sure else "")
        case "rename to":
            return f"rename to {e.to}"
        case "rename column":
            return f"rename column {e.name} to {e.to}"
        case "type":
            return f"{column}type {write_field(plain_type(e.value)).partition(' ')[2]}"
        case "set default":
            return f"{column}set default {write(e.value)}"
        case "set on delete" | "set inverse":
            return f"{column}{e.what} {e.to}"
        case "set optional" | "drop optional" | "drop default" | "drop inverse":
            return column + e.what
        case "add value":
            return f"{column}add value {quote(e.to)}"
        case "rename value":
            return f"{column}rename value {quote(e.choice)} to {quote(e.to)}"
        case "drop value":
            return f"{column}drop value {quote(e.choice)}"
        case "add unique":
            return f"add {named}unique ({', '.join(e.names)})"
        case "drop unique":
            return f"drop unique ({', '.join(e.names)})"
        case "add check":
            return f"add {named}check ({write(e.value)})"
        case "drop check":
            return f"drop check ({write(e.value)})"
        case "drop constraint" | "add named by" | "drop named by":
            return f"{e.what} {e.name}"
        case "add ends" | "drop ends":
            return f"{e.what[:-5]} {write(e.value)}"
    raise AssertionError(e)


# One change at a time

def atoms(request):
    """The single changes in a request. An `alter table` with several becomes several, each with the name the table has by then."""
    found = []
    for tree in request:
        if not isinstance(tree, s.Alter):
            found.append(tree)
            continue
        name = tree.table
        for e in tree.edits:
            found.append(replace(tree, table=name, edits=(e,)))
            name = e.to if e.what == "rename to" else name
    return found


def join(request, atom):
    """Adds a change to a request, inside the `alter table` before it. None if there isn't one for the same table."""
    if not request or not isinstance(request[-1], s.Alter) or not isinstance(atom, s.Alter):
        return None
    *_, last = atoms(request[-1:])
    now = last.edits[0].to if last.edits[0].what == "rename to" else last.table
    return (*request[:-1], replace(request[-1], edits=request[-1].edits + atom.edits)) if now == atom.table else None


def is_change(tree):
    """Whether a statement changes the structure."""
    return isinstance(tree, (t.Create, t.CreateIndex, *s.OWN))


# The structure

class Shape:
    def __init__(self):
        self.tables, self.types, self.count = {}, {}, 0

    @classmethod
    def of(cls, trees):
        made = cls()
        for tree in trees:
            made = made.after(tree)
        return made

    def after(self, tree):
        """The structure once one statement has run. This one stays as it was."""
        new = copy.deepcopy(self)
        for atom in atoms((tree,)):
            new.apply(atom)
        for table in new.tables.values():
            table.ways = {}
        for table in new.tables.values():
            for name, way in table.back.items():
                targets = table.fields[name][1] if name else table.fields[table.ends[0]][1]
                for target in targets:
                    if target in new.tables:        # It might be the next one to go.
                        new.tables[target].ways[way] = table.name, name
        return new

    @property
    def floats(self):
        return {(name, f) for name, table in self.tables.items() for f, kind in table.fields.items() if kind[0] == "float"}

    def apply(self, tree):
        match tree:
            case t.Create():
                table = self.tables[tree.table] = Table(tree.table, made=self.count)
                self.count += 1
                for f in tree.fields:
                    self.add_field(table, f)
                table.uniques += [names for names, _ in tree.uniques]
                table.checks += [check for check, _ in tree.checks]
                for ends in tree.ends:
                    self.add_ends(table, ends)
                for name, _ in tree.named:
                    table.named_by = name
            case t.CreateIndex():
                self.tables[tree.table].indexes.append((tree.name, tree.fields, tree.down))
            case s.CreateType():
                self.types[tree.type] = tuple(c for c, _ in tree.choices)
            case s.DropTable():
                left = f"{tree.table} (dropped {self.tables.pop(tree.table).made})"      # Another table with its name isn't the same one.
                for table in self.tables.values():
                    table.fields = {f: (word, tuple(left if x == tree.table else x for x in details)) if word == "row" else (word, details)
                                    for f, (word, details) in table.fields.items()}
            case s.DropType():
                del self.types[tree.type]
                for table in self.tables.values():
                    table.enums = {f: name + " (dropped)" if name == tree.type else name for f, name in table.enums.items()}
            case s.DropIndex():
                table, index = next((table, i) for table in self.tables.values() for i in table.indexes
                                    if (i[0] == tree.name if tree.name else (table.name, *i[1:]) == (tree.table, tree.fields, tree.down)))
                table.indexes.remove(index)
            case s.AlterType(edit=e) if e.what == "rename to":
                self.types = {e.to if name == tree.type else name: choices for name, choices in self.types.items()}
                for table in self.tables.values():
                    table.enums = {f: e.to if name == tree.type else name for f, name in table.enums.items()}
            case s.AlterType():
                self.types[tree.type] = self.new_choices(self.types[tree.type], tree.edit)
                for table in self.tables.values():
                    for f, name in table.enums.items():
                        if name == tree.type:
                            self.set_choices(table, f, tree.edit)
            case s.Alter():
                self.alter(self.tables[tree.table], tree.edits[0])

    def add_field(self, table, new):
        table.fields[new.name] = self.kind(table, new)
        table.on_delete[new.name] = new.on_delete or "restrict"
        table.checks += [check for check, _ in new.checks]
        if new.optional:
            table.optional.add(new.name)
        if new.unique:
            table.uniques.append((new.name,))
        if new.default:
            table.defaults[new.name] = new.default
        if new.inverse:
            table.back[new.name] = new.inverse

    def kind(self, table, new):
        table.enums.pop(new.name, None)
        if new.type == "named":
            table.enums[new.name] = new.details[0][0]
            return "enum", self.types[new.details[0][0]]
        if new.type == "decimal":
            return "decimal", int(new.details[0])
        return "row" if new.type == "references" else new.type, tuple(name for name, _ in new.details)

    @staticmethod
    def add_ends(table, new):
        table.ends = new.a, new.b, new.both_ways
        if new.inverse:
            table.back[None] = new.inverse

    @staticmethod
    def new_choices(old, e):
        if e.what == "add value":
            return (*old, e.to)
        return tuple(e.to if c == e.choice else c for c in old if e.what == "rename value" or c != e.choice)

    def set_choices(self, table, name, e):
        table.fields[name] = "enum", self.new_choices(table.fields[name][1], e)
        if e.what == "rename value" and name in table.defaults and table.defaults[name].value == e.choice:
            table.defaults[name] = lit("text", e.to)

    def alter(self, table, e):
        name = e.name
        match e.what:
            case "add column":
                self.add_field(table, e.value)
            case "drop column":
                for part in (table.fields, table.on_delete, table.defaults, table.enums, table.back):
                    part.pop(name, None)
                table.optional.discard(name)
            case "rename to":
                self.rename_table(table.name, e.to)
            case "rename column":
                self.rename_field(table, name, e.to)
            case "type":
                table.fields[name] = self.kind(table, e.value)
                if name in table.defaults and table.fields[name][0] in ("int", "decimal"):
                    table.defaults[name] = lit("number", fewest_digits(table.defaults[name].value))
            case "set default":
                table.defaults[name] = e.value
            case "drop default":
                table.defaults.pop(name, None)
            case "set optional":
                table.optional.add(name)
            case "drop optional":
                table.optional.discard(name)
            case "set on delete":
                table.on_delete[name] = e.to
            case "set inverse":
                table.back[name or None] = e.to
            case "drop inverse":
                table.back.pop(name or None, None)
            case "add value" | "rename value" | "drop value":
                self.set_choices(table, name, e)
            case "add unique" | "add check":
                rule = e.names if e.what == "add unique" else bare(e.value)
                if name:
                    table.names[name] = rule, [*table.uniques, *map(bare, table.checks)].count(rule)
                (table.uniques if e.what == "add unique" else table.checks).append(e.names or e.value)
            case "drop constraint":
                self.drop_rule(table, *table.names[name])
            case "drop unique":
                self.drop_rule(table, next(names for names in table.uniques if sorted(names) == sorted(e.names)))
            case "drop check":
                self.drop_rule(table, bare(e.value))
            case "add ends":
                self.add_ends(table, e.value)
            case "drop ends":
                table.ends = None
                table.back.pop(None, None)
            case "add named by":
                table.named_by = name
            case "drop named by":
                table.named_by = None

    @staticmethod
    def drop_rule(table, rule, before=0):
        """Drops one rule. A list can have the same one twice for a while, so `before` says how many to leave in front."""
        for rules in (table.uniques, table.checks):
            same = [n for n, other in enumerate(rules) if rule in (other, bare(other))]
            if same:
                del rules[same[before]]
        table.names = {name: (other, n - (other == rule and n > before)) for name, (other, n) in table.names.items() if (other, n) != (rule, before)}

    def rename_table(self, old, new):
        self.tables = {new if name == old else name: table for name, table in self.tables.items()}
        self.tables[new].name = new
        for table in self.tables.values():
            for name, (kind, details) in table.fields.items():
                if kind == "row":
                    table.fields[name] = kind, tuple(new if target == old else target for target in details)

    @staticmethod
    def rename_field(table, old, new):
        def now(name):
            return new if name == old else name

        def all_now(names):
            return tuple(map(now, names))
        for part in ("fields", "on_delete", "defaults", "enums", "back"):
            setattr(table, part, {now(name): value for name, value in getattr(table, part).items()})
        table.optional = set(map(now, table.optional))
        table.names = {name: (all_now(rule) if rule in table.uniques else rule, n) for name, (rule, n) in table.names.items()}
        table.uniques = list(map(all_now, table.uniques))
        table.indexes = [(name, all_now(fields), all_now(down)) for name, fields, down in table.indexes]
        table.ends = table.ends and (now(table.ends[0]), now(table.ends[1]), table.ends[2])
        table.named_by = now(table.named_by)

    # Back to text

    def trees(self):
        """Statements that make the same structure from nothing. The second part is what `open` can't hold."""
        first = [s.CreateType(0, 0, name, 0, tuple((c, 0) for c in choices)) for name, choices in self.types.items()]
        indexes, rest = [], []
        for table in self.tables.values():
            alone = not table.names     # Rules with names can only be added later, and all of them go together to keep their order.
            ends = (t.NewEnds(*table.ends, table.back.get(None), 0, 0),) if table.ends else ()
            first.append(t.Create(0, 0, table.name, 0, tuple(self.new_field(table, f) for f in table.fields),
                                  tuple((names, 0) for names in table.uniques) if alone else (),
                                  tuple((check, 0) for check in table.checks) if alone else (), ends,
                                  ((table.named_by, 0),) if table.named_by else ()))
            indexes += [t.CreateIndex(0, 0, name, 0, table.name, 0, fields, down) for name, fields, down in table.indexes]
            called = {rule: name for name, (rule, _) in table.names.items()}
            edits = [s.Edit(0, 0, "add unique", called.get(names, ""), names=names) for names in table.uniques if not alone]
            edits += [s.Edit(0, 0, "add check", called.get(bare(check), ""), value=check) for check in table.checks if not alone]
            rest += [s.Alter(0, 0, table.name, 0, tuple(edits))] if edits else []
        return (*first, *indexes), tuple(rest)

    @staticmethod
    def new_field(table, name):
        kind, details = table.fields[name]
        if name in table.enums:
            kind, details = "named", ((table.enums[name], 0),)
        elif kind == "decimal":
            details = (str(details), 0)
        elif kind in ("enum", "row"):
            details = tuple((x, 0) for x in details)
        return t.NewField(name, 0, "references" if kind == "row" else kind, details, 0, name in table.optional, False, table.defaults.get(name), (),
                          table.back.get(name), 0, table.on_delete[name] if kind == "row" else None, 0)


def fewest_digits(number):
    """A default that has changed type, such as 5.00, in a way the new type can hold. A whole number that's too big for an int needs its
    point, because without one it can't be read."""
    value = Fraction(number)
    if value.denominator == 1:
        return str(value.numerator) + ("" if -2**63 <= value < 2**63 else ".0")
    return number.rstrip("0")
