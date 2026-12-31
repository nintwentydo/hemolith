"""What a database declares: tables, fields, references, ends and rules."""
import itertools
from dataclasses import dataclass, field, replace

from .errors import Refused
from .text import no_type
from .values import MOST_PLACES, SIMPLE, SORTABLE, Type, decimal, read_int


@dataclass(frozen=True)
class Field:
    name: str
    type: Type
    optional: bool = False
    default: object = None      # a value, or NOW
    on_delete: str = "restrict"
    enum: str | None = None     # the name of its enum type, if it uses one
    made: int = field(default_factory=itertools.count().__next__, compare=False)       # goes up with each new field, and stays when it changes


@dataclass(frozen=True)
class Way:
    """A small table of rows that point back. `field` is the reference they use.
    For `friends` on a two-way link it's None, and the rows are the ones at the other end."""
    table: str
    field: str | None


@dataclass(frozen=True)
class Ends:
    a: str
    b: str
    both_ways: bool


class Unique(tuple):
    """The fields of a unique rule. `made` goes up with each new rule, and stays when a field is renamed."""
    count = itertools.count()

    def __new__(cls, names, made=None):
        rule = super().__new__(cls, names)
        rule.made = next(cls.count) if made is None else made
        return rule


@dataclass
class Table:
    name: str
    fields: dict = field(default_factory=dict)
    ways: dict = field(default_factory=dict)
    uniques: list = field(default_factory=list)     # tuples of field names
    checks: list = field(default_factory=list)      # (checked condition, its text)
    ends: Ends | None = None
    indexes: list = field(default_factory=list)     # (name or None, field names, the ones that are desc)
    rule_names: dict = field(default_factory=dict)  # a rule's name to its field names, or to a check's text
    named_by: str | None = None
    made: int = field(default_factory=itertools.count().__next__)      # goes up with each new table, and stays when it's renamed


NOW = object()      # a starting value of now()


MOST_CHOICE = 255      # bytes in one choice of an enum


class Schema:
    def __init__(self, tables=(), types=()):
        self.tables = {t.name: t for t in tables}
        self.types = dict(types)        # an enum type's name to its choices

    def copy(self):
        """A copy that can change without touching this one."""
        return Schema((replace(t, fields=dict(t.fields), uniques=list(t.uniques), checks=list(t.checks), rule_names=dict(t.rule_names),
                               ways=dict(t.ways), indexes=list(t.indexes)) for t in self.tables.values()), self.types)

    def references(self):
        """Every reference in the database, as (table, field)."""
        return [(t, f) for t in self.tables.values() for f in t.fields.values() if f.type.name == "row"]


class Declarer:
    """Adds the tables one request makes. A reference can name a table made later in the same
    request, because two tables that point at each other couldn't be made any other way."""

    def __init__(self, schema, checker):
        self.schema, self.checker, self.waiting = schema, checker, []

    def declare(self, new):
        self.free_name(new.table, new.table_at)
        table = Table(new.table)
        for f in new.fields:
            if f.name == "id":
                raise Refused("duplicate_name", "Every row already has a field called 'id'.", f.at)
            if f.name in table.fields:
                raise Refused("duplicate_name", f"{table.name} has two fields called {f.name!r}.", f.at)
            table.fields[f.name] = Field(f.name, self.type(f), f.optional, None, f.on_delete or "restrict",
                                         self.enum_name(f))
        self.schema.tables[table.name] = table
        self.finish_waiting(table)
        for f in new.fields:
            if f.on_delete == "set null" and not f.optional:
                raise Refused("bad_field_option", f"{f.name!r} is required, so a delete can't clear it. Mark it optional.",
                              f.on_delete_at)
            if f.inverse:
                for target in table.fields[f.name].type.tables:
                    self.way(target, f.inverse, Way(table.name, f.name), f.inverse_at)
        self.ends(table, new)
        for f in new.fields:
            if f.unique:
                self.unique(table, (f.name,), f.at)
        for names, at in new.uniques:
            self.unique(table, names, at)
        for value, at in [c for f in new.fields for c in f.checks] + list(new.checks):
            rule = self.checker.rule(table, value, at)
            if any(rule[0] == other for other, _ in table.checks):
                raise Refused("bad_rule", f"{table.name} already has check ({rule[1]}).", at)
            table.checks.append(rule)
        for f in new.fields:
            if f.default:
                default = self.checker.starting_value(f, table.fields[f.name])
                table.fields[f.name] = replace(table.fields[f.name], default=default)
        for name, at in new.named:
            self.name_by(table, name, at)
        return table

    def free_name(self, name, at):
        """Tables and enum types share their names, so one word never means two things."""
        for what, there in (("a table", self.schema.tables), ("an enum type", self.schema.types)):
            if name in there:
                raise Refused("duplicate_name", f"There's already {what} called {name!r}.", at)

    def name_by(self, table, name, at):
        """The field a row goes by. Any type will do, because it's only for messages."""
        if name == "id":
            raise Refused("bad_rule", f"{table.name} can't be named by 'id'. A row without a name goes by its ID anyway.", at)
        if name not in table.fields:
            raise self.checker.no_field(table.name, name, table.fields, at)
        if table.named_by:
            raise Refused("bad_rule", f"{table.name} is already named by {table.named_by!r}.", at)
        table.named_by = name

    def index(self, new):
        """An index only makes a query quicker, so nothing here reads one. It still has to make sense."""
        table = self.checker.table(new.table, new.table_at)
        self.rule_fields(table, new.fields, new.table_at, "An index")
        others = [i for t in self.schema.tables.values() for i in t.indexes]
        if new.name and any(name == new.name for name, _, _ in others):
            raise Refused("duplicate_name", f"There's already an index called {new.name!r}.", new.name_at)
        if any(fields == new.fields for _, fields, down in table.indexes if down == new.down):
            raise Refused("bad_rule", f"{table.name} already has an index on {', '.join(new.fields)}.", new.table_at)
        table.indexes.append((new.name, new.fields, new.down))
        return table

    def enum_name(self, f):
        return f.details[0][0] if f.type == "named" else None

    def type(self, f):
        if f.type in SIMPLE:
            return SIMPLE[f.type]
        if f.type == "decimal":
            digits, at = f.details
            places = read_int(digits)
            if places is None or places > MOST_PLACES:
                raise Refused("bad_rule", f"A decimal can have 0 to {MOST_PLACES} places.", at)
            return decimal(places)
        if f.type == "named":
            name, at = f.details[0]
            if name not in self.schema.types:
                raise Refused("syntax", no_type(name, self.schema.types), at)
            return Type("enum", choices=self.schema.types[name])
        names = []
        for name, at in f.details:
            if name in names:
                raise Refused("duplicate_name", f"{name!r} is here twice.", at)
            names.append(name)
        if f.type == "enum":
            for name, at in f.details:
                if len(name.encode()) > MOST_CHOICE or any(c < " " or "\x7f" <= c <= "\x9f" for c in name):
                    raise Refused("bad_rule", f"A choice can have {MOST_CHOICE} bytes, and no control characters such as a line break.", at)
            return Type("enum", choices=tuple(names))
        for name, at in f.details:
            if name not in self.schema.tables:
                self.waiting.append((name, at, None, None))
        return Type("row", tables=tuple(names))

    def way(self, target, name, way, at):
        table = self.schema.tables.get(target)
        if table is None:
            self.waiting.append((target, at, name, way))
        elif name == "id" or name in table.fields or name in table.ways:
            raise Refused("duplicate_name", f"{target} already has something called {name!r}. "
                          "Pick another name after inverse.", at)
        else:
            table.ways[name] = way

    def finish_waiting(self, table):
        ready = [w for w in self.waiting if w[0] == table.name]
        self.waiting = [w for w in self.waiting if w[0] != table.name]
        for target, at, name, way in ready:
            if way:
                self.way(target, name, way, at)

    def finish(self):
        """A table that's still missing at the end of the request is a mistake."""
        for target, at, _, _ in self.waiting:
            raise self.checker.no_table(target, at)

    def ends(self, table, new):
        if not new.ends:
            return
        ends = new.ends[0]
        if len(new.ends) > 1:
            raise Refused("bad_ends", f"{table.name} names its ends twice. A table has one pair.", new.ends[1].at)
        for name in (ends.a, ends.b):
            if name not in table.fields:
                raise self.checker.no_field(table.name, name, table.fields, ends.at)
            f = table.fields[name]
            if f.type.name != "row" or f.optional or len(f.type.tables) != 1:
                raise Refused("bad_ends", f"{name!r} can't be an end. An end is a required reference to one table.",
                              ends.at)
        if ends.a == ends.b:
            raise Refused("bad_ends", "The two ends need to be different fields.", ends.at)
        a, b = table.fields[ends.a].type, table.fields[ends.b].type
        if ends.both_ways and a != b:
            raise Refused("bad_ends", f"A link that goes both ways joins two rows of one table. {ends.a!r} is a {a} "
                          f"and {ends.b!r} is a {b}.", ends.at)
        for f in new.fields:
            if ends.both_ways and f.inverse and f.name in (ends.a, ends.b):
                raise Refused("end_inverse", f"{table.name} goes both ways, so a way back from {f.name!r} would miss the "
                              f"links saved the other way round. Name the pair instead: between {ends.a} and {ends.b} "
                              f"inverse {f.inverse}.", f.inverse_at)
        table.ends = Ends(ends.a, ends.b, ends.both_ways)
        if ends.inverse:
            self.way(a.tables[0], ends.inverse, Way(table.name, None), ends.inverse_at)

    def rule_fields(self, table, names, at, what):
        for name in names:
            if name == "id":
                raise Refused("bad_rule", f"{what} can't use 'id'. No two rows have the same one, and it's always quick "
                              "to find.", at)
            if name not in table.fields:
                raise self.checker.no_field(table.name, name, table.fields, at)
            type = table.fields[name].type
            if type.name not in SORTABLE | {"row"}:
                raise Refused("bad_rule", f"{what} can't use {name!r}, because {type} values can't be compared.", at)
        if len(set(names)) < len(names):
            raise Refused("bad_rule", f"{what} names the same field twice.", at)

    def unique(self, table, names, at):
        self.rule_fields(table, names, at, "A unique rule")
        ends = table.ends
        if ends and ends.both_ways and len({ends.a, ends.b} & set(names)) == 1:
            raise Refused("bad_rule", f"This link goes both ways, so a unique rule needs both {ends.a!r} and "
                          f"{ends.b!r}, or neither.", at)
        if any(set(names) == set(other) for other in table.uniques):
            raise Refused("bad_rule", f"{table.name} already has unique ({', '.join(names)}).", at)
        table.uniques.append(Unique(names))
